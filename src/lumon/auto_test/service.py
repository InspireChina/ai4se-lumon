"""Select Jira work, execute bounded acceptance cases and publish their receipts."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections import Counter
from collections.abc import AsyncGenerator, Callable, Coroutine
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from itertools import groupby
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Literal, TypedDict
from uuid import UUID, uuid4

import httpx
from playwright.async_api import Error as PlaywrightError
from pydantic import Field, ValidationError

from lumon.agents.agent.config import AgentConfigStore
from lumon.auto_test.android_screen import AndroidRecording, AndroidRequest
from lumon.auto_test.capability_checks import compare_capabilities
from lumon.auto_test.clarifications import Answered, Assessment, assess, check_answers
from lumon.auto_test.codex_runner import (
    COMPUTER_USE_SERVER,
    AutoTestTool,
    CodexTestRunner,
    ComputerUseRecovery,
    agent_test_runner,
)
from lumon.auto_test.config import (
    AUTO_TEST_TIMEOUT_SECONDS,
    BUILD_TIMEOUT_SECONDS,
    AutoTestSettings,
    Platform,
    PlatformEnvironment,
    PlatformProfile,
    TestEnvironment,
    jira_status_matches,
)
from lumon.auto_test.deployment import require_deployments
from lumon.auto_test.diagnostics import (
    Redact,
    TestRedactor,
    diagnostic_detail,
    redact_diagnostic,
    report_text,
)
from lumon.auto_test.fixtures import CleanupError
from lumon.auto_test.ios_computer import approved_link, open_qa_link
from lumon.auto_test.ios_host import IosHost
from lumon.auto_test.ios_preview import IosPreview
from lumon.auto_test.ios_recovery import reconnect_screen
from lumon.auto_test.jira import (
    JiraError,
    JiraIssue,
    JiraPublisher,
    TestJira,
    allow_status_retest,
)
from lumon.auto_test.jira_media import prepare_recording
from lumon.auto_test.model import (
    ISSUE_PATTERN,
    MAX_CASES,
    MAX_REPLY_RUNS,
    Artifact,
    Case,
    CasePlan,
    CaseResult,
    JiraInquiry,
    LoginAccountRef,
    Observation,
    PlatformTarget,
    PollResult,
    PreflightReport,
    Record,
    Step,
    TestRun,
    VisualStatus,
    platform_label,
)
from lumon.auto_test.planning import (
    CasePlanner,
    PlannedTest,
    PlanValidationError,
    redact_plan,
    validate_follow_up,
)
from lumon.auto_test.platforms import (
    PlatformLogin,
    ios_environment,
    select_android_environment,
    select_ios_environment,
    select_web_environment,
)
from lumon.auto_test.preflight import inspect_preflight
from lumon.auto_test.preparation import DataSession, PreparedCase, RejectedData
from lumon.auto_test.runtime import (
    SIMULATOR_NAME,
    IosRecording,
    Recording,
    TestRuntime,
    capture_stalled_launch,
)
from lumon.auto_test.sources import Sources
from lumon.auto_test.store import RunStore, test_worker_lock
from lumon.auto_test.story import CoverageReview, StoryAgent, story_session
from lumon.auto_test.targets import MobileEnvironmentChoice, WebChoice
from lumon.auto_test.web_mock import WebMock
from lumon.auto_test.workbook import export_workbook
from lumon.errors import LumonError, PreflightError, WorkspaceNotFoundError
from lumon.tools.safety import sanitize_output
from lumon.usage import record_usage
from lumon.workspace.registry import WorkspaceRegistry
from lumon.workspace.settings import WorkspaceSettingsStore

_DRIVER_ERRORS = (
    PlaywrightError,
    httpx.HTTPError,
    ValueError,
    OSError,
)
_VISUAL_RULES = """Verify inputs and recheck mismatches. Report observations.
Use failed for confirmed defects and review if unsure."""

_APP_RULES = f"""{_VISUAL_RULES}
Check device, app and connection. Use startup_stalled only for repeated loading before
any interaction, login or write. Describe checks. Report later stalls as review."""

_IOS_RULES = f"""{_APP_RULES}
Use Computer Use only in the specified QA app on {SIMULATOR_NAME}.
After reconnecting, inspect the same device. Use only Lumon tools for restart or links."""

_PREVIEW_RULES = f"""{_VISUAL_RULES}
Isolated UI only. Never sign in. Use test_screen and 'Open test record' to open or reopen.
Check return to this launcher. Report unverified behavior."""

_ANDROID_RULES = f"""{_APP_RULES}
Stay in the target Android app. Leave restarts to Lumon. Observe with test_screen."""

_WRONG_DATA = "Use wrong_data only with separate evidence of an invalid record before any write."


class _WebOutcome(Record):
    status: VisualStatus | Literal["wrong_data"] = Field(description=_WRONG_DATA)
    detail: str = Field(min_length=1, max_length=500, pattern=r"\S")


class _WrongData(PreflightError):
    """The selected record did not meet an independently observed prerequisite."""


class _IosDeviceRequest(Record):
    account_id: LoginAccountRef | None = None
    field: Literal["username", "password", "reconnect", "open_url", "relaunch"]
    url: str | None = Field(default=None, min_length=1, max_length=2048, repr=False)


class _MobileOutcome(Record):
    status: VisualStatus | Literal["wrong_data", "startup_stalled"] = Field(description=_WRONG_DATA)
    detail: str = Field(min_length=1, max_length=500, pattern=r"\S")


class _Stopped(Exception):
    pass


class _CaseStopped(asyncio.CancelledError):
    def __init__(self, result: CaseResult) -> None:
        self.result = result


class RunProgress:
    def __init__(self, run: TestRun, store: RunStore, redact: TestRedactor) -> None:
        self.run = run
        self.store = store
        self.redactor = redact
        self.log = store.log(run.run_id, redact)

    def update(self, **changes: object) -> None:
        self.run = _update(self.store, self.run, **changes)

    def step(self, number: int | None) -> None:
        self.update(current_step=number)


class AutoTestService:
    def __init__(
        self,
        registry: WorkspaceRegistry | None = None,
        settings_store: WorkspaceSettingsStore | None = None,
        *,
        jira: Callable[[str], TestJira] = TestJira,
    ) -> None:
        self.registry = registry or WorkspaceRegistry()
        self.settings_store = settings_store or WorkspaceSettingsStore(self.registry.layout.root)
        self.agent_config_store = AgentConfigStore(self.registry.layout.root)
        self.jira = jira

    def store(self, workspace_id: UUID) -> RunStore:
        return RunStore(self._workspace(workspace_id))

    def effective_settings(self, workspace_id: UUID) -> AutoTestSettings:
        settings = self.settings_store.load(workspace_id).auto_test
        platforms = self.settings_store.load_test_platforms(workspace_id).platforms
        return (
            settings if platforms is None else settings.model_copy(update={"platforms": platforms})
        )

    async def preflight(self, workspace_id: UUID) -> PreflightReport:
        workspace = self._workspace(workspace_id)
        settings = self.effective_settings(workspace_id)
        agent = self.agent_config_store.load_or_default().for_scenario("auto-test")
        return await inspect_preflight(
            settings,
            codex=agent_test_runner(agent, self.agent_config_store.codex_home),
            repositories=frozenset(
                repo.name for repo in Sources(workspace, "preflight").registered()
            ),
            environment=os.environ,
            workspace=workspace,
        )

    async def poll(
        self,
        workspace_id: UUID,
        *,
        manual: bool = False,
        retest: UUID | None = None,
        pilot_issue: str | None = None,
    ) -> PollResult:
        workspace = self._workspace(workspace_id)
        store = RunStore(workspace)
        settings = self.effective_settings(workspace_id)
        if not (manual or retest or pilot_issue or settings.enabled):
            return PollResult(status="disabled")
        with test_worker_lock(self.registry.layout.root, workspace_id) as locked:
            if not locked:
                return store.save_poll(
                    PollResult(status="busy", detail="An Auto Test run is active.")
                )
            store.reconcile_interrupted()
            try:
                return await self._poll(
                    store, workspace, workspace_id, settings, retest, pilot_issue
                )
            except LumonError as exc:
                return store.save_poll(
                    PollResult(status="failed", detail=sanitize_output(str(exc)))
                )

    async def _assess_replies(self, run: TestRun, replies: dict[str, str]) -> Assessment:
        agent = self.agent_config_store.load_or_default().for_scenario("auto-test")
        with record_usage(
            self.registry.layout.root,
            run.workspace_id,
            "auto-test",
            run_id=str(run.run_id),
            issue_key=run.issue_key,
            model=agent.agent_model,
            effort=agent.agent_reasoning_effort,
        ):
            codex = agent_test_runner(agent, self.agent_config_store.codex_home)
            return await assess(codex, run, replies)

    async def _answered(
        self,
        gateway: TestJira,
        store: RunStore,
        workspace_id: UUID,
        settings: AutoTestSettings,
        runs: tuple[TestRun, ...],
        redact: TestRedactor,
    ) -> Answered | None:
        # A later run supersedes an older request, even after a stop or manual retry.
        latest = {r.issue_key: r for r in reversed(runs) if r.workspace_id == workspace_id}
        for run in latest.values():
            if (
                not run.waiting_for_reply
                or run.issue_key.rsplit("-", 1)[0] != settings.jira_project
            ):
                continue
            try:
                answered = await check_answers(
                    gateway, store, settings, run, redact, self._assess_replies
                )
            except (LumonError, TimeoutError, OSError, ValidationError) as exc:
                # A broken thread must not prevent other issues from being claimed.
                logging.getLogger(__name__).warning(
                    "Auto Test deferred Jira reply review for run %s (%s)",
                    run.run_id,
                    type(exc).__name__,
                )
                continue
            if answered:
                return answered
        return None

    async def _poll(
        self,
        store: RunStore,
        workspace: Path,
        workspace_id: UUID,
        settings: AutoTestSettings,
        retest: UUID | None,
        pilot_issue: str | None,
    ) -> PollResult:
        _require_settings(settings, needs_query=pilot_issue is None)
        gateway = self.jira(settings.jira_site)
        issue_key = pilot_issue
        pilot = pilot_issue is not None
        previous: TestRun | None = None
        if pilot_issue is not None and (
            retest is not None
            or not re.fullmatch(ISSUE_PATTERN, pilot_issue)
            or pilot_issue.rsplit("-", 1)[0] != settings.jira_project
        ):
            raise PreflightError("Select one Jira issue in the configured Auto Test project.")
        if retest is not None:
            previous = store.load(retest)
            _require_run_scope(previous, workspace_id, settings)
            issue_key = previous.issue_key
            pilot = previous.pilot
        runs = tuple(run for run in store.list() if run.jira_site == settings.jira_site)
        redact = TestRedactor.from_settings(settings, os.environ)
        answered = None
        if settings.enabled and issue_key is None:
            answered = await self._answered(gateway, store, workspace_id, settings, runs, redact)
        resume_status = await _retest_status(gateway, settings, previous)
        if answered:
            issue = answered.issue
        else:
            issue = await _next_issue(
                gateway, settings, runs, issue_key, direct=pilot_issue is not None
            )
        if issue is None and resume_status is not None:
            resume_settings = settings.model_copy(
                update={"trigger_jql": allow_status_retest(settings.trigger_jql, resume_status)}
            )
            issue = await _next_issue(gateway, resume_settings, runs, issue_key, direct=False)
        if issue is None:
            detail = "The Jira issue does not match the trigger query." if issue_key else ""
            return store.save_poll(PollResult(status="idle", detail=detail))
        run = TestRun(
            answered_run_id=answered.run.run_id if answered else None,
            answers=issue.answers,
            reply_round=answered.run.reply_round + 1 if answered else 0,
            run_id=uuid4(),
            workspace_id=workspace_id,
            jira_site=settings.jira_site,
            issue_key=issue.key,
            issue_title=redact(issue.title),
            pilot=pilot,
            phase="preflight",
        )
        store.save(run)
        store.save_poll(PollResult(status="ran", run_id=run.run_id))
        try:
            agent = self.agent_config_store.load_or_default().for_scenario("auto-test")
            codex = agent_test_runner(agent, self.agent_config_store.codex_home)
            await codex.require_ready()
            run = _update(
                store,
                run,
                model_name=agent.agent_model,
                phase="claiming",
                jira=run.jira.model_copy(update={"qa_claim_status": "pending"}),
            )
            await gateway.start_testing(
                issue.key,
                settings.qa_status,
                expected_status=answered.status if answered else None,
                allow_in_qa=pilot or jira_status_matches(resume_status, settings.qa_status),
            )
        except LumonError as exc:
            rejected = isinstance(exc, JiraError) and exc.rejected
            claim_status = "none" if rejected else run.jira.qa_claim_status
            run = _update(
                store,
                run,
                status="blocked",
                phase="finished",
                finished_at=datetime.now(UTC),
                detail=redact(str(exc)),
                jira=run.jira.model_copy(update={"qa_claim_status": claim_status}),
            )
        else:
            run = _update(
                store,
                run,
                phase="planning",
                jira=run.jira.model_copy(update={"qa_claim_status": "confirmed"}),
            )
            with record_usage(
                self.registry.layout.root,
                workspace_id,
                "auto-test",
                run_id=str(run.run_id),
                issue_key=issue.key,
                model=agent.agent_model,
                effort=agent.agent_reasoning_effort,
            ) as usage:
                run = await self._run(run, store, workspace, issue, settings, codex)
                usage.status = run.status
        if run.status == "blocked" or (
            run.status == "completed" and (not pilot or run.has_blockers)
        ):
            await JiraPublisher(gateway, store).publish(
                run,
                qa_status=settings.qa_status,
                blocked_status=settings.blocked_status,
                done_status=settings.done_status,
            )
        return store.save_poll(PollResult(status="ran", run_id=run.run_id))

    async def retry_publication(self, workspace_id: UUID, run_id: UUID) -> TestRun:
        store = self.store(workspace_id)
        with test_worker_lock(self.registry.layout.root, workspace_id) as locked:
            if not locked:
                raise PreflightError(
                    "Wait for the active Auto Test worker before retrying publication."
                )
            store.reconcile_interrupted()
            settings = self.effective_settings(workspace_id)
            run = store.load(run_id)
            _require_run_scope(run, workspace_id, settings)
            return await JiraPublisher(self.jira(run.jira_site), store).publish(
                run,
                qa_status=settings.qa_status,
                blocked_status=settings.blocked_status,
                done_status=settings.done_status,
            )

    def reset_card(self, workspace_id: UUID, run_id: UUID, attempt_ids: tuple[UUID, ...]) -> None:
        store = self.store(workspace_id)
        with test_worker_lock(self.registry.layout.root, workspace_id) as locked:
            if not locked:
                raise PreflightError("Wait for the active Auto Test worker before resetting.")
            selected = store.load(run_id)
            _require_run_scope(selected, workspace_id, self.effective_settings(workspace_id))
            store.archive_issue(selected, attempt_ids)

    def history(self, workspace_id: UUID) -> tuple[TestRun, ...]:
        store = self.store(workspace_id)
        with test_worker_lock(self.registry.layout.root, workspace_id) as locked:
            if locked:
                store.reconcile_interrupted()
        return store.list()

    def _workspace(self, workspace_id: UUID) -> Path:
        registration = self.registry.find(workspace_id)
        if registration is None:
            raise WorkspaceNotFoundError("The Auto Test Workspace is not registered.")
        return registration.path

    async def _run(
        self,
        run: TestRun,
        store: RunStore,
        workspace: Path,
        issue: JiraIssue,
        settings: AutoTestSettings,
        codex: CodexTestRunner,
    ) -> TestRun:
        directory = store.directory(run.run_id)
        evidence = directory / "evidence"
        evidence.mkdir(mode=0o700)
        sources = Sources(workspace, f"auto-test-{run.run_id}")
        redactor = TestRedactor.from_settings(settings, os.environ)
        try:
            with TemporaryDirectory(prefix="build-", dir=directory) as scratch:
                await _until_stopped(
                    store,
                    run.run_id,
                    _execute(
                        run,
                        store,
                        workspace,
                        issue,
                        settings,
                        codex,
                        sources,
                        Path(scratch),
                        evidence,
                        redactor,
                        self.registry.layout.profile(run.workspace_id).parent / "test-data",
                    ),
                )
        except _Stopped:
            run = _update(
                store, store.load(run.run_id), status="stopped", detail="Stopped by the operator."
            )
        except asyncio.CancelledError:
            run = _update(
                store, store.load(run.run_id), status="interrupted", detail="The worker stopped."
            )
        except (LumonError, *_DRIVER_ERRORS, TimeoutError) as exc:
            current = store.load(run.run_id)
            run = _update(
                store,
                current,
                status="blocked",
                detail=diagnostic_detail(f"Auto Test {current.phase}", exc, redactor),
            )
        else:
            run = store.load(run.run_id)
            tested = any(
                result.status in {"passed", "failed", "review"} for result in run.primary_results
            )
            manual_only = run.plan is not None and run.plan.manual_only
            run = run.model_copy(
                update={"status": "completed" if tested or manual_only else "blocked"}
            )
        finally:
            await sources.close()
        run = run.model_copy(update={"revisions": sources.revisions})
        if run.status in {"completed", "blocked"} and (not run.pilot or run.has_blockers):
            run = await prepare_recording(run, evidence)
        if run.plan is not None:
            try:
                workbook = await asyncio.to_thread(export_workbook, run, evidence)
                run = run.model_copy(update={"workbook": workbook})
            except (OSError, ValueError, PreflightError):
                run = run.model_copy(
                    update={"detail": f"{run.detail} Excel export failed.".strip()}
                )
        return _update(
            store,
            run,
            finished_at=datetime.now(UTC),
            phase="finished",
            current_case_id=None,
            current_step=None,
            total_steps=None,
        )


async def _retest_status(
    gateway: TestJira, settings: AutoTestSettings, previous: TestRun | None
) -> str | None:
    if previous is None:
        return None
    claimed = previous.jira.qa_claim_status in {"pending", "confirmed"}
    blocked = previous.jira.block_confirmed
    if not (claimed or blocked):
        return None
    current = await gateway.issue_status(previous.issue_key)
    if claimed and jira_status_matches(current, settings.qa_status):
        return current
    if blocked and jira_status_matches(current, settings.blocked_status):
        return current
    return None


async def _next_issue(
    gateway: TestJira,
    settings: AutoTestSettings,
    runs: tuple[TestRun, ...],
    issue_key: str | None,
    *,
    direct: bool,
) -> JiraIssue | None:
    if direct and issue_key is not None:
        return await gateway.issue(issue_key)
    claimed = frozenset[str]()
    if issue_key is None:
        # A card with an old question gets one new run once it qualifies again.
        latest = {run.issue_key: run for run in reversed(runs) if not run.pilot}
        claimed = frozenset(
            key for key, run in latest.items() if not run.awaiting_legacy_clarification
        )
    key = await gateway.candidate(settings, claimed, issue_key)
    return await gateway.issue(key) if key is not None else None


async def _execute(
    run: TestRun,
    store: RunStore,
    workspace: Path,
    issue: JiraIssue,
    settings: AutoTestSettings,
    codex: CodexTestRunner,
    sources: Sources,
    scratch: Path,
    evidence: Path,
    redactor: TestRedactor,
    fixture_root: Path,
) -> None:
    progress = RunProgress(run, store, redactor)
    progress.log.append(f"Plan acceptance cases for {run.issue_key}\n")
    progress.update(has_log=True)
    async with story_session(codex, workspace, redactor):
        planned = await CasePlanner(codex, fixture_root=fixture_root).generate(
            workspace, settings, issue, sources
        )
        await execute_plan(
            progress,
            settings,
            codex,
            sources,
            scratch,
            evidence,
            planned,
            fixture_root=fixture_root,
        )


async def execute_plan(
    progress: RunProgress,
    settings: AutoTestSettings,
    codex: CodexTestRunner,
    sources: Sources,
    scratch: Path,
    evidence: Path,
    planned: PlannedTest,
    *,
    fixture_root: Path | None = None,
) -> None:
    """Execute a reviewed plan without acquiring an issue or publishing to Jira."""
    redactor = progress.redactor
    results = tuple(
        CaseResult(case_id=f"TC-{number:03d}", status="not_run", detail="Awaiting execution.")
        for number in range(1, len(planned.plan.cases) + 1)
    )
    progress.update(
        plan=_execution_plan(redact_plan(planned.plan, redactor)),
        results=results,
        revisions=sources.revisions,
        phase="planning",
    )
    if planned.plan.manual_only:
        return
    async with AsyncExitStack() as stack:
        agent = getattr(codex, "story", None)
        if not isinstance(agent, StoryAgent):
            agent = await stack.enter_async_context(
                story_session(codex, sources.workspace, redactor)
            )
        runtime = TestRuntime(
            settings,
            sources,
            scratch,
            stack,
            log=progress.log,
            redactor=redactor,
            advise_build=agent.advise_build,
        )
        builds = _CaseBuilds(runtime, planned, progress, fixture_root)
        await _execute_cases(builds, codex, evidence, start=0)
        if agent.thread is not None and (progress.run.results or planned.plan.gaps):
            await _review_story(builds, agent, codex, evidence)


async def _review_story(
    builds: _CaseBuilds, agent: StoryAgent, codex: CodexTestRunner, evidence: Path
) -> None:
    progress = builds.progress
    planning_gaps = builds.planned.plan.gaps
    # Bound extra model and device work, even if the model keeps finding new paths.
    remaining = min(3, MAX_CASES - len(progress.run.results))
    while True:
        plan = progress.run.plan
        assert plan is not None
        if builds.blockers and all(
            target in builds.blockers for case in plan.cases for target in case.targets()
        ):
            remaining = 0
        progress.log.append("Review acceptance coverage against recorded results.\n")
        try:
            review = await agent.review(
                progress.run,
                planning_gaps=planning_gaps,
                remaining=remaining,
                unavailable=tuple(builds.blockers),
            )
        except (LumonError, TimeoutError, ValidationError, OSError):
            note = "Story coverage review unavailable. Check the recorded results."
            review = CoverageReview((*plan.gaps, note)[:180], None)
        progress.update(plan=plan.model_copy(update={"gaps": review.gaps}))
        if not review.follow_up:
            progress.update(summary=review.summary, inquiry=_inquiry(progress.run, review))
            return
        start = len(progress.run.results)
        if not remaining or not await _append_follow_up(builds, agent, review.follow_up):
            gaps = tuple(dict.fromkeys((*review.gaps, report_text(review.follow_up))))[:180]
            progress.update(plan=plan.model_copy(update={"gaps": gaps}), summary=review.summary)
            final = replace(review, gaps=gaps, follow_up=None)
            if not review.questions and _can_ask(progress.run, gaps):
                # The last review expected another execution. Close it without
                # granting any more attempts or changing recorded evidence.
                try:
                    closed = await agent.review(
                        progress.run,
                        planning_gaps=(),
                        remaining=0,
                        unavailable=tuple(builds.blockers),
                    )
                    final = replace(
                        final, questions=closed.questions, summary=closed.summary or review.summary
                    )
                except (LumonError, TimeoutError, ValidationError, OSError):
                    progress.log.append("Final clarification unavailable. Gap retained.\n")
            progress.update(summary=final.summary, inquiry=_inquiry(progress.run, final))
            return
        remaining -= 1
        await _execute_cases(builds, codex, evidence, start=start)


def _can_ask(run: TestRun, gaps: tuple[str, ...]) -> bool:
    if run.pilot or run.reply_round >= MAX_REPLY_RUNS:
        return False
    outcomes = {result.status for result in run.primary_results}
    return "failed" not in outcomes and bool(gaps or outcomes & {"blocked", "review"})


def _inquiry(run: TestRun, review: CoverageReview) -> JiraInquiry | None:
    if not review.questions or not _can_ask(run, review.gaps):
        return None
    answered = {item.question.casefold() for item in run.answers}
    questions = tuple(q for q in review.questions if q.casefold() not in answered)
    return JiraInquiry(questions=questions) if questions else None


def _draft_error(error: ValidationError) -> str:
    issue = error.errors(include_input=False, include_context=False)[0]
    field = ".".join(
        str(part) for part in issue["loc"] if isinstance(part, int) or part in Case.model_fields
    )
    return f"{field or 'case'} ({issue['type']})"


async def _follow_up_draft(
    builds: _CaseBuilds, agent: StoryAgent, goal: str, receipt: CasePlan
) -> CasePlan | None:
    runtime, progress = builds.runtime, builds.progress
    correction = ""
    for attempt in range(2):
        try:
            case = await agent.plan_follow_up(progress.run, goal, correction=correction)
            if case is None:
                progress.log.append("Follow-up planning returned no case. Gap retained.\n")
                return None
            single = receipt.model_copy(update={"cases": (case,), "gaps": ()})
            sanitized = redact_plan(single, runtime.redactor)
            if any(target in builds.blockers for target in case.targets()):
                raise PlanValidationError("This target still needs an unavailable build.")
            await validate_follow_up(
                sanitized.cases[0],
                builds.planned.plan,
                runtime.sources,
                runtime.settings,
                runtime.redactor,
            )
            return sanitized
        except (PlanValidationError, ValidationError) as exc:
            if attempt:
                raise
            if isinstance(exc, ValidationError):
                correction = f"Invalid case structure: {_draft_error(exc)}. Check the case schema."
            else:
                correction = diagnostic_detail("Invalid draft", exc, runtime.redactor)[:500]
            progress.log.append("Follow-up draft rejected. Request one correction.\n")
    return None


async def _append_follow_up(builds: _CaseBuilds, agent: StoryAgent, goal: str) -> bool:
    runtime, progress = builds.runtime, builds.progress
    original = builds.planned.plan
    receipt = progress.run.plan
    assert receipt is not None
    try:
        sanitized = await _follow_up_draft(builds, agent, goal, receipt)
        if sanitized is None:
            return False
        case = sanitized.cases[0]
    except (LumonError, TimeoutError, ValidationError, OSError) as exc:
        stage = "planning" if isinstance(exc, ValidationError) else "validation"
        if isinstance(exc, ValidationError):
            detail = _draft_error(exc)
        elif isinstance(exc, OSError) and not isinstance(exc, TimeoutError):
            detail = type(exc).__name__
        else:
            detail = diagnostic_detail("Rejected", exc, runtime.redactor)
        progress.log.append(
            f"Follow-up {stage} failed. {report_text(detail)[:500]}. Gap retained.\n"
        )
        return False

    # Append to the live plan and the redacted receipt separately. Earlier cases may
    # already have bound references; never rebuild them or expose raw preparation options.
    number = len(original.cases) + 1
    updated = original.model_copy(update={"cases": (*original.cases, case)})
    builds.planned = builds.planned.model_copy(update={"plan": updated})
    safe = _execution_plan(sanitized, start=number)
    extended = receipt.model_copy(
        update={
            "cases": (*receipt.cases, *safe.cases),
            "gaps": (*receipt.gaps, *safe.gaps)[:180],
        }
    )
    pending = CaseResult(case_id=f"TC-{number:03d}", status="not_run", detail="Awaiting execution.")
    progress.update(plan=extended, results=(*progress.run.results, pending))
    progress.log.append(f"Added {pending.case_id} during coverage review.\n")
    return True


def _execution_plan(plan: CasePlan, *, start: int = 1) -> CasePlan:
    # Keep only the requirement in receipts. Raw preparation options
    # are execution inputs and must not be persisted or published.
    plan = plan.model_copy(
        update={
            "cases": tuple(
                case.model_copy(
                    update={"preparation": case.preparation.model_copy(update={"options": ()})}
                )
                if case.preparation
                else case
                for case in plan.cases
            )
        }
    )
    # Pending and blocked cases may never bind a reference. Keep the executable plan intact.
    plan = redact_plan(plan, report_text)
    references: dict[str, list[str]] = {}
    for index, case in enumerate(plan.cases, start):
        for name in dict.fromkeys(case.reference_repositories):
            if name not in case.backend_repositories:
                references.setdefault(name, []).append(f"TC-{index:03d}")
    if not references:
        return plan
    gaps = list(plan.gaps)
    for name, cases in references.items():
        if len(gaps) >= 180:
            break
        note = f"Source reference only. Deployment revision not verified for {name}"
        gaps.append(f"{note} ({', '.join(cases)})"[:1200])
    return plan.model_copy(update={"gaps": tuple(gaps)})


async def _missing_probes(
    runtime: TestRuntime, codex: CodexTestRunner, planned: PlannedTest, start: int = 0
) -> dict[int, str]:
    settings = runtime.settings
    missing: dict[int, str] = {}
    for index, case in enumerate(planned.plan.cases[start:], start):
        if not case.backend_repositories:
            continue
        try:
            kinds: set[TestEnvironment] = set()
            for platform, target in case.targets():
                _, kind, _ = _planned_target(settings, planned, platform, target)
                if kind is not None:
                    kinds.add(kind)
            await require_deployments(runtime, codex, case.backend_repositories, kinds)
        except PreflightError as exc:
            missing[index] = str(exc)
    return missing


def _planned_target(
    settings: AutoTestSettings, planned: PlannedTest, platform: Platform, target: str | None
) -> tuple[
    WebChoice | MobileEnvironmentChoice | None,
    TestEnvironment | None,
    tuple[PlatformProfile, PlatformEnvironment] | None,
]:
    """Use the same target and environment for probe validation and building."""
    if platform == "web":
        web = _target_choice(
            settings,
            target,
            {c.target: c for c in planned.web_targets},
            planned.web,
            select_web_environment,
        )
        selection = select_web_environment(settings, web, target_name=target)
        fallback = web or settings.web
        kind = fallback.environment if fallback else None
        return web, selection[1].kind if selection else kind, selection
    if platform == "android":
        android = _target_choice(
            settings,
            target,
            {c.target: c for c in planned.android_targets},
            planned.android,
            select_android_environment,
        )
        selection = select_android_environment(settings, android, target_name=target)
        return android, selection[1].kind if selection else None, selection
    ios = _target_choice(
        settings,
        target,
        {c.target: c for c in planned.ios_targets},
        planned.ios,
        select_ios_environment,
    )
    selection = select_ios_environment(settings, ios, target_name=target)
    legacy = ios_environment(settings.ios) if settings.ios else None
    return ios, selection[1].kind if selection else legacy, selection


@dataclass(slots=True)
class _CaseBuilds:
    runtime: TestRuntime
    planned: PlannedTest
    progress: RunProgress
    fixture_root: Path | None
    built: set[PlatformTarget] = field(default_factory=set[PlatformTarget])
    blockers: dict[PlatformTarget, str] = field(default_factory=dict[PlatformTarget, str])
    unresolved_cleanup: set[int] = field(default_factory=set[int])

    @asynccontextmanager
    async def prepare(
        self,
        codex: CodexTestRunner,
        index: int,
        attempt: int,
        rejected: RejectedData | None,
    ) -> AsyncGenerator[PreparedCase]:
        case = self.planned.plan.cases[index]
        if case.preparation is None:
            if "{{fixture}}" in case.model_dump_json():
                raise PreflightError("No preparation for the required test data.")
            yield PreparedCase(case)
            return
        self.progress.update(phase="preparing")
        targets = tuple(
            _planned_target(self.runtime.settings, self.planned, *target)
            for target in case.targets()
        )
        kinds: set[TestEnvironment | None] = {kind for _, kind, _ in targets}
        kind = next(iter(kinds), None)
        if kind is None or len(kinds) != 1:
            raise PreflightError("Test data needs a single verified QA environment.")
        run = self.progress.run
        session = DataSession(
            self.runtime,
            codex,
            self.fixture_root,
            kind,
            f"qa-{run.run_id.hex}-{run.results[index].case_id}-{attempt}",
            selections=tuple(
                (selection[0].name, selection[1].name) for _, _, selection in targets if selection
            ),
        )
        async with session.prepare(case, rejected=rejected) as prepared:
            assert run.plan
            cases = list(run.plan.cases)
            cases[index] = prepared.case.model_copy(
                update={"preparation": cases[index].preparation}
            )
            bound = run.plan.model_copy(update={"cases": tuple(cases)})
            self.progress.update(plan=redact_plan(bound, self.runtime.redactor))
            yield prepared

    async def ensure(self, case: Case) -> None:
        for target in case.targets():
            if target in self.blockers:
                raise PreflightError(self.blockers[target])
            if target in self.built:
                continue
            self.progress.update(phase="building")
            try:
                await self._build(target)
            except (LumonError, *_DRIVER_ERRORS, TimeoutError) as exc:
                label = self.runtime.redactor(platform_label(*target))
                detail = diagnostic_detail(f"{label} build", exc, self.runtime.redactor)
                self.blockers[target] = detail
                raise PreflightError(detail) from exc
            self.built.add(target)
        self.progress.update(phase="testing", revisions=self.runtime.sources.revisions)

    async def _build(self, selected: PlatformTarget) -> None:
        platform, target = selected
        async with asyncio.timeout(BUILD_TIMEOUT_SECONDS):
            choice, _, _ = _planned_target(self.runtime.settings, self.planned, platform, target)
            identity = await self.runtime.build(platform, choice=choice, target_name=target)
        self.record_build(selected, identity)

    def record_build(self, selected: PlatformTarget, identity: str) -> None:
        platform, target = selected
        targets = tuple(
            dict.fromkeys(item for case in self.planned.plan.cases for item in case.targets())
        )
        counts = Counter(item[0] for item in targets)
        key = platform
        if counts[platform] > 1 and target is not None:
            key = (
                f"{platform}:{target}"
                if self.runtime.redactor(target) == target
                else f"{platform}#{targets.index(selected) + 1}"
            )
        self.progress.update(
            builds={**self.progress.run.builds, key: self.runtime.redactor(identity)},
            revisions=self.runtime.sources.revisions,
        )


def _target_choice[Choice](
    settings: AutoTestSettings,
    target: str | None,
    choices: dict[str | None, Choice],
    legacy: Choice | None,
    select: Callable[
        [AutoTestSettings, Choice | None], tuple[PlatformProfile, PlatformEnvironment] | None
    ],
) -> Choice | None:
    if target in choices:
        return choices[target]
    if target is None and legacy is not None:
        return legacy
    try:
        default = select(settings, legacy)
    except PreflightError:
        return None  # An invalid legacy selection only blocks the default target.
    if default is None:
        return None
    if target is None:
        return choices.get(default[0].name)
    return legacy if default[0].name == target else None


def _covers_blocked_case(original: Case, follow_up: Case) -> bool:
    # An AC may have independent negative paths, roles and backend checks.
    return (
        set(original.ac_refs) <= set(follow_up.ac_refs)
        and original.primary_platform == follow_up.primary_platform
        and original.path == follow_up.path
        and set(original.targets()) <= set(follow_up.targets())
        and original.web_login_account == follow_up.web_login_account
        and original.ios_login_account == follow_up.ios_login_account
        and original.android_login_account == follow_up.android_login_account
        and set(original.backend_repositories) <= set(follow_up.backend_repositories)
        and set(original.capability_checks) <= set(follow_up.capability_checks)
    )


def _supersede_blockers(builds: _CaseBuilds, results: list[CaseResult], index: int) -> None:
    replacement = results[index]
    if replacement.status != "passed" or replacement.simulated is not False:
        return
    cases = builds.planned.plan.cases
    follow_up = cases[index]
    candidates: list[int] = []
    for position, earlier in enumerate(results[:index]):
        if earlier.status != "blocked" or earlier.superseded_by or earlier.question:
            continue
        if position in builds.unresolved_cleanup:
            continue
        if _covers_blocked_case(cases[position], follow_up):
            candidates.append(position)

    # A single AC can describe several distinct outcomes. Do not retire all of them
    # on a single pass when the intended replacement is ambiguous.
    if len(candidates) > 1:
        candidates = [i for i in candidates if cases[i].expected == follow_up.expected]
    for position in candidates:
        results[position] = results[position].model_copy(
            update={"superseded_by": replacement.case_id}
        )


async def _execute_cases(
    builds: _CaseBuilds,
    codex: CodexTestRunner,
    evidence: Path,
    *,
    start: int,
) -> None:
    runtime, progress = builds.runtime, builds.progress
    missing_probes = await _missing_probes(runtime, codex, builds.planned, start)
    for reason in dict.fromkeys(missing_probes.values()):
        progress.log.append(runtime.redactor(reason) + "\n")
    results = list(progress.run.results)
    for index, case in enumerate(builds.planned.plan.cases[start:], start):
        case_id = results[index].case_id
        blocker = missing_probes.get(index) or next(
            (builds.blockers[target] for target in case.targets() if target in builds.blockers), ""
        )
        if blocker:
            result = CaseResult(case_id=case_id, status="blocked", detail=runtime.redactor(blocker))
        else:
            progress.update(current_case_id=case_id, total_steps=len(case.steps))
            progress.log.append(f"Start {case_id}\n")
            try:
                result = await _test_case(builds, codex, index, case_id, evidence)
            except _CaseStopped as exc:
                results[index] = exc.result
                progress.update(results=tuple(results))
                raise
        results[index] = result
        if start:
            _supersede_blockers(builds, results, index)
        detail = next(
            (r.detail for r in reversed(results) if r.status == "blocked" and not r.superseded_by),
            "",
        )
        if result.status == "blocked":
            progress.log.append(f"{case_id} blocked: {detail}\n")
        progress.update(
            results=tuple(results),
            detail=detail,
            current_case_id=None,
            current_step=None,
            total_steps=None,
        )


def _ui_verdict(
    current: tuple[Observation, ...],
) -> tuple[Literal["passed", "review", "failed"], str]:
    if any(item.status == "failed" for item in current):
        return "failed", _observed(current)
    if not current or any(item.status == "review" for item in current):
        return "review", f"The visual result needs QA review. {_observed(current)}".strip()
    if any(not item.matched for item in current):
        return "failed", _observed(current)
    return "passed", _observed(current)


def _should_restart(prepared: PreparedCase, current: tuple[Observation, ...]) -> bool:
    return (
        not prepared.simulated
        and not prepared.case.ios_preserve_data
        and len(prepared.case.targets()) == 1
        and len(current) == 1
        and current[0].platform in ("ios", "android")
        and current[0].startup_stalled
    )


async def _test_case(
    builds: _CaseBuilds,
    codex: CodexTestRunner,
    index: int,
    case_id: str,
    evidence: Path,
) -> CaseResult:
    runtime, progress = builds.runtime, builds.progress
    observations: list[Observation] = []
    artifacts: list[Artifact] = []
    rejected: RejectedData | None = None
    sources: list[str] = []
    fallback_reason = ""
    simulated = False
    status, detail = "blocked", "Test data unavailable."
    try:
        for preparation_attempt in (1, 2):
            attempt = preparation_attempt
            async with builds.prepare(codex, index, attempt, rejected) as prepared:
                case = prepared.case
                simulated = prepared.simulated
                fallback_reason = prepared.fallback_reason
                if prepared.source:
                    sources.append(prepared.source)
                await builds.ensure(case)
                await runtime.verify_backends(case.backend_repositories, targets=case.targets())
                exercise = partial(_attempt, runtime, codex, progress.run, case, case_id, evidence)
                try:
                    current = await exercise(attempt, artifacts, progress.step, prepared.mock)
                    if attempt == 1 and _should_restart(prepared, current):
                        # Keep this record and its cleanup alive. Never replay preparation.
                        observations.extend(current)
                        progress.log.append(f"{case_id} · Startup stalled. Restart app once.\n")
                        progress.step(None)
                        attempt = 2
                        if current[0].platform == "ios":
                            target = current[0].target
                            if identity := await runtime.retry_ios_runtime(target):
                                builds.record_build(("ios", target), identity)
                        current = await exercise(attempt, artifacts, progress.step, prepared.mock)
                except _WrongData as exc:
                    if (
                        attempt != 1
                        or prepared.simulated
                        or not prepared.reference
                        or len(case.targets()) != 1
                    ):
                        raise
                    reason = redact_diagnostic(str(exc), runtime.redactor)[:500]
                    rejected = RejectedData(prepared.reference, reason)
                    progress.log.append(f"{case_id} · Recheck prerequisite · {reason}\n")
                    progress.step(None)
                    continue
                observations.extend(current)
                if not prepared.simulated and any(item.startup_stalled for item in current):
                    status, detail = "blocked", "App startup stalled. " + _observed(current)
                    break
                if prepared.simulated:
                    status, detail = "review", "Simulated data · UI only. " + _observed(current)
                    break
                status, detail = _ui_verdict(current)
                if case.capability_checks:
                    compared = await compare_capabilities(runtime, codex, case, case_id, attempt)
                    observations.extend(compared)
                    if gap := next((item for item in compared if not item.matched), None):
                        if status == "passed":
                            status = "review"
                        detail += f" Capability check needs review. {gap.actual}"
                break
    except asyncio.CancelledError as exc:
        raise _CaseStopped(
            CaseResult(
                case_id=case_id,
                status="not_run",
                detail="Execution interrupted before the case could be confirmed.",
                simulated=simulated,
                observations=tuple(observations),
                artifacts=tuple(artifacts),
            )
        ) from exc
    except (LumonError, *_DRIVER_ERRORS, TimeoutError) as exc:
        if isinstance(exc, CleanupError):
            builds.unresolved_cleanup.add(index)
        status, detail = "blocked", diagnostic_detail(case_id, exc, runtime.redactor)
    if rejected and rejected.reason not in detail:
        detail = f"Initial prerequisite rejected · {rejected.reason}. {detail}"
    if sources:
        detail = f"Test data · {', '.join(dict.fromkeys(sources))}. {detail}"
    if fallback_reason:
        detail += f" UI-only fallback · {fallback_reason}"
    return CaseResult(
        case_id=case_id,
        status=status,
        detail=report_text(redact_diagnostic(detail, runtime.redactor)),
        simulated=simulated,
        observations=tuple(observations),
        artifacts=tuple(artifacts),
    )


class _RecordingOptions(TypedDict, total=False):
    mock: WebMock | IosPreview
    ios_preserve_data: bool


@dataclass(slots=True)
class _AttemptFiles:
    case_id: str
    attempt: int
    paths: dict[PlatformTarget, Path]
    mock: WebMock | IosPreview | None = None
    recordings: dict[PlatformTarget, Recording | IosRecording | AndroidRecording] = field(
        default_factory=dict[PlatformTarget, Recording | IosRecording | AndroidRecording]
    )
    screenshots: list[Artifact] = field(default_factory=list[Artifact])

    @asynccontextmanager
    async def record(
        self,
        runtime: TestRuntime,
        target: PlatformTarget,
        login_account: str | None,
        *,
        preserve: bool = False,
    ) -> AsyncGenerator[Recording | IosRecording | AndroidRecording]:
        options: _RecordingOptions = {}
        if self.mock:
            options["mock"] = self.mock
        if preserve:
            options["ios_preserve_data"] = True
        async with runtime.record(
            target[0],
            self.paths[target],
            target_name=target[1],
            login_account=login_account,
            **options,
        ) as recording:
            self.recordings[target] = recording
            yield recording

    async def capture_launch(
        self,
        target: PlatformTarget,
        recording: IosRecording | AndroidRecording,
        runtime: TestRuntime,
    ) -> None:
        screenshot = await _save_screenshot(
            recording,
            case_id=self.case_id,
            target=target,
            attempt=self.attempt,
            stalled_launch=True,
        )
        if screenshot is None:
            return
        self.screenshots.append(screenshot)
        try:
            async with asyncio.timeout(15):
                await capture_stalled_launch(recording)
        except (LumonError, TimeoutError, OSError):
            recording.path.unlink(missing_ok=True)
            if runtime.log:
                runtime.log.append("Startup video unavailable. Kept the screenshot.\n")

    async def screenshot(self, target: PlatformTarget) -> None:
        screenshot = await _save_screenshot(
            self.recordings[target], case_id=self.case_id, target=target, attempt=self.attempt
        )
        if screenshot is not None:
            self.screenshots.append(screenshot)


async def _attempt(
    runtime: TestRuntime,
    codex: CodexTestRunner,
    run: TestRun,
    case: Case,
    case_id: str,
    evidence: Path,
    attempt: int,
    artifacts: list[Artifact],
    on_step: Callable[[int | None], None],
    mock: WebMock | IosPreview | None = None,
) -> tuple[Observation, ...]:
    paths: dict[PlatformTarget, Path] = {}
    for number, (platform, target) in enumerate(case.targets(), 1):
        extension = "mp4" if platform == "ios" else "webm"
        label = f"{platform}-{number}" if target is not None else platform
        name = f"{run.issue_key[:80]}-{run.run_id}-{case_id}-{label}-{attempt}.{extension}"
        paths[platform, target] = evidence / name
    files = _AttemptFiles(case_id, attempt, paths, mock)
    try:
        observations = await _ordered_steps(runtime, codex, run, case, files, on_step)
    finally:
        artifacts.extend(_finalized_recordings(files.recordings, case_id, attempt))
        artifacts.extend(files.screenshots)
    count = sum(file.kind == "video" and file.attempt == attempt for file in artifacts)
    count += sum(
        isinstance(recording, (IosRecording, AndroidRecording))
        and not recording.visual_evidence
        and not any(file.filename == recording.path.name for file in artifacts)
        for recording in files.recordings.values()
    )
    if count != len(case.targets()):
        raise PreflightError(
            "The Auto Test recording did not finalize for every exercised platform."
        )
    return tuple(observations)


async def _ordered_steps(
    runtime: TestRuntime,
    codex: CodexTestRunner,
    run: TestRun,
    case: Case,
    files: _AttemptFiles,
    on_step: Callable[[int | None], None],
) -> tuple[Observation, ...]:
    def destination(step: Step) -> PlatformTarget:
        return step.platform, step.target

    accounts = {
        "web": case.web_login_account,
        "android": case.android_login_account,
        "ios": case.ios_login_account,
    }
    remaining = Counter(map(destination, case.steps))
    observations: list[Observation] = []
    sessions: dict[PlatformTarget, AsyncExitStack] = {}
    index = 1
    async with AsyncExitStack() as stack:
        for target, group in groupby(case.steps, key=destination):
            platform, name = target
            scenario = tuple(group)
            on_step(index)
            if runtime.log:
                runtime.log.append(
                    f"{files.case_id} attempt {files.attempt} · Explore {platform_label(*target)}\n"
                )
            if target not in sessions:
                session = await stack.enter_async_context(AsyncExitStack())
                sessions[target] = session
                preserve = platform == "ios" and case.ios_preserve_data
                await session.enter_async_context(
                    files.record(runtime, target, accounts[platform], preserve=preserve)
                )
                session.push_async_callback(files.screenshot, target)
            recording = files.recordings[target]
            observation = await _explore(
                runtime,
                codex,
                run,
                case.model_copy(update={"steps": scenario}),
                recording,
                name,
                files.attempt,
                tuple(observations),
            )
            if (
                isinstance(recording, (IosRecording, AndroidRecording))
                and observation.startup_stalled
                and not recording.visual_evidence
            ):
                await files.capture_launch(target, recording, runtime)
                if recording.path.is_file():
                    observation = observation.model_copy(update={"recording": recording.path.name})
            observations.append(observation)
            index += len(scenario)
            remaining[target] -= len(scenario)
            # Keep the same session for a later return, including cleanup after another device.
            if platform != "web" and not remaining[target]:
                await sessions[target].aclose()
    return tuple(observations)


async def _explore(
    runtime: TestRuntime,
    codex: CodexTestRunner,
    run: TestRun,
    case: Case,
    recording: Recording | IosRecording | AndroidRecording,
    target: str | None,
    attempt: int,
    prior: tuple[Observation, ...],
) -> Observation:
    expected, prompt = _visual_prompt(
        runtime.redactor, run, case, recording, target, prior, attempt
    )
    platform: Platform
    if isinstance(recording, Recording):
        platform = "web"
        result = await recording.window.explore(
            codex,
            runtime.sources.workspace,
            login=recording.login,
            log=runtime.log,
            prompt=prompt,
            schema=_WebOutcome.model_json_schema(),
            instructions=_VISUAL_RULES
            + " Verify only this scenario. Leave later targets to Lumon.",
        )
        reply, confirmed, uncertain = result.text, result.confirmed, result.uncertain_action
    else:
        platform = "android" if isinstance(recording, AndroidRecording) else "ios"
        reply, confirmed, uncertain = await _mobile_turn(runtime, codex, case, recording, prompt)
    try:
        schema = _WebOutcome if platform == "web" else _MobileOutcome
        outcome = schema.model_validate_json(reply)
    except ValidationError:
        raise PreflightError(f"Codex returned an invalid {platform} Auto Test result.") from None
    if not confirmed and outcome.status != "review":
        label = {"ios": "Simulator", "web": "Chromium", "android": "Android"}[platform]
        outcome = _MobileOutcome(
            status="review", detail=f"Codex did not confirm a screen observation on {label}."
        )
    if uncertain and outcome.status in {"startup_stalled", "wrong_data"}:
        outcome = _MobileOutcome(
            status="review", detail=("An action timed out. No replay. " + outcome.detail)[:500]
        )
    if outcome.status == "startup_stalled" and (
        isinstance(recording, Recording) or not _before_input(recording)
    ):
        outcome = _MobileOutcome(
            status="review", detail="Loading stalled after interaction. No replay."
        )
    if outcome.status == "wrong_data":
        raise _WrongData(redact_diagnostic(outcome.detail, runtime.redactor))
    status: VisualStatus = "review" if outcome.status == "startup_stalled" else outcome.status
    return Observation(
        platform=platform,
        target=target,
        expected=expected,
        actual=redact_diagnostic(outcome.detail, runtime.redactor)[:500],
        matched=status == "passed",
        visible=status != "review",
        status=status,
        startup_stalled=outcome.status == "startup_stalled",
        recording=recording.path.name if recording.visual_evidence else None,
        attempt=attempt,
        video_seconds=round(time.monotonic() - recording.started, 1)
        if recording.visual_evidence
        else None,
    )


async def _mobile_turn(
    runtime: TestRuntime,
    codex: CodexTestRunner,
    case: Case,
    recording: IosRecording | AndroidRecording,
    prompt: str,
) -> tuple[str, bool, bool]:
    recovery: ComputerUseRecovery | None = None
    if isinstance(recording, IosRecording) and recording.preview_documents:
        if not recording.preview:
            raise PreflightError("No initial iOS preview screen.")
        screen, screenshot = recording.preview
        initial = f"Screenshot size in pixels: {screen.image_size}."
        reply = await codex.turn(
            prompt,
            screen.preview_tool(recording.preview_documents),
            _MobileOutcome.model_json_schema(),
            instructions=f"{_PREVIEW_RULES} {initial}",
            timeout=None,
            screenshot=screenshot,
        )
        confirmed = screen.actions > 0
    elif isinstance(recording, AndroidRecording):
        tool = AutoTestTool(
            name="test_screen",
            description=(
                "Observe, click, drag, wait or type. For login, type exact profile "
                "placeholders only in the matching fields. Keep passwords masked."
            ),
            input_schema=AndroidRequest.model_json_schema(),
            handle=recording.handle,
            max_calls=80,
        )
        reply = await codex.turn(
            prompt,
            tool,
            _MobileOutcome.model_json_schema(),
            instructions=_ANDROID_RULES,
            timeout=None,
            screenshot=await recording.capture_png(),
        )
        confirmed = recording.observations > 0
    else:
        recovery = ComputerUseRecovery(partial(_recover_ios_window, recording), runtime.log)
        device_tool = ios_device_tool(
            recording, recovery, runtime.redactor, test_data=case.test_data
        )
        instructions = (
            f"Use {recording.host.value} ({recording.host.names[0]}). "
            f"The worker device ID is {recording.build.udid}. {_IOS_RULES}"
        )
        if device_tool and recording.app_pid and recording.host is IosHost.DEVICE_HUB:
            instructions += " Use reconnect if Device Hub loses this window."
        async with codex.session(
            computer_use=recording.host, workspace=runtime.sources.workspace
        ) as session:
            session.recovery = recovery
            reply = await session.turn(
                prompt,
                device_tool,
                _MobileOutcome.model_json_schema(),
                instructions=instructions,
                timeout=None,
            )
            confirmed = not recovery.needs_screen and (
                COMPUTER_USE_SERVER in session.successful_mcp_servers
            )
    return reply, confirmed, bool(recovery and recovery.uncertain_action)


def _before_input(recording: IosRecording | AndroidRecording) -> bool:
    if isinstance(recording, AndroidRecording):
        return not recording.interacted
    return (
        not recording.preserved
        and not recording.login_started.is_set()
        and not (recording.login and recording.login.setup)
    )


async def _recover_ios_window(recording: IosRecording) -> None:
    await reconnect_screen(recording.build.udid, recording.host)
    screen = await recording.scoped_screen()
    await screen.require_target()


async def _ios_device_action(
    recording: IosRecording, request: _IosDeviceRequest, redact: Redact
) -> None:
    if not recording.app_pid or request.account_id is not None:
        raise PreflightError("Use a running iOS test app without an account argument.")
    if request.field == "reconnect":
        await _recover_ios_window(recording)
        return
    screen = await recording.scoped_screen()
    await screen.require_target()
    recording.login_started.set()  # A subsequent stall must never replay this scenario.
    if request.field == "relaunch":
        await recording.relaunch()
    else:
        await open_qa_link(recording.build.udid, request.url or "", recording.link_origins, redact)
        # Let the URL handler take focus before rejecting a browser fallback.
        await asyncio.sleep(0.5)
        await screen.require_target()


def ios_device_tool(
    recording: IosRecording,
    recovery: ComputerUseRecovery | None = None,
    redact: Redact | None = None,
    *,
    test_data: str = "",
) -> AutoTestTool | None:
    if recording.preview_documents or recording.preview:
        return None
    login = recording.login
    accounts = dict(login.accounts) if login else {}
    if not accounts and not recording.app_pid:
        return None

    clean = redact or TestRedactor()
    description = "With null account_id, reconnect or relaunch with local data."
    if accounts:
        description += (
            " Focus the matching login field first. Use username for email. "
            "Fill passwords only in masked fields. Verify input."
        )
    if recording.link_origins:
        description += " Use open_url for credential-free HTTPS links on listed origins."
        if approved_link(test_data, recording.link_origins, clean):
            description += " Set url to 'test_data' for the case link including its hidden query."

    async def operate(arguments: object) -> dict[str, str]:
        request = _IosDeviceRequest.model_validate(arguments)
        if request.field != "open_url" and request.url is not None:
            raise PreflightError("Supply a URL only for open_url.")
        if request.field == "open_url" and request.url == "test_data":
            request = request.model_copy(update={"url": test_data})
        if request.field in {"reconnect", "relaunch", "open_url"}:
            await _ios_device_action(recording, request, clean)
            if recovery:
                recovery.needs_screen = True
            return {"type": "inputText", "text": "Inspect this device with get_app_state."}
        account = accounts.get(request.account_id or "")
        if account is None:
            raise PreflightError("The selected iOS account is unavailable for this environment.")
        if request.field == "password":
            if account.password is None:
                raise PreflightError("The selected iOS account needs a password.")
            value = account.password.get_secret_value()
        else:
            value = account.username
        if login and request.account_id != login.reference:
            recording.other_account_used = True
        recording.login_started.set()
        screen = await recording.scoped_screen()
        await screen.fill_focused_login(value)
        return {"type": "inputText", "text": "Input sent. Verify the focused field."}

    return AutoTestTool(
        name="fill_ios_login" if accounts else "ios_device",
        description=description,
        input_schema=_IosDeviceRequest.model_json_schema(),
        handle=operate,
        max_calls=8,
    )


def _visual_prompt(
    redactor: TestRedactor,
    run: TestRun,
    case: Case,
    recording: Recording | IosRecording | AndroidRecording,
    target: str | None,
    prior: tuple[Observation, ...],
    attempt: int,
) -> tuple[str, str]:
    redact = partial(redact_diagnostic, redact=redactor)
    expected = redact(case.expected)
    device: dict[str, object]
    if isinstance(recording, Recording):
        platform, label = "web", "Web"
        device = {}
    elif isinstance(recording, AndroidRecording):
        platform, label = "android", "Android"
        device = {"package": recording.build.app.package}
    else:
        platform, label = "ios", "iOS"
        device = {"simulator": SIMULATOR_NAME, "bundle_id": recording.build.bundle_id}
        if recording.link_origins:
            device["approved_link_origins"] = list(recording.link_origins)
        if recording.preserved:
            device["preserved_app_data"] = True
    context = {
        "case": redact(case.title),
        "attempt": attempt,
        "acceptance_criteria": [
            redact(criterion.quote)
            for criterion in (run.plan.criteria if run.plan is not None else ())
            if criterion.id in case.ac_refs
        ],
        "target": redact(target or label),
        **device,
        "preconditions": redact(case.preconditions),
        "test_data": redact(case.test_data),
        f"{platform}_scenario": [
            redact(step.action)
            for step in case.steps
            if step.platform == platform and step.target == target
        ],
        "expected": expected,
        "prior_observations": [
            {
                "target": redact(item.target) if item.target else None,
                "actual": redact(item.actual),
                "status": item.status,
            }
            for item in prior
        ],
        **_login_context(
            recording.login,
            redact,
            platform=platform,
        ),
    }
    return expected, json.dumps(context, ensure_ascii=False)


def _login_context(
    login: PlatformLogin | None, redact: Redact, *, platform: Platform
) -> dict[str, object]:
    if login is None or not login.accounts:
        return {}
    profiles: list[dict[str, str]] = []
    for reference, account in login.accounts:
        if platform == "web" and reference != login.reference:
            continue
        profile = {"id": reference, "note": redact(account.note)}
        if platform != "android":
            profile["username_kind"] = "email" if "@" in account.username else "username"
        else:
            profile["username"] = "{{" + reference + ".username}}"
            if account.password:
                profile["password"] = "{{" + reference + ".password}}"
        profiles.append(profile)
    if not profiles:
        return {}
    return {"login_profiles": profiles, "preferred_login_profile": login.reference}


def _finalized_recordings(
    recordings: dict[PlatformTarget, Recording | IosRecording | AndroidRecording],
    case_id: str,
    attempt: int,
) -> list[Artifact]:
    artifacts: list[Artifact] = []
    for (platform, target), recording in recordings.items():
        path = recording.path
        if not path.is_file() or (size := path.stat().st_size) <= 100:
            continue
        path.chmod(0o600)
        artifacts.append(
            Artifact(
                filename=path.name,
                kind="video",
                size=size,
                case_id=case_id,
                platform=platform,
                target=target,
                attempt=attempt,
            )
        )
    return artifacts


async def _save_screenshot(
    recording: Recording | IosRecording | AndroidRecording,
    *,
    case_id: str,
    target: PlatformTarget,
    attempt: int,
    stalled_launch: bool = False,
) -> Artifact | None:
    if isinstance(recording, (IosRecording, AndroidRecording)) and not recording.visual_evidence:
        if not stalled_launch or not _before_input(recording):
            return None
    path = recording.path.with_suffix(".png")
    try:
        async with asyncio.timeout(5):
            image = await recording.capture_png()
        with NamedTemporaryFile(dir=path.parent, delete_on_close=False) as stream:
            stream.write(image)
            stream.close()
            Path(stream.name).replace(path)
    except (LumonError, *_DRIVER_ERRORS, TimeoutError) as exc:
        if isinstance(recording, IosRecording) and recording.log:
            recording.log.append(
                f"Optional iOS evidence screenshot unavailable ({type(exc).__name__}).\n"
            )
        # A missing screenshot does not invalidate recorded checks.
        return None
    return Artifact(
        filename=path.name,
        kind="screenshot",
        size=len(image),
        case_id=case_id,
        platform=target[0],
        target=target[1],
        attempt=attempt,
    )


def _observed(observations: tuple[Observation, ...]) -> str:
    return " | ".join(
        f"{platform_label(item.platform, item.target)}: {item.expected} → {item.actual}"
        for item in observations
    )[:1800]


async def _until_stopped(
    store: RunStore,
    run_id: UUID,
    operation: Coroutine[object, object, None],
) -> None:
    task = asyncio.create_task(operation)
    try:
        async with asyncio.timeout(AUTO_TEST_TIMEOUT_SECONDS):
            while not task.done():
                if store.stopping(run_id):
                    raise _Stopped()
                await asyncio.wait((task,), timeout=0.5)
        await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def _update(store: RunStore, run: TestRun, **changes: object) -> TestRun:
    updated = run.model_copy(update=changes)
    store.save(updated)
    return updated


def _require_settings(settings: AutoTestSettings, *, needs_query: bool) -> None:
    if not settings.jira_site or not settings.jira_project:
        raise PreflightError("Configure the Jira site and project.")
    if needs_query and not settings.trigger_jql:
        raise PreflightError("Configure the Auto Test trigger JQL.")


def _require_run_scope(run: TestRun, workspace_id: UUID, settings: AutoTestSettings) -> None:
    if (
        run.workspace_id != workspace_id
        or run.jira_site != settings.jira_site
        or run.issue_key.rsplit("-", 1)[0] != settings.jira_project
    ):
        raise PreflightError("This Auto Test run belongs to a different Jira scope.")
