"""Resolve required QA state before building or exercising the receiving platform."""

from __future__ import annotations

import asyncio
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
from lumon.auto_test.model import (
    Case,
    DataOption,
    FixtureData,
    LookupData,
    MockData,
    ProvisionData,
)
from lumon.auto_test.prompts import render_prompt
from lumon.auto_test.runtime import TestRuntime
from lumon.auto_test.story import StoryAgent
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
    mock_method: str = ""
    reference: str = field(default="", repr=False)
    fallback_reason: str = ""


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
        method = ""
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
        else:
            method = self.runtime.redactor(option.method)
            reference, simulated, source = option.reference, True, "Agent simulation"
        if simulated and (len(case.targets()) != 1 or case.ios_preserve_data):
            raise PreflightError("Use a single fresh target for simulated data.")
        if simulated and case.requires_backend:
            raise PreflightError("A mock cannot satisfy required backend checks.")
        if self.runtime.redactor(reference) != reference:
            raise PreflightError("The reference contains restricted values.")
        if simulated and not method:
            method = source
        return PreparedCase(_bind(case, reference), source, simulated, method, reference)

    async def _options(self, case: Case, reasons: list[str]) -> AsyncGenerator[DataOption]:
        assert case.preparation is not None
        correcting = bool(reasons)
        planned = dict.fromkeys(case.preparation.options)
        alternatives: tuple[DataOption, ...] = ()
        if not correcting:
            for option in planned:
                if isinstance(option, (LookupData, FixtureData)):
                    yield option
            for option in planned:
                if isinstance(option, ProvisionData):
                    yield option
        agent = getattr(self.codex, "story", None)
        can_replan = (
            correcting
            or not any(isinstance(item, MockData) for item in planned)
            or any(isinstance(item, (LookupData, FixtureData)) for item in planned)
        )
        if can_replan and reasons and isinstance(agent, StoryAgent) and agent.thread is not None:
            self._log("Reconsider prerequisites using the failed routes.")
            try:
                alternatives = await agent.reconsider(case, reasons, correcting=correcting)
            except (LumonError, TimeoutError, ValidationError):
                reasons.append("Could not verify another data route.")
            else:
                for option in alternatives:
                    if not isinstance(option, MockData):
                        yield option
        # Exhaust newly discovered real routes before accepting any simulated evidence.
        candidates = alternatives if correcting else (*planned, *alternatives)
        for option in dict.fromkeys(candidates):
            if isinstance(option, MockData):
                yield option

    @asynccontextmanager
    async def prepare(
        self, case: Case, *, rejected: RejectedData | None = None
    ) -> AsyncGenerator[PreparedCase]:
        assert case.preparation is not None
        reasons: list[str] = []
        if rejected:
            reasons.append(
                render_prompt("data.exclude", reference=rejected.reference, reason=rejected.reason)
            )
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
