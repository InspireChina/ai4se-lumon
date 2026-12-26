"""Shared scheduled and resumed Auto Delivery execution."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

from lumon.agents.agent.config import AgentConfig, AgentConfigStore
from lumon.agents.agent.model import AgentErrorCode, AgentEvent, AgentProgress, AgentResult
from lumon.agents.agent.prompt import render_automation_prompt
from lumon.agents.agent.runner import AgentRunner, create_agent_runner
from lumon.agents.agent.workspace_context import WorkspaceContextBuilder
from lumon.auto_test.diagnostics import TestRedactor
from lumon.delivery.control import acknowledge_stop, prepare_resume, require_owned, save_checkpoint
from lumon.delivery.discovery import Discovery, matches_jira_scope
from lumon.delivery.model import (
    DeliveryActivity,
    DeliveryEvent,
    DeliveryPoll,
    DeliveryPollState,
    DeliveryRun,
    DeliveryState,
)
from lumon.delivery.platforms import delivery_platforms, platform_context
from lumon.delivery.scheduler import delivery_lock, delivery_receipt_lock, execution_lock
from lumon.delivery.service import DeliveryService
from lumon.delivery.store import DeliveryRunStore
from lumon.errors import AgentRuntimeError, LumonError, PreflightError
from lumon.observability import redact_text
from lumon.tools.jira_delivery import (
    JiraDeliveryCandidate,
    JiraDeliveryTrigger,
    scope_delivery_query,
)
from lumon.tools.worker import start_worker
from lumon.usage import record_usage
from lumon.workspace.config import load_workspace_config
from lumon.workspace.registry import UserStateLayout, WorkspaceRegistry
from lumon.workspace.settings import AutoDeliverySettings, WorkspaceSettingsStore

_DETECTION_TIMEOUT_SECONDS = 30


async def run_poll(
    workspace: Path,
    workspace_id: UUID,
    settings: AutoDeliverySettings,
    *,
    state_root: Path | None = None,
    runner_factory: Callable[[AgentConfig], AgentRunner] | None = None,
    resume_run: DeliveryRun | None = None,
) -> AgentResult:
    """Execute one poll while holding the Workspace delivery lock."""

    state_layout = UserStateLayout.from_root(state_root)
    service = DeliveryService(settings_store=WorkspaceSettingsStore(state_layout.root))
    with delivery_receipt_lock(state_layout.root, workspace_id, wait=True):
        service.recover_interrupted_polls(workspace, workspace_id)
    poll = DeliveryPoll(uuid4().hex, workspace_id, DeliveryPollState.RUNNING, datetime.now(UTC))
    service.run_store.save_poll(workspace, poll)
    try:
        with delivery_receipt_lock(state_layout.root, workspace_id, wait=True):
            if resume_run is not None:
                resume_run = prepare_resume(
                    service.run_store,
                    workspace,
                    workspace_id,
                    resume_run.run_id,
                    attempt=resume_run.attempt,
                    poll=poll,
                )
            service.run_store.set_control(workspace, poll.run_id, stopping=False)
        result = await _interruptible_poll(
            workspace,
            workspace_id,
            settings,
            poll,
            service,
            state_root=state_layout.root,
            runner_factory=runner_factory,
            resume_run=resume_run,
        )
        claimed = service.run_store.for_poll(workspace, poll.run_id)
        if any(run.state == DeliveryState.RUNNING for run in claimed):
            raise AgentRuntimeError(
                "Agent finished without recording the Story's terminal outcome."
            )
        unsuccessful = next((run for run in claimed if run.state != DeliveryState.COMPLETED), None)
        if unsuccessful is not None:
            raise AgentRuntimeError(
                f"Story {unsuccessful.story_key} {unsuccessful.state}: "
                f"{unsuccessful.detail or unsuccessful.reason or 'Delivery did not complete.'}"
            )
        idle = (result.final_text or "").strip() == "AUTO_DELIVERY_IDLE" and not claimed
        if not idle and not claimed:
            summary = redact_text(result.final_text or "")[:300]
            raise AgentRuntimeError(
                "Agent finished without an idle result or a claimed Story receipt. " + summary
            )
        current_poll = service.run_store.load_poll(workspace, poll.run_id)
        summary = redact_text(result.final_text or "")[:500]
        if idle:
            summary = (
                current_poll.detail if current_poll.phase == "paging" else "No new eligible Story."
            )
        service.run_store.save_poll(
            workspace,
            replace(
                current_poll,
                state=DeliveryPollState.IDLE if idle else DeliveryPollState.COMPLETED,
                finished_at=datetime.now(UTC),
                detail=summary,
            ),
        )
        if idle:
            _trim_idle(service.run_store, workspace, workspace_id)
        return result
    except (KeyboardInterrupt, asyncio.CancelledError):
        with delivery_receipt_lock(state_layout.root, workspace_id, wait=True):
            acknowledge_stop(service.run_store, workspace, poll, datetime.now(UTC))
        raise
    except Exception as exc:
        detail = redact_text(str(exc))[:500] or "Unexpected Auto Delivery failure."
        with delivery_receipt_lock(state_layout.root, workspace_id, wait=True):
            _fail_poll(workspace, poll, service, detail)
        if isinstance(exc, LumonError):
            raise
        raise AgentRuntimeError(detail) from exc
    finally:
        with delivery_receipt_lock(state_layout.root, workspace_id, wait=True):
            for run in service.run_store.for_poll(workspace, poll.run_id):
                try:
                    save_checkpoint(service.run_store, workspace, run.run_id)
                except PreflightError:
                    service.run_store.save(
                        workspace,
                        replace(run, worktree_snapshot=None, verification_summary=None),
                    )
                    service.run_store.record_activity(
                        workspace,
                        run.run_id,
                        DeliveryActivity(
                            datetime.now(UTC),
                            run.phase,
                            "Worktree fingerprint unavailable; continuation must revalidate "
                            "source and evidence.",
                        ),
                    )


def _trim_idle(store: DeliveryRunStore, workspace: Path, workspace_id: UUID) -> None:
    def discard(run_id: str) -> None:
        store.discard_idle(workspace, workspace_id, run_id, apply=True)

    try:
        with delivery_receipt_lock(store.state_root, workspace_id, wait=True):
            store.index(workspace).expire_idle(workspace_id, discard)
    except (OSError, PreflightError):
        logging.getLogger(__name__).warning("Could not trim old Auto Delivery polls.")


async def resume_delivery(
    workspace: Path,
    workspace_id: UUID,
    run_id: str,
    *,
    attempt: int,
    lock_fd: int | None = None,
    state_root: Path | None = None,
    runner_factory: Callable[[AgentConfig], AgentRunner] | None = None,
) -> AgentResult:
    root = UserStateLayout.from_root(state_root).root
    async with delivery_lock(root, workspace_id, inherited=lock_fd):
        settings, run = _resume_inputs(workspace, workspace_id, run_id, attempt, root)
        return await run_poll(
            workspace,
            workspace_id,
            settings,
            state_root=root,
            runner_factory=runner_factory,
            resume_run=run,
        )


async def _interruptible_poll(
    workspace: Path,
    workspace_id: UUID,
    settings: AutoDeliverySettings,
    poll: DeliveryPoll,
    service: DeliveryService,
    *,
    state_root: Path,
    runner_factory: Callable[[AgentConfig], AgentRunner] | None,
    resume_run: DeliveryRun | None,
) -> AgentResult:
    task = asyncio.create_task(
        _execute_poll(
            workspace,
            workspace_id,
            settings,
            poll,
            service,
            state_root=state_root,
            runner_factory=runner_factory,
            resume_run=resume_run,
        )
    )
    interrupted = False
    try:
        while not task.done():
            await asyncio.wait({task}, timeout=0.2)
            if service.run_store.stop_requested(workspace, poll.run_id):
                # A terminal receipt wins a stop/completion race; never overwrite it.
                claimed = service.run_store.for_poll(workspace, poll.run_id)
                if any(run.state == DeliveryState.COMPLETED for run in claimed):
                    continue
                raise asyncio.CancelledError("Delivery stopped by user.")
        return await task
    except asyncio.CancelledError:
        interrupted = True
        raise
    finally:
        if not task.done():
            task.cancel()
        outcome = (await asyncio.gather(task, return_exceptions=True))[0]
        if interrupted and isinstance(outcome, Exception):
            raise AgentRuntimeError(
                "Agent execution or cleanup failed; inspect the preserved checkpoint."
            ) from outcome


def _fail_poll(workspace: Path, poll: DeliveryPoll, service: DeliveryService, detail: str) -> None:
    # Keep the poll recoverable if a Story write or notification is interrupted.
    for run in service.run_store.for_poll(workspace, poll.run_id):
        if run.workspace_id == poll.workspace_id and run.state == DeliveryState.RUNNING:
            service.fail(workspace, poll.workspace_id, run, detail, phase=run.phase)
    service.run_store.save_poll(
        workspace,
        replace(
            service.run_store.load_poll(workspace, poll.run_id),
            state=DeliveryPollState.FAILED,
            finished_at=datetime.now(UTC),
            detail=detail,
        ),
    )


async def _execute_poll(
    workspace: Path,
    workspace_id: UUID,
    settings: AutoDeliverySettings,
    poll: DeliveryPoll,
    service: DeliveryService,
    *,
    state_root: Path,
    runner_factory: Callable[[AgentConfig], AgentRunner] | None,
    resume_run: DeliveryRun | None = None,
) -> AgentResult:
    try:
        async with asyncio.timeout(_DETECTION_TIMEOUT_SECONDS):
            candidate, resume_run, more = await _select_delivery(
                workspace, workspace_id, settings, poll, service, resume_run
            )
    except TimeoutError as exc:
        raise PreflightError(
            "Jira detection exceeded its time budget; Codex was not started."
        ) from exc
    detection_detail = (
        f"Jira matched {candidate.key}; starting Agent for this Story only."
        if candidate
        else "No new eligible Story; Codex was not started."
    )
    if more and candidate is None:
        detection_detail = "No match in this batch. Jira checks will continue on the next poll."
        service.run_store.save_poll(
            workspace, replace(poll, phase="paging", detail=detection_detail)
        )
    service.run_store.record_activity(
        workspace, poll.run_id, DeliveryActivity(datetime.now(UTC), "discover", detection_detail)
    )
    if candidate is None:
        return AgentResult(status="succeeded", final_text="AUTO_DELIVERY_IDLE")
    if resume_run is not None:
        service.notify(workspace, workspace_id, resume_run, DeliveryEvent.STARTED)

    state_layout = UserStateLayout.from_root(state_root)
    config_store = AgentConfigStore(state_layout.root)
    config = config_store.load().for_scenario("auto-delivery")
    if not config.enabled:
        raise PreflightError("The Lumon Agent is disabled.")
    registry = WorkspaceRegistry(state_layout.root)
    if registry.find(workspace_id) is None:
        raise PreflightError(f"Workspace is not registered: {workspace_id}")
    context_builder = WorkspaceContextBuilder(
        replace(config, default_workspace_id=workspace_id),
        registry,
    )
    context = context_builder.resolve_workspace(automation="delivery")
    if (
        not context.repositories
        and load_workspace_config(context.workspace_config_path).repositories
    ):
        raise PreflightError("No Repositories are enabled for Auto Delivery.")
    targets = delivery_platforms(service.settings_store, workspace_id)
    clean = TestRedactor.from_settings(targets, os.environ)
    platforms = platform_context(workspace_id, targets, clean)
    prompt = context_builder.build_prompt(
        context,
        (),
        _scheduled_poll_prompt(settings, poll.run_id, candidate, platforms)
        + _resume_prompt(resume_run, candidate.blocker_reply_ids),
    )
    secrets = (
        config.feishu_app_secret,
        config.observability.secret_key,
        config.observability.public_key,
    )

    def safe_detail(text: str) -> str:
        return clean(redact_text(text, secrets))

    async def observe_progress(progress: AgentProgress) -> None:
        # Story stages come from explicit receipts, not generic Agent tool execution.
        phase = "discover"
        detail = safe_detail(progress.message)[:500]
        service.run_store.save_poll(workspace, replace(poll, phase=phase, detail=detail))
        service.run_store.record_activity(
            workspace, poll.run_id, DeliveryActivity(datetime.now(UTC), phase, detail)
        )

    async def observe_event(event: AgentEvent) -> None:
        if event.kind == "session":
            if event.agent_session_id:
                _merge_session(service.run_store, workspace, poll, event.agent_session_id)
            return
        if event.kind == "progress":
            return  # Only the validated, bounded progress callback records Agent text.
        detail = f"{event.kind.replace('_', ' ')}: {event.lifecycle}"
        if event.exit_code is not None:
            detail += f" (exit {event.exit_code})"
        current = service.run_store.load_poll(workspace, poll.run_id)
        service.run_store.record_activity(
            workspace,
            poll.run_id,
            DeliveryActivity(
                datetime.now(UTC),
                current.phase,
                detail,
                command=safe_detail(event.command) if event.command else None,
                operation_id=safe_detail(event.operation_id) if event.operation_id else None,
                exit_code=event.exit_code,
            ),
        )

    runner = (
        runner_factory(config)
        if runner_factory
        else create_agent_runner(config, codex_home=config_store.codex_home)
    )
    with record_usage(
        state_layout.root,
        workspace_id,
        "auto-delivery",
        run_id=poll.run_id,
        issue_key=candidate.key,
        model=config.agent_model,
        effort=config.agent_reasoning_effort,
    ) as usage:
        if resume_run is not None and resume_run.agent_session_id:
            result = await runner.run(
                workspace,
                prompt,
                agent_session_id=resume_run.agent_session_id,
                on_progress=observe_progress,
                on_event=observe_event,
            )
            if result.error_code == AgentErrorCode.SESSION_UNAVAILABLE:
                with delivery_receipt_lock(state_root, workspace_id, wait=True):
                    current = service.run_store.load(workspace, resume_run.run_id)
                    service.run_store.save(workspace, replace(current, agent_session_id=None))
                    service.run_store.record_activity(
                        workspace,
                        current.run_id,
                        DeliveryActivity(
                            datetime.now(UTC),
                            current.phase,
                            "Saved Agent session unavailable; continuing in a new session "
                            "from the checkpoint.",
                        ),
                    )
                result = await runner.run(
                    workspace, prompt, on_progress=observe_progress, on_event=observe_event
                )
        else:
            result = await runner.run(
                workspace, prompt, on_progress=observe_progress, on_event=observe_event
            )
        usage.status = result.status
    if result.agent_session_id:
        _merge_session(service.run_store, workspace, poll, result.agent_session_id)
    if result.status != "succeeded":
        diagnostic = safe_detail(result.failure_diagnostic or "Agent poll did not complete.")
        raise AgentRuntimeError(diagnostic)
    if any(
        run.story_key != candidate.key for run in service.run_store.for_poll(workspace, poll.run_id)
    ):
        raise AgentRuntimeError("Agent claimed a Story other than the selected Jira candidate.")
    return replace(result, final_text=safe_detail(result.final_text or ""))


async def _select_delivery(
    workspace: Path,
    workspace_id: UUID,
    settings: AutoDeliverySettings,
    poll: DeliveryPoll,
    service: DeliveryService,
    resume_run: DeliveryRun | None,
) -> tuple[JiraDeliveryCandidate | None, DeliveryRun | None, bool]:
    if resume_run:
        if not matches_jira_scope(resume_run, settings):
            raise PreflightError("This Delivery belongs to a different Jira site or project.")
        candidate = JiraDeliveryCandidate(
            resume_run.story_key, resume_run.story_title, resume_run.jira_url or ""
        )
        more = False
    else:
        selection = await Discovery(
            service.run_store,
            workspace,
            workspace_id,
            settings,
            JiraDeliveryTrigger(),
            poll.started_at,
        ).select()
        candidate = selection.candidate
        more = selection.more
        previous = selection.previous
        if previous and candidate:
            current = service.settings_store.load(workspace_id).auto_delivery
            if not settings.same_execution_policy(current):
                raise PreflightError("Auto Delivery settings changed; no resume was started.")
            with delivery_receipt_lock(service.run_store.state_root, workspace_id, wait=True):
                resume_run = prepare_resume(
                    service.run_store,
                    workspace,
                    workspace_id,
                    previous.run_id,
                    attempt=previous.attempt,
                    poll=poll,
                    reentry_id=candidate.reentry_id,
                )
    if candidate is not None:
        if settings.jira_project and not candidate.key.startswith(settings.jira_project + "-"):
            raise PreflightError(
                "Jira returned a Delivery candidate outside the configured project."
            )
        current = service.settings_store.load(workspace_id).auto_delivery
        if not settings.same_execution_policy(current):
            raise PreflightError(
                "Auto Delivery settings changed during detection; Codex was not started."
            )
    return candidate, resume_run, more


def _resume_prompt(run: DeliveryRun | None, blocker_reply_ids: tuple[str, ...]) -> str:
    if run is None:
        return ""
    return "\n\n" + render_automation_prompt(
        "auto_delivery_resume.md",
        checkpoint=json.dumps(
            {
                "run_id": run.run_id,
                "attempt": run.attempt,
                "poll_id": run.poll_id,
                "phase": run.phase,
                "checkpoint": run.checkpoint,
                "current_worktrees": run.worktree_snapshot,
                "result_comment_id": run.result_comment_id,
                "blocker_comment_id": run.blocker_comment_id,
                "jira_blocker_reply_ids": blocker_reply_ids,
                "previous_attempt_receipt": (
                    f"lumon/runs/{run.run_id}/attempt-{run.attempt - 1}.json"
                ),
            }
        ),
    )


def start_resume(
    workspace: Path, workspace_id: UUID, run_id: str, *, attempt: int, state_root: Path
) -> None:
    with execution_lock(state_root, workspace_id) as fd:
        assert fd is not None
        _resume_inputs(workspace, workspace_id, run_id, attempt, state_root)
        start_worker(
            "delivery",
            workspace=workspace,
            workspace_id=workspace_id,
            run_id=run_id,
            state_root=state_root,
            lock_fd=fd,
            options=("--attempt", str(attempt)),
        )


def _resume_inputs(
    workspace: Path, workspace_id: UUID, run_id: str, attempt: int, root: Path
) -> tuple[AutoDeliverySettings, DeliveryRun]:
    settings = WorkspaceSettingsStore(root).load(workspace_id).auto_delivery
    if not settings.enabled:
        raise PreflightError("Enable Auto Delivery before resuming a Delivery.")
    run = DeliveryRunStore(root).load(workspace, run_id)
    require_owned(run, workspace_id, attempt)
    if run.state not in {DeliveryState.FAILED, DeliveryState.BLOCKED, DeliveryState.STOPPED}:
        raise PreflightError("Only a failed, blocked or stopped Delivery can be resumed.")
    return settings, run


def _merge_session(
    store: DeliveryRunStore, workspace: Path, poll: DeliveryPoll, session_id: str
) -> None:
    with delivery_receipt_lock(store.state_root, poll.workspace_id, wait=True):
        store.save_session(workspace, poll.run_id, session_id)
        for receipt in store.for_poll(workspace, poll.run_id):
            current = store.load(workspace, receipt.run_id)
            if current.poll_id == poll.run_id and current.agent_session_id != session_id:
                store.save(workspace, replace(current, agent_session_id=session_id))


def _scheduled_poll_prompt(
    settings: AutoDeliverySettings, poll_id: str, candidate: JiraDeliveryCandidate, platforms: str
) -> str:
    return render_automation_prompt(
        "auto_delivery.md",
        statuses=settings.statuses.model_dump_json() if settings.statuses else "null",
        platforms=platforms,
        poll_id=poll_id,
        candidate=json.dumps(
            {"key": candidate.key, "title": candidate.title, "url": candidate.url}
        ),
        jira_site=settings.jira_site,
        trigger_jql=json.dumps(scope_delivery_query(settings.trigger_jql, settings.jira_project)),
        publish_mode=settings.publish_mode,
        target_branch=json.dumps(settings.target_branch)
        if settings.target_branch
        else "each Repository's registered branch",
    )
