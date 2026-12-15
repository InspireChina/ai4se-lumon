"""Workspace maintenance. Never infer safe cleanup from directory age alone."""

from __future__ import annotations

import re
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID

from lumon.auto_test.model import ISSUE_PATTERN, TestRun
from lumon.auto_test.store import test_worker_lock
from lumon.delivery.index import IDLE_LIMIT
from lumon.delivery.model import DeliveryPollState, DeliveryState
from lumon.delivery.scheduler import delivery_receipt_lock, execution_lock
from lumon.delivery.store import DeliveryRunStore
from lumon.errors import PreflightError
from lumon.flows.catalog import FlowValidationError
from lumon.flows.scheduler import flow_lock
from lumon.flows.store import FlowRunStore
from lumon.maintenance.home import children, regular
from lumon.scan.model import ScanState
from lumon.scan.service import scan_lock
from lumon.scan.store import ScanRunStore
from lumon.tools.storage import atomic_write
from lumon.workspace.manifest import load_manifest
from lumon.workspace.registry import WorkspaceRegistry


def _old(finished: datetime | None, before: datetime) -> bool:
    return finished is not None and finished.utcoffset() is not None and finished < before


def _expire(directory: Path, marker: str, files: tuple[Path, ...], *, apply: bool) -> int:
    # Publish the tombstone before unlinking. A retry finishes any partial cleanup.
    if not files or any(not regular(path) for path in files):
        return 0
    if apply:
        flag = directory / marker
        if flag.is_symlink() or (flag.exists() and flag.read_bytes() != b"expired\n"):
            raise PreflightError("Invalid evidence expiry marker.")
        atomic_write(flag, b"expired\n")
        for path in files:
            path.unlink()
    return len(files)


@dataclass(frozen=True, slots=True)
class _Retention:
    workspace: Path
    owner: UUID
    root: Path
    before: datetime
    apply: bool

    @property
    def runs(self) -> Path:
        return self.workspace / "lumon" / "runs"

    def delivery(self) -> tuple[int, int]:
        store = DeliveryRunStore(self.root)
        stories, polls = store.history(self.workspace)
        linked = {run.poll_id for run in stories}
        idle = [
            poll
            for poll in polls
            if poll.workspace_id == self.owner and poll.state == DeliveryPollState.IDLE
        ]
        trimmed = sum(
            store.discard_idle(self.workspace, self.owner, poll.run_id, apply=self.apply)
            for poll in idle[IDLE_LIMIT:]
            if poll.run_id not in linked
        )
        logs = 0
        for run in stories:
            if (
                run.workspace_id != self.owner
                or run.state != DeliveryState.COMPLETED
                or not _old(run.finished_at, self.before)
            ):
                continue
            for key in (run.run_id, run.poll_id):
                if not key:
                    continue
                path = store.path_for(self.workspace, key) / "activity.json"
                if key != run.run_id:
                    if not regular(path.parent / "poll.json"):
                        continue
                    poll = store.load_poll(self.workspace, key)
                    if poll.workspace_id != self.owner or poll.state != DeliveryPollState.COMPLETED:
                        continue
                if regular(path) and path.stat().st_mtime < self.before.timestamp():
                    if self.apply:
                        path.unlink()
                    logs += 1
        return trimmed, logs

    def scans(self) -> int:
        store = ScanRunStore()
        count = 0
        for directory in children(self.runs / "scans"):
            if not regular(directory / "run.json"):
                continue
            try:
                run = store.load(self.workspace, directory.name)
            except PreflightError:
                continue
            if (
                run.run_id != directory.name
                or not _old(run.finished_at, self.before)
                or run.state not in {ScanState.COMPLETED, ScanState.COMPLETED_WITH_FINDINGS}
            ):
                continue
            known = (run.html_path, run.pdf_path)
            if regular(directory / "reports.expired"):
                known = ("report.html", "report.pdf")
            files = tuple(
                directory / name
                for name in ("report.html", "report.pdf")
                if name in known and (directory / name).exists()
            )
            count += _expire(directory, "reports.expired", files, apply=self.apply)
        return count

    def tests(self) -> int:
        count = self._test_directory(self.runs / "tests")
        for issue in children(self.runs / "test-archive"):
            if not re.fullmatch(ISSUE_PATTERN, issue.name):
                continue
            for archive in children(issue):
                if re.fullmatch(r"[0-9]{8}-[0-9]{6}-[a-z0-9_]{8}", archive.name):
                    count += self._test_directory(archive, issue.name)
        return count

    def _test_directory(self, root: Path, issue_key: str | None = None) -> int:
        count = 0
        for directory in children(root):
            path = directory / "run.json"
            if not regular(path):
                continue
            try:
                run = TestRun.model_validate_json(path.read_bytes())
            except ValueError:
                continue
            if str(run.run_id) != directory.name or (issue_key and run.issue_key != issue_key):
                continue
            count += self._test_files(directory, run)
        return count

    def _test_files(self, directory: Path, run: TestRun) -> int:
        if (
            run.workspace_id != self.owner
            or run.status != "completed"
            or run.has_blockers
            or run.awaiting_legacy_clarification
            or run.jira.status != "published"
            or not run.jira.done_confirmed
            or run.jira.uncertain_writes
            or not _old(run.finished_at, self.before)
        ):
            return 0
        evidence = directory / "evidence"
        if evidence.resolve() != evidence:
            return 0
        files: set[Path] = set()
        for artifact in run.artifacts:
            path = evidence / artifact.filename
            if path.exists():
                if not regular(path) or path.stat().st_size != artifact.size:
                    return 0
                files.add(path)
        log = directory / "run.log"
        if log.exists():
            files.add(log)
        return _expire(directory, "evidence.expired", tuple(files), apply=self.apply)

    def flows(self) -> int:
        count = 0
        for directory in children(self.runs / "flows"):
            if not directory.is_dir() or directory.is_symlink():
                continue
            try:
                store = FlowRunStore(self.workspace, directory.name)
            except FlowValidationError:
                continue
            with flow_lock(self.root, self.owner, directory.name) if self.apply else nullcontext():
                count += store.prune(self.before, apply=self.apply)
        return count

    def errors(self) -> int:
        count = 0
        for path in children(self.workspace / "lumon" / "logs" / "agent-errors"):
            if not regular(path) or not re.fullmatch(
                r"(?:[0-9a-f-]{36}\.log|\.[0-9a-f-]{36}\.[a-z0-9_]{8})", path.name
            ):
                continue
            if path.stat().st_mtime < self.before.timestamp():
                if self.apply:
                    path.unlink()
                count += 1
        return count


def clean_workspace(
    registry: WorkspaceRegistry, owner: UUID, now: datetime, *, apply: bool
) -> dict[str, int]:
    root = registry.layout.root
    if (root / "locks").resolve() != root / "locks" or not regular(registry.layout.registry):
        raise PreflightError("Missing or unsafe Workspace registry or locks.")
    with ExitStack() as locks:
        if apply:
            locks.enter_context(registry.locked())
        registration = registry.find(owner)
        if registration is None:
            raise PreflightError("Workspace is not registered.")
        workspace = registration.path
        manifest = workspace / "lumon" / "manifest.json"
        if not regular(manifest) or load_manifest(manifest).workspace_id != owner:
            raise PreflightError("Workspace identity mismatch.")
        policy = _Retention(workspace, owner, root, now - timedelta(days=90), apply)
        if policy.runs.resolve() != policy.runs:
            raise PreflightError("Unsafe Workspace run directory.")
        if apply:
            locks.enter_context(execution_lock(root, owner))
            locks.enter_context(delivery_receipt_lock(root, owner))
            locks.enter_context(scan_lock(root, owner))
            if not locks.enter_context(test_worker_lock(root, owner)):
                raise PreflightError("Auto Test is running.")
        flows = policy.flows()
        idle, activity = policy.delivery()
        return {
            "idle_polls": idle,
            "delivery_logs": activity,
            "scan_reports": policy.scans(),
            "test_files": policy.tests(),
            "flow_receipts": flows,
            "agent_logs": policy.errors(),
        }
