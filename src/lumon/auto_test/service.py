"""Select Jira work, execute bounded acceptance cases and publish their receipts."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Literal
from uuid import UUID, uuid4

from pydantic import ValidationError

from lumon.agents.agent.config import AgentConfig, AgentConfigStore
from lumon.agents.agent.runner import AgentRunner, create_agent_runner
from lumon.auto_test.clarifications import Answered, check_answers, claim_retest
from lumon.auto_test.config import AUTO_TEST_TIMEOUT_SECONDS, AutoTestSettings, jira_status_matches
from lumon.auto_test.control import RunControl
from lumon.auto_test.diagnostics import TestRedactor, redact_diagnostic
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
    PollResult,
    PreflightReport,
    RunStage,
    StageTiming,
    TestRun,
)
from lumon.auto_test.platforms import platform_profiles, platform_targets
from lumon.auto_test.preflight import inspect_preflight
from lumon.auto_test.prompts import test_prompt
from lumon.auto_test.sources import Sources
from lumon.auto_test.store import RunStore, test_worker_lock
from lumon.errors import LumonError, PreflightError, WorkspaceNotFoundError
from lumon.usage import record_usage
from lumon.workspace.registry import WorkspaceRegistry
from lumon.workspace.repository_worktree import verify_read_worktree
from lumon.workspace.settings import WorkspaceSettingsStore


class _Stopped(Exception):
    pass


@dataclass(frozen=True, slots=True)
class _Candidate:
    issue: JiraIssue
    pilot: bool
    answered: Answered | None
    resume_status: str | None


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

    def _runner(self, agent: AgentConfig) -> AgentRunner:
        return create_agent_runner(
            agent,
            codex_home=self.agent_config_store.codex_home,
            ephemeral=True,
            exclude_environment_prefixes=("LUMON_QA_",),
        )

    async def preflight(self, workspace_id: UUID) -> PreflightReport:
        workspace = self._workspace(workspace_id)
        settings = self.effective_settings(workspace_id)
        agent = self.agent_config_store.load_or_default().for_scenario("auto-test")
        return await inspect_preflight(
            settings,
            codex=self._runner(agent),
            repositories=frozenset(
                repo.name for repo in Sources(workspace, "preflight").registered()
            ),
            environment=os.environ,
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
            store.prune_expired_evidence()
            try:
                return await self._poll(
                    store, workspace, workspace_id, settings, retest, pilot_issue
                )
            except LumonError as exc:
                return store.save_poll(
                    PollResult(
                        status="failed",
                        detail=redact_diagnostic(
                            str(exc), TestRedactor.from_settings(settings, os.environ)
                        ),
                    )
                )

    async def _answered(
        self,
        gateway: TestJira,
        store: RunStore,
        workspace_id: UUID,
        settings: AutoTestSettings,
        runs: tuple[TestRun, ...],
        redact: TestRedactor,
    ) -> Answered | None:
        # Only look behind the latest attempt for a provably unstarted retest.
        latest: dict[str, TestRun] = {}
        previous: dict[str, TestRun] = {}
        for run in reversed(runs):
            if run.workspace_id != workspace_id:
                continue
            if run.issue_key in latest:
                previous[run.issue_key] = latest[run.issue_key]
            latest[run.issue_key] = run
        for key, run in latest.items():
            if run.jira.done_confirmed or key.rsplit("-", 1)[0] != settings.jira_project:
                continue
            try:
                answered = await check_answers(
                    gateway, store, settings, run, redact, previous=previous.get(key)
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

    async def _select(
        self,
        gateway: TestJira,
        store: RunStore,
        workspace_id: UUID,
        settings: AutoTestSettings,
        redact: TestRedactor,
        *,
        retest: UUID | None,
        pilot_issue: str | None,
    ) -> _Candidate | None:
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
            return None
        issue = replace(
            issue,
            title=redact(issue.title),
            evidence=redact(issue.evidence),
            references=tuple(map(redact, issue.references)),
            unread_attachments=tuple(map(redact, issue.unread_attachments)),
            answers=tuple(
                answer.model_copy(
                    update={"question": redact(answer.question), "quote": redact(answer.quote)}
                )
                for answer in issue.answers
            ),
        )
        return _Candidate(issue, pilot, answered, resume_status)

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
        redact = TestRedactor.from_settings(settings, os.environ)
        candidate = await self._select(
            gateway, store, workspace_id, settings, redact, retest=retest, pilot_issue=pilot_issue
        )
        if candidate is None:
            detail = (
                "The Jira issue does not match the trigger query." if retest or pilot_issue else ""
            )
            return store.save_poll(PollResult(status="idle", detail=detail))
        issue = candidate.issue
        answered = candidate.answered
        started_at = datetime.now(UTC)
        run = TestRun(
            answered_run_id=answered.run.run_id if answered else None,
            answers=issue.answers,
            reply_round=answered.run.reply_round + 1 if answered else 0,
            run_id=answered.pending_id if answered and answered.pending_id else uuid4(),
            workspace_id=workspace_id,
            jira_site=settings.jira_site,
            issue_key=issue.key,
            issue_title=issue.title,
            pilot=candidate.pilot,
            started_at=started_at,
            stage_timings=(StageTiming(stage="preflight", started_at=started_at),),
        )
        if answered is None:
            store.save(run)
            store.save_poll(PollResult(status="ran", run_id=run.run_id))
        run = await self._claim_and_run(run, candidate, gateway, store, workspace, settings, redact)
        if run is None:
            return store.save_poll(PollResult(status="idle"))
        if run.status == "blocked" or (
            run.status == "completed" and (not run.pilot or run.has_blockers)
        ):
            await JiraPublisher(gateway, store, redact).publish(
                run,
                qa_status=settings.qa_status,
                blocked_status=settings.blocked_status,
                done_status=settings.done_status,
            )
        return store.save_poll(PollResult(status="ran", run_id=run.run_id))

    async def _claim_and_run(
        self,
        run: TestRun,
        candidate: _Candidate,
        gateway: TestJira,
        store: RunStore,
        workspace: Path,
        settings: AutoTestSettings,
        redact: TestRedactor,
    ) -> TestRun | None:
        answered = candidate.answered
        reviewed_source = None
        try:
            agent = self.agent_config_store.load_or_default().for_scenario("auto-test")
            codex = self._runner(agent)
            if not codex.is_available() or not await asyncio.to_thread(codex.is_authenticated):
                raise PreflightError("Install and sign in to Codex CLI.")
            run = _transition(
                None if answered else store,
                run,
                model_name=agent.agent_model,
                phase="claiming",
                jira=run.jira.model_copy(update={"qa_claim_status": "pending"}),
            )
            if answered:
                reviewed_source = await claim_retest(
                    gateway, store, settings, answered, run.run_id, redact
                )
                if reviewed_source is None:
                    return None
            else:
                await gateway.start_testing(
                    run.issue_key,
                    settings.qa_status,
                    allow_in_qa=run.pilot
                    or jira_status_matches(candidate.resume_status, settings.qa_status),
                )
        except LumonError as exc:
            if answered:
                # Keep eligibility on the question. A failed poll must not supersede it.
                raise
            rejected = isinstance(exc, JiraError) and exc.rejected
            claim_status = "none" if rejected else run.jira.qa_claim_status
            run = _transition(
                store,
                run,
                status="blocked",
                phase="finished",
                detail=redact_diagnostic(str(exc), redact),
                jira=run.jira.model_copy(update={"qa_claim_status": claim_status}),
            )
        else:
            run = _transition(
                store,
                run,
                phase="preparing",
                jira=run.jira.model_copy(update={"qa_claim_status": "confirmed"}),
            )
            if reviewed_source:
                # The claimed child must be durable before the source records the answer.
                store.save(reviewed_source)
                store.save_poll(PollResult(status="ran", run_id=run.run_id))
            with record_usage(
                self.registry.layout.root,
                run.workspace_id,
                "auto-test",
                run_id=str(run.run_id),
                issue_key=run.issue_key,
                model=agent.agent_model,
                effort=agent.agent_reasoning_effort,
            ) as usage:
                run = await self._run(run, store, workspace, candidate.issue, settings, codex)
                usage.status = run.status
        return run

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
            if not run.evidence_expired:
                await asyncio.to_thread(store.verify_evidence, run)
            redact = TestRedactor.from_settings(settings, os.environ)
            return await JiraPublisher(self.jira(run.jira_site), store, redact).publish(
                run,
                qa_status=settings.qa_status,
                blocked_status=settings.blocked_status,
                done_status=settings.done_status,
            )

    async def complete_card(self, workspace_id: UUID, run_id: UUID, *, done_status: str) -> None:
        """Record the operator's decision separately from the automated verdict."""
        store = self.store(workspace_id)
        with test_worker_lock(self.registry.layout.root, workspace_id) as locked:
            if not locked:
                raise PreflightError("Wait for the active Auto Test worker before completing.")
            settings = self.effective_settings(workspace_id)
            run = store.load(run_id)
            _require_run_scope(run, workspace_id, settings)
            if done_status != settings.done_status:
                raise PreflightError(
                    "The Jira completion status changed. Reload before completing."
                )
            if run.pilot or run.status == "running" or not store.is_latest(run):
                raise PreflightError("Only the latest finished non-pilot run can be completed.")
            if run.jira.done_confirmed:
                return
            await self.jira(run.jira_site).finish_testing(
                run.issue_key,
                qa_status=settings.qa_status,
                blocked_status=settings.blocked_status,
                target=settings.done_status,
            )
            receipt = run.jira.model_copy(
                update={
                    "done_confirmed": True,
                    "block_confirmed": False,
                    "manually_completed_at": datetime.now(UTC),
                }
            )
            try:
                store.save(run.model_copy(update={"jira": receipt}))
            except (OSError, PreflightError) as exc:
                raise PreflightError(
                    "Jira confirmed completion. Retry to save the local record."
                ) from exc

    def reset_card(
        self,
        workspace_id: UUID,
        run_id: UUID,
        attempt_ids: tuple[UUID, ...],
        *,
        permanent: bool = False,
    ) -> None:
        store = self.store(workspace_id)
        with test_worker_lock(self.registry.layout.root, workspace_id) as locked:
            if not locked:
                raise PreflightError(
                    "Wait for the active Auto Test worker before changing test history."
                )
            selected = store.load(run_id)
            _require_run_scope(selected, workspace_id, self.effective_settings(workspace_id))
            if permanent:
                store.delete_issue(selected, attempt_ids)
            else:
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
        codex: AgentRunner,
    ) -> TestRun:
        directory = store.directory(run.run_id)
        sources = Sources(workspace, f"auto-test-{run.run_id}")
        redact = TestRedactor.from_settings(settings, os.environ)
        profiles = platform_profiles(settings)
        control = RunControl(
            store,
            run,
            issue,
            frozenset(p.platform for p in profiles),
            directory / "inbox",
            redact,
            targets=frozenset((p.platform, redact(p.name)) for p in profiles),
            sources=sources,
        )
        try:
            with TemporaryDirectory(prefix="test-", dir=directory) as scratch:
                control.inbox = Path(scratch) / "inbox"
                control.inbox.mkdir(mode=0o700)
                await _until_stopped(
                    store,
                    run.run_id,
                    _execute(control, settings, codex, sources),
                )
            run = control.run
            if not run.report:
                raise PreflightError("Agent exited without submitting an acceptance report.")
            tested = any(item.status in {"passed", "failed", "review"} for item in run.results)
            status = "completed" if tested or run.report.manual_only else "blocked"
            run = run.model_copy(update={"status": status})
            if not run.pilot or run.has_blockers:
                run = await prepare_recording(run, directory / "evidence")
        except _Stopped:
            run = control.run.model_copy(
                update={"status": "stopped", "detail": "Stopped by the operator."}
            )
        except asyncio.CancelledError:
            run = control.run.model_copy(
                update={"status": "interrupted", "detail": "The worker stopped."}
            )
        except (LumonError, OSError, ValueError, TimeoutError) as exc:
            detail = "Auto Test could not complete. Check the local tools and settings."
            if isinstance(exc, TimeoutError):
                detail = "Time limit reached."
            elif isinstance(exc, LumonError):
                detail = redact_diagnostic(str(exc), redact)[:1200]
            run = control.run.model_copy(
                update={"status": "blocked", "detail": detail, "summary": None}
            )
        finally:
            await sources.close()
        return _transition(
            store,
            run,
            revisions=sources.revisions,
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
            key
            for key, run in latest.items()
            if run.jira.done_confirmed or not run.awaiting_legacy_clarification
        )
    key = await gateway.candidate(settings, claimed, issue_key)
    return await gateway.issue(key) if key is not None else None


def _fetch_url_files(settings: AutoTestSettings, scratch: Path) -> dict[int, Path]:
    # Keep credentials out of the prompt, command arguments and child process environment.
    # The worker owns this private temporary directory and removes it on exit.
    paths: dict[int, Path] = {}
    for number, (_, env) in platform_targets(settings).items():
        if env.fetch_url:
            with NamedTemporaryFile(dir=scratch, delete=False) as stream:
                stream.write(env.fetch_url.get_secret_value().encode())
                paths[number] = Path(stream.name)
    return paths


async def _execute(
    control: RunControl,
    settings: AutoTestSettings,
    codex: AgentRunner,
    sources: Sources,
) -> None:
    registered = sources.registered()
    if not registered:
        raise PreflightError("Register a Workspace repository before testing.")
    registered_names = {repo.name for repo in registered}
    if any(profile.repository not in registered_names for profile in platform_profiles(settings)):
        raise PreflightError("Select registered Workspace repositories.")
    control.run = _transition(
        control.store, control.run, phase="testing", revisions=sources.revisions
    )
    (control.store.directory(control.run.run_id) / "evidence").mkdir(mode=0o700)
    prompt = test_prompt(
        control.run,
        control.issue,
        settings,
        sources,
        control.inbox,
        os.environ,
        control.redact,
        _fetch_url_files(settings, control.inbox.parent),
    )
    async with control.listen():
        try:
            response = await codex.run(sources.workspace, prompt)
        except Exception as exc:
            # Provider errors can contain the entire private request.
            raise PreflightError(f"Auto Test Agent failed ({type(exc).__name__}).") from None
    if response.status != "succeeded":
        raise PreflightError("Auto Test Agent did not finish successfully.")
    for source in sources.pinned.values():
        if not await asyncio.to_thread(
            verify_read_worktree,
            sources.workspace,
            source.repository,
            sources.task,
            source.worktree,
        ):
            raise PreflightError("The pinned source changed during testing.")
    await asyncio.to_thread(control.store.verify_evidence, control.run)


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
        if store.stopping(run_id):
            raise _Stopped()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


def _transition(
    store: RunStore | None,
    run: TestRun,
    *,
    phase: RunStage | Literal["finished"],
    **changes: object,
) -> TestRun:
    # Close the previous stage and open its successor in the same persisted snapshot.
    now = datetime.now(UTC)
    timings = run.stage_timings
    if timings:
        completed = timings[-1].model_copy(update={"finished_at": now})
        timings = (*timings[:-1], completed)
    if phase == "finished":
        changes["finished_at"] = now
    else:
        timings = (*timings, StageTiming(stage=phase, started_at=now))
    updated = run.model_copy(update={**changes, "phase": phase, "stage_timings": timings})
    if store is not None:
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
