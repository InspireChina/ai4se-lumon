"""Resolve required QA state before building or exercising the receiving platform."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path

from pydantic import ValidationError

from lumon.auto_test.capability_checks import lookup_reference, provision_record
from lumon.auto_test.codex_runner import CodexTestRunner
from lumon.auto_test.config import TestEnvironment
from lumon.auto_test.diagnostics import redact_diagnostic, report_text
from lumon.auto_test.fixtures import CleanupError, run_fixture
from lumon.auto_test.ios_preview import IosPreview, ios_preview
from lumon.auto_test.model import (
    Case,
    DataOption,
    FixtureData,
    LookupData,
    MockData,
    ProvisionData,
    ScreenData,
)
from lumon.auto_test.platforms import select_ios_environment
from lumon.auto_test.runtime import TestRuntime
from lumon.auto_test.story import StoryAgent
from lumon.auto_test.web_mock import WebMock, web_mock
from lumon.capabilities.catalog import CapabilityCatalog
from lumon.errors import LumonError, PreflightError

_MARKER = "{{fixture}}"


@dataclass(frozen=True, slots=True)
class RejectedData:
    reference: str
    reason: str


@dataclass(frozen=True, slots=True)
class PreparedCase:
    case: Case
    source: str = ""
    simulated: bool = False
    mock: WebMock | IosPreview | None = None
    reference: str = field(default="", repr=False)
    fallback_reason: str = ""


def _is_mock(option: DataOption) -> bool:
    return isinstance(option, (MockData, ScreenData))


def _bind(case: Case, reference: str) -> Case:
    # Substitute an identifier in user-facing values only, never in target/role selection.
    def bind(text: str) -> str:
        return text.replace(_MARKER, reference)

    steps = tuple(step.model_copy(update={"action": bind(step.action)}) for step in case.steps)
    return Case.model_validate(
        {
            **case.model_dump(),
            "preparation": None,
            "title": bind(case.title),
            "steps": steps,
            "preconditions": bind(case.preconditions),
            "test_data": bind(case.test_data),
            "expected": bind(case.expected),
            "capability_checks": tuple(map(bind, case.capability_checks)),
        }
    )


@dataclass(frozen=True, slots=True)
class DataSession:
    runtime: TestRuntime
    codex: CodexTestRunner
    fixture_root: Path | None
    environment: TestEnvironment
    tag: str
    selections: tuple[tuple[str, str], ...] = ()

    async def _resolve(
        self, case: Case, option: DataOption, tag: str, stack: AsyncExitStack
    ) -> PreparedCase:
        assert case.preparation is not None
        requirement = redact_diagnostic(case.preparation.requirement, self.runtime.redactor)
        simulated = False
        mock = None
        if isinstance(option, LookupData):
            reference = await lookup_reference(
                self.runtime,
                self.codex,
                option,
                self.environment,
                requirement,
                case,
                selections=self.selections,
            )
            source = (
                f"lookup · {option.server}" if option.server else f"CLI · {option.capability_id}"
            )
        elif isinstance(option, ProvisionData):
            reference = await stack.enter_async_context(
                provision_record(
                    self.runtime,
                    self.codex,
                    case,
                    environment=self.environment,
                    selections=self.selections,
                    capability_id=option.capability_id,
                    tag=tag,
                    requirement=requirement,
                )
            )
            source = f"QA setup · {option.capability_id}"
        elif isinstance(option, FixtureData):
            reference, simulated = await stack.enter_async_context(
                run_fixture(self.fixture_root, self.environment, option.name, tag)
            )
            source = f"fixture · {option.name}"
        elif isinstance(option, ScreenData):
            if self.environment != "development" or case.targets() != (("ios", option.target),):
                raise PreflightError("An isolated screen needs a single matching DEV iOS target.")
            if case.requires_backend:
                raise PreflightError("A mock cannot satisfy required backend checks.")
            selection = select_ios_environment(
                self.runtime.settings, None, target_name=option.target
            )
            if not selection:
                raise PreflightError("Select a registered iOS repository.")
            pinned = await self.runtime.sources.pin(selection[0].repository)
            mock = await ios_preview(pinned, option, self.runtime.directory, self.runtime.redactor)
            reference, simulated, source = option.reference, True, "isolated iOS API"
        else:
            if case.platforms != ("web",) or case.targets() != (("web", option.target),):
                raise PreflightError("A mock API needs a single matching Web target.")
            mock = await web_mock(option, self.runtime.sources, self.runtime.redactor)
            reference, simulated, source = option.reference, True, "mock API"
        if simulated and case.requires_backend:
            raise PreflightError("A mock cannot satisfy required backend checks.")
        if self.runtime.redactor(reference) != reference:
            raise PreflightError("The reference contains restricted values.")
        return PreparedCase(_bind(case, reference), source, simulated, mock, reference)

    def _additional_lookups(self, case: Case) -> tuple[LookupData, ...]:
        assert case.preparation
        options = case.preparation.options
        used = {option.capability_id for option in options if isinstance(option, LookupData)}
        catalog = CapabilityCatalog(self.runtime.sources.workspace)
        alternatives: list[LookupData] = []
        for item in catalog.discover().enabled:
            if re.search(r"(?:^|[-_.])(?:prod|production)(?:$|[-_.])", item.capability_id):
                continue
            if item.capability_id in used:
                continue
            if not re.search(
                r"(?:^|[-_.])(db|database|sql|postgres|mysql)(?:$|[-_.])", item.capability_id
            ):
                continue
            alternatives.append(
                LookupData(kind="lookup", server=None, capability_id=item.capability_id)
            )
        return tuple(alternatives[:2])

    async def _options(self, case: Case, reasons: list[str]) -> AsyncGenerator[DataOption]:
        assert case.preparation is not None
        correcting = bool(reasons)
        planned = dict.fromkeys(case.preparation.options)
        discovered: tuple[LookupData, ...] = ()
        alternatives: tuple[DataOption, ...] = ()
        if not correcting:
            for option in planned:
                if not _is_mock(option) and not isinstance(option, ProvisionData):
                    yield option
            # Reuse the proven lookup path, including account, scope and output checks.
            if reasons:
                discovered = self._additional_lookups(case)
                for lookup in discovered:
                    yield lookup
            for option in planned:
                if isinstance(option, ProvisionData):
                    yield option
        agent = getattr(self.codex, "story", None)
        can_replan = (
            correcting
            or discovered
            or not any(map(_is_mock, planned))
            or any(isinstance(item, LookupData) for item in planned)
        )
        if can_replan and reasons and isinstance(agent, StoryAgent) and agent.thread is not None:
            self._log("Reconsider prerequisites using the failed routes.")
            try:
                alternatives = await agent.reconsider(case, reasons, correcting=correcting)
            except (LumonError, TimeoutError, ValidationError):
                reasons.append("Could not verify another data route.")
            else:
                for option in alternatives:
                    if not _is_mock(option) and option not in discovered:
                        yield option
        # Exhaust newly discovered real routes before accepting any simulated evidence.
        candidates = alternatives if correcting else (*planned, *alternatives)
        for option in dict.fromkeys(candidates):
            if _is_mock(option):
                yield option

    @asynccontextmanager
    async def prepare(
        self, case: Case, *, rejected: RejectedData | None = None
    ) -> AsyncGenerator[PreparedCase]:
        assert case.preparation is not None
        reasons: list[str] = []
        if rejected:
            reasons.append(f"Exclude record {rejected.reference}. {rejected.reason}")
        index = 0
        async for option in self._options(case, reasons):
            index += 1
            tag = f"{self.tag}-{index}"
            async with AsyncExitStack() as stack:
                try:
                    async with asyncio.timeout(300):
                        prepared = await self._resolve(case, option, tag, stack)
                        if (
                            rejected
                            and not prepared.simulated
                            and prepared.reference == rejected.reference
                        ):
                            raise PreflightError("The same ineligible record was returned.")
                except CleanupError:
                    raise
                except (LumonError, OSError, ValueError, TimeoutError) as exc:
                    reason = str(exc) if isinstance(exc, PreflightError) else "Unavailable."
                    if isinstance(exc, TimeoutError) or isinstance(exc.__cause__, TimeoutError):
                        reason = "The data request timed out."
                    if isinstance(exc, ValidationError):
                        reason = "Invalid test data."
                    reasons.append(
                        f"{option.kind}: {redact_diagnostic(reason, self.runtime.redactor)[:240]}"
                    )
                    self._log(reasons[-1])
                    continue
                # Exceptions after yield belong to the test. Never hide a product failure
                # by attempting a different fixture or replacing the backend with a mock.
                if prepared.simulated:
                    reason = " | ".join(reasons) or case.preparation.fallback_reason
                    if not reason or not reason.strip():
                        reason = "No verified real route was documented. Check the QA entry."
                    safe_reason = redact_diagnostic(reason, self.runtime.redactor)[:800]
                    prepared = replace(prepared, fallback_reason=safe_reason)
                    self._log(f"UI-only fallback · {safe_reason}")
                self._log(f"{prepared.source} ready")
                yield prepared
            self._log(f"{prepared.source} closed")
            return
        missing = " | ".join(reasons) or "No approved preparation method is available."
        requirement = case.preparation.requirement
        if report_text(requirement) != requirement:
            # The plan already describes the requested input. Report why preparation failed.
            raise PreflightError(f"Test data unavailable. {missing}")
        raise PreflightError(f"Test data unavailable for {requirement}. {missing}")

    def _log(self, text: str) -> None:
        if self.runtime.log:
            self.runtime.log.append(f"Test data · {self.tag} · {text}\n")
