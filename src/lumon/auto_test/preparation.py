"""Resolve required QA state before building or exercising the receiving platform."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path

from playwright.async_api import Error as PlaywrightError
from pydantic import ValidationError

from lumon.auto_test.capability_checks import lookup_reference
from lumon.auto_test.codex_runner import CodexTestRunner
from lumon.auto_test.config import TestEnvironment
from lumon.auto_test.data_portal import portal_reference
from lumon.auto_test.diagnostics import redact_diagnostic, report_text
from lumon.auto_test.fixtures import CleanupError, run_fixture
from lumon.auto_test.ios_preview import IosPreview, ios_preview
from lumon.auto_test.model import (
    Case,
    DataOption,
    FixtureData,
    LookupData,
    MockData,
    PortalData,
    ScreenData,
)
from lumon.auto_test.platforms import portal_creators, select_ios_environment
from lumon.auto_test.runtime import TestRuntime
from lumon.auto_test.story import StoryAgent
from lumon.auto_test.web_mock import WebMock, web_mock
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
    option: DataOption | None = field(default=None, repr=False)
    reference: str = field(default="", repr=False)
    fallback_reason: str = ""


def _is_mock(option: DataOption) -> bool:
    return isinstance(option, (MockData, ScreenData))


def _recovery_priority(option: DataOption) -> int:
    if _is_mock(option):
        return 2
    if isinstance(option, PortalData) and option.mode == "create":
        return 1
    return 0


def _bind(case: Case, reference: str) -> Case:
    # Substitute an identifier in user-facing values only, never in target/role selection.
    def bind(text: str) -> str:
        return text.replace(_MARKER, reference)

    steps = tuple(step.model_copy(update={"action": bind(step.action)}) for step in case.steps)
    checks = tuple(
        check.model_copy(
            update={"expected": bind(check.expected), "selector": bind(check.selector)}
        )
        for check in case.checks
    )
    return Case.model_validate(
        {
            **case.model_dump(),
            "preparation": None,
            "title": bind(case.title),
            "steps": steps,
            "checks": checks,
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
    follow_up: bool = False

    async def _resolve(
        self, case: Case, option: DataOption, tag: str, stack: AsyncExitStack
    ) -> PreparedCase:
        assert case.preparation is not None
        requirement = redact_diagnostic(case.preparation.requirement, self.runtime.redactor)
        simulated = False
        mock = None
        if isinstance(option, LookupData):
            reference = await lookup_reference(
                self.runtime, self.codex, option, self.environment, requirement, case
            )
            source = (
                f"lookup · {option.server}" if option.server else f"CLI · {option.capability_id}"
            )
        elif isinstance(option, FixtureData):
            reference, simulated = await stack.enter_async_context(
                run_fixture(self.fixture_root, self.environment, option.name, tag)
            )
            source = f"fixture · {option.name}"
        elif isinstance(option, PortalData):
            reference = await stack.enter_async_context(
                portal_reference(
                    self.runtime,
                    self.codex,
                    option,
                    self.environment,
                    requirement,
                    tag,
                    read_only_ui=case.read_only,
                )
            )
            source = f"portal · {option.target} · {option.mode}"
        elif isinstance(option, ScreenData):
            if self.environment != "development" or case.targets() != (("ios", option.target),):
                raise PreflightError("An isolated screen needs a single matching DEV iOS target.")
            if case.requires_backend:
                raise PreflightError("A mock cannot satisfy required backend checks.")
            if case.read_only and (option.mutation or option.after):
                raise PreflightError("Read-only previews cannot submit data.")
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
        return PreparedCase(_bind(case, reference), source, simulated, mock, option, reference)

    def _recovery_creators(self, planned: tuple[DataOption, ...]) -> tuple[tuple[str, str], ...]:
        if self.follow_up or all(_is_mock(option) for option in planned):
            return ()
        if any(isinstance(option, PortalData) and option.mode == "create" for option in planned):
            return ()
        return portal_creators(self.runtime.settings, self.environment)

    async def _options(
        self, case: Case, repeat: DataOption | None, reasons: list[str]
    ) -> AsyncGenerator[DataOption]:
        assert case.preparation is not None
        if repeat is not None:
            # A reproduction must not silently switch to another source or a mock.
            yield repeat
            return
        correcting = bool(reasons)
        planned = case.preparation.options
        creators = () if correcting else self._recovery_creators(planned)
        if not correcting:
            for option in sorted(planned, key=_is_mock):
                if creators and _is_mock(option):
                    break
                yield option
        agent = getattr(self.codex, "story", None)
        if isinstance(agent, StoryAgent) and agent.thread is not None:
            self._log("Reconsider prerequisites using the failed routes.")
            try:
                alternatives = await agent.reconsider(
                    case, reasons, correcting=correcting, creators=creators
                )
            except (LumonError, TimeoutError, ValidationError):
                reasons.append("Could not verify another data route.")
            else:
                for option in sorted(alternatives, key=_recovery_priority):
                    yield option
        # Give authorized real preparation a chance before the planned UI fallback.
        if creators:
            for option in planned:
                if _is_mock(option):
                    yield option

    @asynccontextmanager
    async def prepare(
        self, case: Case, *, repeat: DataOption | None = None, rejected: RejectedData | None = None
    ) -> AsyncGenerator[PreparedCase]:
        assert case.preparation is not None
        reasons: list[str] = []
        if rejected:
            reasons.append(f"Exclude record {rejected.reference}. {rejected.reason}")
        index = 0
        async for option in self._options(case, repeat, reasons):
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
                except (LumonError, PlaywrightError, OSError, ValueError, TimeoutError) as exc:
                    reason = str(exc) if isinstance(exc, PreflightError) else "Unavailable."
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
