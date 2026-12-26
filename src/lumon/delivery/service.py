"""Delivery lifecycle orchestration and Webhook notification handling."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from lumon.delivery.model import (
    DeliveryActivity,
    DeliveryEvent,
    DeliveryPoll,
    DeliveryPollState,
    DeliveryResult,
    DeliveryRun,
    DeliveryStageTiming,
    DeliveryState,
)
from lumon.delivery.notifications import build_delivery_card
from lumon.delivery.store import DeliveryRunStore
from lumon.errors import LumonError, PreflightError
from lumon.tools.feishu_webhook import FeishuWebhookError, FeishuWebhookSender
from lumon.workspace.config import load_workspace_config
from lumon.workspace.layout import WorkspaceLayout
from lumon.workspace.settings import (
    AutoDeliverySettings,
    DeliveryPublishMode,
    WorkspaceSettingsStore,
)


@dataclass(frozen=True, slots=True)
class DeliveryNotification:
    """Safe result of one notification attempt."""

    event: DeliveryEvent
    sent: bool
    skipped: bool
    detail: str


class DeliveryService:
    """Persist lifecycle state and send at-most-once successful notifications."""

    def __init__(
        self,
        settings_store: WorkspaceSettingsStore | None = None,
        webhook_sender: FeishuWebhookSender | None = None,
        run_store: DeliveryRunStore | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.settings_store = settings_store or WorkspaceSettingsStore()
        self.webhook_sender = webhook_sender or FeishuWebhookSender()
        self.run_store = run_store or DeliveryRunStore(self.settings_store.layout.root)
        self.now = now or (lambda: datetime.now(UTC))

    def start(self, workspace: Path, workspace_id: UUID, run: DeliveryRun) -> DeliveryNotification:
        """Persist a claimed run and emit ``delivery.started``."""

        settings = self.settings_store.load(workspace_id)
        if not settings.auto_delivery.enabled:
            raise PreflightError("Auto Delivery is disabled for this Workspace.")
        directory = self.run_store.path_for(workspace, run.run_id)
        if (directory / "run.json").exists() or (directory / "poll.json").exists():
            raise PreflightError(
                "Delivery run already exists; inspect it instead of overwriting it."
            )
        if run.poll_id is not None:
            poll = self.run_store.load_poll(workspace, run.poll_id)
            if poll.workspace_id != workspace_id or poll.state != DeliveryPollState.RUNNING:
                raise PreflightError("Delivery poll is not active for this Workspace.")
            claims = self.run_store.index(workspace).lookup(
                workspace_id, settings.auto_delivery, [run.story_key.upper()]
            )
            if claims:
                raise PreflightError("This Story already has a Delivery receipt.")
            run = replace(run, agent_session_id=self.run_store.load_session(workspace, run.poll_id))
            if poll.started_at < run.started_at:
                discovery = DeliveryStageTiming(
                    stage="discover", started_at=poll.started_at, finished_at=run.started_at
                )
                run = replace(
                    run,
                    attempt_started_at=poll.started_at,
                    stage_timings=(discovery, *run.stage_timings),
                )
        self.run_store.save(workspace, run)
        self.run_store.record_activity(
            workspace, run.run_id, DeliveryActivity(self.now(), "claim", "Story claimed.")
        )
        return self.notify(workspace, workspace_id, run, DeliveryEvent.STARTED)

    def progress(
        self, workspace: Path, run: DeliveryRun, *, phase: str, detail: str
    ) -> DeliveryRun:
        """Record an explicit development phase without sending extra notifications."""

        run = self._active_receipt(workspace, run)
        self._require_not_stopping(workspace, run)
        if phase not in {"claim", "implementation", "verification", "handoff", "publish"}:
            raise PreflightError("Unknown Delivery progress phase.")
        at = self.now()
        updated = run.with_progress(phase, detail, at)
        self.run_store.save(workspace, updated)
        self.run_store.record_activity(workspace, run.run_id, DeliveryActivity(at, phase, detail))
        return updated

    def recover_interrupted_polls(self, workspace: Path, workspace_id: UUID) -> None:
        """Reconcile local receipts while the caller holds both Workspace locks."""

        for poll_id in self.run_store.index(workspace).recovery_candidates(workspace_id):
            try:
                poll = self.run_store.load_poll(workspace, poll_id)
                if poll.workspace_id != workspace_id:
                    continue
                outcome = self._recovery_outcome(workspace, poll)
                if outcome is None:
                    continue
                claims = self.run_store.for_poll(workspace, poll_id)
            except PreflightError:
                # An unreadable parent cannot establish ownership. Leave it for inspection.
                continue
            for run in claims:
                if run.state == DeliveryState.RUNNING and run.workspace_id == workspace_id:
                    self._recover_story(workspace, run, outcome)
            if poll.state == DeliveryPollState.RUNNING:
                self.run_store.save_poll(workspace, outcome)

    def _recovery_outcome(self, workspace: Path, poll: DeliveryPoll) -> DeliveryPoll | None:
        if poll.state in {DeliveryPollState.STOPPED, DeliveryPollState.FAILED}:
            return poll
        if poll.state != DeliveryPollState.RUNNING:
            return None
        if self.run_store.stop_requested(workspace, poll.run_id):
            return replace(poll, state=DeliveryPollState.STOPPED, detail="Stopped by user.")
        return replace(
            poll,
            state=DeliveryPollState.FAILED,
            detail="Auto Delivery was interrupted; no active poll holds the Workspace lock.",
        )

    def _recover_story(self, workspace: Path, run: DeliveryRun, outcome: DeliveryPoll) -> None:
        stopped = outcome.state == DeliveryPollState.STOPPED
        finished = outcome.finished_at
        # A restart time says nothing about when the worker went away.
        if finished:
            if finished < (run.attempt_started_at or run.started_at):
                return
            if run.stage_timings and finished < run.stage_timings[-1].started_at:
                return
        recovered = replace(
            run,
            state=DeliveryState.STOPPED if stopped else DeliveryState.FAILED,
            recovery=None if stopped else "interrupted",
            reason=None if stopped else "Auto Delivery was interrupted. Use Continue to resume.",
            finished_at=finished,
            stage_timings=run.closed_timings(finished) if finished else run.stage_timings,
        )
        self.run_store.save(workspace, recovered)

    def complete(
        self,
        workspace: Path,
        workspace_id: UUID,
        run: DeliveryRun,
        detail: str,
        *,
        phase: str = "publish",
        repository: str | None = None,
        branch: str | None = None,
        pull_request_url: str | None = None,
        verification_summary: str | None = None,
    ) -> tuple[DeliveryRun, DeliveryNotification]:
        """Persist a successful development result and emit ``delivery.dev_done``."""

        run = self._active_receipt(workspace, run)
        self._require_not_stopping(workspace, run)
        if phase == "publish":
            _require_direct_publish_branch(
                workspace,
                self.settings_store.load(workspace_id).auto_delivery,
                repository=repository or run.repository,
                branch=branch if branch is not None else run.branch,
            )
        updated = run.with_result(
            DeliveryResult(
                DeliveryState.COMPLETED,
                phase,
                detail,
                published_url=pull_request_url,
                verification_summary=verification_summary,
            ),
            now=self.now(),
            repository=repository,
            branch=branch,
            pull_request_url=pull_request_url,
        )
        self.run_store.save(workspace, updated)
        self.run_store.record_activity(
            workspace, run.run_id, DeliveryActivity(self.now(), phase, detail)
        )
        return updated, self.notify(workspace, workspace_id, updated, DeliveryEvent.DEV_DONE)

    def _require_not_stopping(self, workspace: Path, run: DeliveryRun) -> None:
        if run.poll_id and self.run_store.stop_requested(workspace, run.poll_id):
            raise PreflightError(
                "Delivery stop was requested; no further progress/completion is allowed."
            )

    def _active_receipt(self, workspace: Path, run: DeliveryRun) -> DeliveryRun:
        receipt = self.run_store.path_for(workspace, run.run_id) / "run.json"
        # Standalone service clients historically finish an unpersisted, non-poll run.
        current = (
            run
            if run.poll_id is None and not receipt.exists()
            else self.run_store.load(workspace, run.run_id)
        )
        if current.attempt != run.attempt or current.poll_id != run.poll_id:
            raise PreflightError("Delivery attempt changed; reload the current receipt.")
        _require_running(current)
        return current

    def fail(
        self,
        workspace: Path,
        workspace_id: UUID,
        run: DeliveryRun,
        reason: str,
        *,
        phase: str,
    ) -> tuple[DeliveryRun, DeliveryNotification]:
        """Persist an unexpected failure and emit ``delivery.failed``."""

        run = self._active_receipt(workspace, run)
        updated = run.with_result(
            DeliveryResult(
                DeliveryState.FAILED, phase, reason, verification_summary=run.verification_summary
            ),
            now=self.now(),
        )
        self.run_store.save(workspace, updated)
        self.run_store.record_activity(
            workspace, run.run_id, DeliveryActivity(self.now(), phase, reason)
        )
        return updated, self.notify(workspace, workspace_id, updated, DeliveryEvent.FAILED)

    def block(
        self,
        workspace: Path,
        workspace_id: UUID,
        run: DeliveryRun,
        reason: str,
        *,
        phase: str,
    ) -> tuple[DeliveryRun, DeliveryNotification]:
        """Persist a known prerequisite/verification block and notify the user."""

        run = self._active_receipt(workspace, run)
        updated = run.with_result(
            DeliveryResult(DeliveryState.BLOCKED, phase, reason),
            now=self.now(),
        )
        self.run_store.save(workspace, updated)
        self.run_store.record_activity(
            workspace, run.run_id, DeliveryActivity(self.now(), phase, reason)
        )
        return updated, self.notify(workspace, workspace_id, updated, DeliveryEvent.BLOCKED)

    def notify(
        self,
        workspace: Path,
        workspace_id: UUID,
        run: DeliveryRun,
        event: DeliveryEvent | str,
    ) -> DeliveryNotification:
        """Send one event without allowing notification failure to alter run state."""

        event = DeliveryEvent(event)
        if self.run_store.notification_sent(workspace, run.run_id, event, attempt=run.attempt):
            return DeliveryNotification(event, sent=False, skipped=True, detail="Already sent.")
        settings = self.settings_store.load(workspace_id)
        if not settings.auto_delivery.feishu_notifications:
            return DeliveryNotification(
                event, sent=False, skipped=True, detail="Auto Delivery notifications disabled."
            )
        webhook = settings.feishu_webhook
        if not webhook.enabled:
            return DeliveryNotification(event, sent=False, skipped=True, detail="Webhook disabled.")
        if not webhook.url:
            return DeliveryNotification(
                event,
                sent=False,
                skipped=True,
                detail="Webhook URL is not configured.",
            )
        card = build_delivery_card(event, run)
        try:
            result = self.webhook_sender.send_card(webhook.url, card)
        except (FeishuWebhookError, LumonError) as exc:
            return DeliveryNotification(event, sent=False, skipped=False, detail=str(exc))
        self.run_store.record_notification(
            workspace, run.run_id, event, result.detail, self.now(), attempt=run.attempt
        )
        return DeliveryNotification(event, sent=True, skipped=False, detail=result.detail)


def _require_running(run: DeliveryRun) -> None:
    if run.state != DeliveryState.RUNNING:
        raise PreflightError("A finished Delivery run cannot be completed again.")


def _require_direct_publish_branch(
    workspace: Path,
    settings: AutoDeliverySettings,
    *,
    repository: str | None,
    branch: str | None,
) -> None:
    if settings.publish_mode != DeliveryPublishMode.DIRECT:
        return
    config = load_workspace_config(WorkspaceLayout.from_root(workspace).workspace_config)
    registered = next((item for item in config.repositories if item.name == repository), None)
    if registered is None:
        raise PreflightError("Specify a registered Repository for direct publication.")
    if not registered.auto_delivery:
        raise PreflightError("Repository is outside the Auto Delivery scope.")
    target_branch = settings.target_branch
    if not target_branch:
        target_branch = registered.branch
    if branch != target_branch:
        raise PreflightError(
            f"Direct publication must record the verified target branch '{target_branch}' "
            "in --branch, not the isolated worktree branch."
        )
