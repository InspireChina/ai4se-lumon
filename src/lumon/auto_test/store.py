"""Atomic run receipts and evidence paths shared by the CLI and Dashboard."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import tempfile
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel, ValidationError

from lumon.auto_test.diagnostics import Redact, RunLog, TestRedactor
from lumon.auto_test.model import Artifact, PollResult, TestRun
from lumon.errors import PreflightError
from lumon.tools.storage import atomic_write, file_lock

DEFAULT_EVIDENCE_RETENTION_DAYS = 14
DEFAULT_MIN_KEEP_RUNS = 10
_ARCHIVE_TIMESTAMP = re.compile(r"^([0-9]{8}-[0-9]{6})-")


class RunStore:
    def __init__(self, workspace: Path) -> None:
        self.root = workspace.resolve() / "lumon" / "runs" / "tests"

    def directory(self, run_id: UUID) -> Path:
        directory = self.root / str(run_id)
        if directory.resolve() != directory or directory.is_symlink():
            raise PreflightError("Auto Test run directory is unsafe.")
        return directory

    def save(self, run: TestRun) -> None:
        write_record(self.directory(run.run_id) / "run.json", run)

    def log(self, run_id: UUID, redact: Redact | None = None) -> RunLog:
        return RunLog(self.directory(run_id) / "run.log", redact or TestRedactor())

    def load(self, run_id: UUID) -> TestRun:
        path = self.directory(run_id) / "run.json"
        try:
            if path.is_symlink():
                raise ValueError("Unsafe Auto Test receipt.")
            run = TestRun.model_validate_json(path.read_bytes())
            if run.run_id != run_id:
                raise ValueError("Auto Test run ID mismatch.")
        except (OSError, ValueError, ValidationError) as exc:
            raise PreflightError("Unable to read the Auto Test run receipt.") from exc
        if (path.parent / "evidence.expired").is_file():
            return run.model_copy(update={"evidence_expired": True, "has_log": False})
        return run

    def list(self) -> tuple[TestRun, ...]:
        if not self.root.is_dir():
            return ()
        runs: list[TestRun] = []
        for path in self.root.iterdir():
            try:
                run_id = UUID(path.name)
            except ValueError:
                continue
            if path.name == str(run_id) and (path / "run.json").is_file():
                runs.append(self.load(run_id))
        return tuple(sorted(runs, key=lambda run: run.started_at, reverse=True))

    def is_latest(self, run: TestRun) -> bool:
        for attempt in self.list():
            if (
                attempt.workspace_id == run.workspace_id
                and attempt.jira_site.casefold() == run.jira_site.casefold()
                and attempt.issue_key == run.issue_key
            ):
                return attempt.run_id == run.run_id
        return False

    def artifact(self, run_id: UUID, filename: str) -> tuple[Artifact, Path]:
        run = self.load(run_id)
        if run.evidence_expired:
            raise PreflightError("Local Auto Test evidence has expired.")
        artifact = next((item for item in run.artifacts if item.filename == filename), None)
        if artifact is None:
            raise PreflightError("Auto Test evidence is unavailable.")
        return artifact, self._verified_path(run_id, artifact)

    def verify_evidence(self, run: TestRun) -> None:
        for item in run.artifacts:
            if item.sha256 and item not in run.pending_evidence:
                self._verified_path(run.run_id, item)

    def _verified_path(self, run_id: UUID, artifact: Artifact) -> Path:
        path = self.directory(run_id) / "evidence" / artifact.filename
        if path.resolve() != path or not path.is_file() or path.stat().st_nlink != 1:
            raise PreflightError("Auto Test evidence is unavailable.")
        if path.stat().st_size != artifact.size:
            raise PreflightError("Auto Test evidence size does not match its receipt.")
        if artifact.sha256:
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != artifact.sha256:
                    raise PreflightError("Auto Test evidence changed after attachment.")
        return path

    def save_poll(self, result: PollResult) -> PollResult:
        write_record(self.root / "poll.json", result)
        return result

    def latest_poll(self) -> PollResult | None:
        path = self.root / "poll.json"
        if not path.exists():
            return None
        try:
            if path.resolve() != path:
                raise ValueError("Unsafe Auto Test poll receipt.")
            return PollResult.model_validate_json(path.read_bytes())
        except (OSError, ValueError) as exc:
            raise PreflightError("Unable to read the Auto Test poll receipt.") from exc

    def delete_issue(self, selected: TestRun, attempt_ids: tuple[UUID, ...]) -> None:
        # Stage the entire confirmed group before unlinking any files. Prior resets stay intact.
        snapshot = self.archive_issue(selected, attempt_ids)
        try:
            shutil.rmtree(snapshot)
        except OSError as exc:
            raise PreflightError(
                "Runs removed from history, but some local files could not be deleted."
            ) from exc

    def archive_issue(self, selected: TestRun, attempt_ids: tuple[UUID, ...]) -> Path:
        """Archive the confirmed card snapshot while holding the Auto Test worker lock."""
        attempts = [
            run
            for run in self.list()
            if run.workspace_id == selected.workspace_id
            and run.jira_site.casefold() == selected.jira_site.casefold()
            and run.issue_key == selected.issue_key
        ]
        if any(run.status == "running" for run in attempts):
            raise PreflightError("Stop the running test before changing this card.")
        ids = {run.run_id for run in attempts}
        if selected.run_id not in ids or len(attempt_ids) != len(ids) or set(attempt_ids) != ids:
            raise PreflightError("The card's test history changed. Reload and try again.")

        paths = [self.directory(run.run_id) for run in attempts]
        poll = self.latest_poll()
        if poll and poll.run_id in ids:
            paths.append(self.root / "poll.json")
        parent = self.root.parent / "test-archive" / selected.issue_key
        if parent.resolve() != parent:
            raise PreflightError("The Auto Test archive path is unsafe.")
        try:
            parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            prefix = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-")
            archive = Path(tempfile.mkdtemp(prefix=prefix, dir=parent))
            with ExitStack() as rollback:
                rollback.callback(archive.rmdir)
                for source in paths:
                    destination = archive / source.name
                    source.rename(destination)
                    rollback.callback(destination.rename, source)
                rollback.pop_all()
        except OSError as exc:
            raise PreflightError("Could not archive the local Auto Test history.") from exc
        return archive

    def stop(self, run_id: UUID) -> None:
        if self.load(run_id).status != "running":
            raise PreflightError("This Auto Test run has already ended.")
        path = self.directory(run_id) / "stop"
        fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        os.close(fd)

    def stopping(self, run_id: UUID) -> bool:
        return (self.directory(run_id) / "stop").exists()

    def reconcile_interrupted(self) -> None:
        """Called only while holding the host worker lock."""
        for run in self.list():
            if run.status == "running":
                self.save(
                    run.model_copy(
                        update={
                            "status": "interrupted",
                            "finished_at": datetime.now(UTC),
                            "detail": "The Auto Test worker exited before completing the run.",
                            "current_case_id": None,
                            "current_step": None,
                            "total_steps": None,
                        }
                    )
                )

    def prune_expired_evidence(
        self,
        *,
        retention_days: int = DEFAULT_EVIDENCE_RETENTION_DAYS,
        min_keep_runs: int = DEFAULT_MIN_KEEP_RUNS,
        now: datetime | None = None,
    ) -> tuple[int, int]:
        """Expire old local evidence while preserving run receipts and active/recent runs."""
        if retention_days <= 0:
            return 0, 0
        current = now or datetime.now(UTC)
        cutoff = current - timedelta(days=retention_days)
        expired_runs = self._expire_old_runs(cutoff, current, min_keep_runs=max(0, min_keep_runs))
        removed_archives = self._remove_old_archives(cutoff)
        return expired_runs, removed_archives

    def _expire_old_runs(self, cutoff: datetime, current: datetime, *, min_keep_runs: int) -> int:
        expired = 0
        for index, run in enumerate(self.list()):
            if index < min_keep_runs or not _can_expire_evidence(run, cutoff):
                continue
            run_dir = self.directory(run.run_id)
            evidence_dir = run_dir / "evidence"
            log_path = run_dir / "run.log"
            marker = run_dir / "evidence.expired"
            try:
                if evidence_dir.is_dir() and not evidence_dir.is_symlink():
                    shutil.rmtree(evidence_dir)
                if log_path.is_file() and not log_path.is_symlink():
                    log_path.unlink()
                atomic_write(marker, f"{current.isoformat()}\n".encode())
            except OSError:
                continue
            expired += 1
        return expired

    def _remove_old_archives(self, cutoff: datetime) -> int:
        archive_root = self.root.parent / "test-archive"
        if not archive_root.is_dir() or archive_root.is_symlink():
            return 0
        removed = 0
        for issue_dir in archive_root.iterdir():
            if not issue_dir.is_dir() or issue_dir.is_symlink():
                continue
            for snapshot in issue_dir.iterdir():
                if not snapshot.is_dir() or snapshot.is_symlink():
                    continue
                if _archive_timestamp(snapshot) < cutoff:
                    shutil.rmtree(snapshot, ignore_errors=True)
                    removed += 1
            try:
                if not any(issue_dir.iterdir()):
                    issue_dir.rmdir()
            except OSError:
                continue
        return removed


def _can_expire_evidence(run: TestRun, cutoff: datetime) -> bool:
    if run.status == "running" or run.waiting_for_reply or run.evidence_expired:
        return False
    publish_pending = (
        run.status in {"completed", "blocked"}
        and not run.pilot
        and run.jira.status in {"pending", "partial", "failed"}
    )
    if publish_pending:
        return False
    completed_at = run.finished_at or run.started_at
    return completed_at < cutoff


def _archive_timestamp(snapshot: Path) -> datetime:
    match = _ARCHIVE_TIMESTAMP.match(snapshot.name)
    if match is not None:
        try:
            return datetime.strptime(match.group(1), "%Y%m%d-%H%M%S").replace(tzinfo=UTC)
        except ValueError:
            pass
    return datetime.fromtimestamp(snapshot.stat().st_mtime, UTC)


@contextmanager
def test_worker_lock(state_root: Path, workspace_id: UUID) -> Generator[bool]:
    path = state_root / "locks" / f"auto-test-{workspace_id}.lock"
    with file_lock(path, wait=False) as fd:
        yield fd is not None


def write_record(path: Path, record: BaseModel) -> None:
    if path.resolve() != path:
        raise PreflightError("Auto Test receipt path is unsafe.")
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_write(path, record.model_dump_json(indent=2).encode())
