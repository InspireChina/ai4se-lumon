"""Atomic run receipts and evidence paths shared by the CLI and Dashboard."""

from __future__ import annotations

import hashlib
import os
import tempfile
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel, ValidationError

from lumon.auto_test.diagnostics import Redact, RunLog, TestRedactor
from lumon.auto_test.model import Artifact, PollResult, TestRun
from lumon.errors import PreflightError
from lumon.tools.storage import atomic_write, file_lock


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

    def archive_issue(self, selected: TestRun, attempt_ids: tuple[UUID, ...]) -> None:
        """Archive the confirmed card snapshot while holding the Auto Test worker lock."""
        attempts = [
            run
            for run in self.list()
            if run.workspace_id == selected.workspace_id
            and run.jira_site.casefold() == selected.jira_site.casefold()
            and run.issue_key == selected.issue_key
        ]
        if any(run.status == "running" for run in attempts):
            raise PreflightError("Stop the running test before resetting this card.")
        ids = {run.run_id for run in attempts}
        if selected.run_id not in ids or len(attempt_ids) != len(ids) or set(attempt_ids) != ids:
            raise PreflightError("The card's test history changed. Reload before resetting.")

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
