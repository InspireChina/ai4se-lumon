"""Small owner-only JSON receipts for Delivery runs and notifications."""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from itertools import batched
from pathlib import Path
from threading import Lock
from typing import cast
from uuid import UUID

from pydantic import TypeAdapter, ValidationError

from lumon.delivery.index import DeliveryIndex
from lumon.delivery.model import (
    DeliveryActivity,
    DeliveryEvent,
    DeliveryPoll,
    DeliveryPollState,
    DeliveryRun,
    DeliveryStageTiming,
    DeliveryState,
)
from lumon.delivery.scheduler import delivery_receipt_lock
from lumon.errors import PreflightError
from lumon.tools.storage import atomic_write, transaction
from lumon.workspace.layout import WorkspaceLayout
from lumon.workspace.manifest import load_manifest
from lumon.workspace.registry import UserStateLayout

_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_HISTORY_BATCH_SIZE = 512
_STAGE_TIMINGS = TypeAdapter(tuple[DeliveryStageTiming, ...])

type _Directories = tuple[os.DirEntry[str], ...]
type _FileVersion = tuple[int, int, int, int, int]
type _Receipts[T] = dict[str, tuple[_FileVersion, T]]


class _ReceiptIndex[T]:
    """Reuse immutable receipts while other processes write or replace files."""

    def __init__(self) -> None:
        self._entries: _Receipts[T] | None = None

    def refresh(
        self, directories: _Directories, filename: str, read: Callable[[Path, str], T]
    ) -> list[T]:
        # Overlap cold filesystem lookups, keeping small histories and refreshes
        # on the calling thread. Merge in scan order to preserve timestamp ties.
        if self._entries is None and len(directories) > _HISTORY_BATCH_SIZE:
            current: _Receipts[T] = {}
            with ThreadPoolExecutor(max_workers=6) as pool:
                batches = [
                    pool.submit(self._scan, batch, filename, read)
                    for batch in batched(directories, _HISTORY_BATCH_SIZE)
                ]
                for batch in batches:
                    current.update(batch.result())
        else:
            current = self._scan(directories, filename, read)
        self._entries = current
        return [receipt for _, receipt in current.values()]

    def _scan(
        self, directories: _Directories, filename: str, read: Callable[[Path, str], T]
    ) -> _Receipts[T]:
        previous = self._entries or {}
        current: _Receipts[T] = {}
        for directory in directories:
            path = directory.path + os.sep + filename
            try:
                info = os.lstat(path)
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            version = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            cached = previous.get(directory.name)
            if cached is None or cached[0] != version:
                try:
                    cached = (version, read(Path(path), directory.name))
                except PreflightError:
                    continue
            current[directory.name] = cached
        return current


class _WorkspaceHistory:
    def __init__(self) -> None:
        self.lock = Lock()
        self.runs = _ReceiptIndex[DeliveryRun]()
        self.polls = _ReceiptIndex[DeliveryPoll]()


def _run_directories(root: Path) -> _Directories:
    # The Workspace is already canonical. Check the shared parent once, then accept
    # only direct, non-symlink children and regular receipt files below it.
    if not root.is_dir() or root.resolve() != root:
        return ()
    with os.scandir(root) as entries:
        return tuple(
            entry
            for entry in entries
            if entry.is_dir(follow_symlinks=False) and _RUN_ID.fullmatch(entry.name)
        )


class DeliveryRunStore:
    """Persist one run and its notification receipts under the Workspace."""

    def __init__(self, state_root: Path | None = None) -> None:
        self.state_root = UserStateLayout.from_root(state_root).root
        self._histories: dict[Path, _WorkspaceHistory] = {}

    def _history(self, workspace: Path) -> tuple[Path, _WorkspaceHistory]:
        root = WorkspaceLayout.from_root(workspace).control_dir / "runs"
        return root, self._histories.setdefault(root, _WorkspaceHistory())

    def history(self, workspace: Path) -> tuple[tuple[DeliveryRun, ...], tuple[DeliveryPoll, ...]]:
        """Read both lists in a single directory scan, including older active polls."""

        root, index = self._history(workspace)
        with index.lock:
            directories = _run_directories(root)
            return self._runs(index, directories), self._polls(index, directories)

    def path_for(self, workspace: Path, run_id: str) -> Path:
        """Return a safe run directory path."""

        if _RUN_ID.fullmatch(run_id) is None:
            raise PreflightError("Delivery run ID contains unsafe characters.")
        directory = WorkspaceLayout.from_root(workspace).control_dir / "runs" / run_id
        # Receipts must not follow a symlink into another Workspace or user directory.
        if directory.resolve().parent != directory.parent.resolve() or directory.is_symlink():
            raise PreflightError("Delivery run directory is outside this Workspace.")
        if directory.parent.resolve() != workspace.resolve() / "lumon" / "runs":
            raise PreflightError("Delivery run directory is outside this Workspace.")
        return directory

    def save(self, workspace: Path, run: DeliveryRun) -> None:
        """Atomically write the non-sensitive run receipt."""

        directory = self.path_for(workspace, run.run_id)
        directory.mkdir(parents=True, exist_ok=True)
        _secure_directory(directory)
        payload = {
            "run_id": run.run_id,
            "story_key": run.story_key,
            "story_title": run.story_title,
            "state": run.state.value,
            "phase": run.phase,
            "started_at": run.started_at.isoformat(),
            "finished_at": run.finished_at.isoformat() if run.finished_at else None,
            "workspace_id": str(run.workspace_id) if run.workspace_id else None,
            "jira_url": run.jira_url,
            "repository": run.repository,
            "branch": run.branch,
            "pull_request_url": run.pull_request_url,
            "reason": run.reason,
            "verification_summary": run.verification_summary,
            "detail": run.detail,
            "poll_id": run.poll_id,
            "attempt": run.attempt,
            "attempt_started_at": run.attempt_started_at.isoformat()
            if run.attempt_started_at
            else None,
            "agent_session_id": run.agent_session_id,
            "checkpoint": run.checkpoint,
            "worktree_snapshot": run.worktree_snapshot,
            "result_comment_id": run.result_comment_id,
            "jira_reentry_id": run.jira_reentry_id,
            "blocker_comment_id": run.blocker_comment_id,
            "stage_timings": [timing.model_dump(mode="json") for timing in run.stage_timings],
        }
        # An unconfirmed owner is a read-time warning, never a durable outcome.
        if run.recovery == "interrupted":
            payload["recovery"] = run.recovery
        with DeliveryIndex(directory.parent, self.state_root).writing(run):
            _atomic_write(directory / "run.json", payload)

    def archive_attempt(self, workspace: Path, run: DeliveryRun) -> None:
        """Retain the exact previous receipt; never replace an attempt's audit trail."""

        directory = self.path_for(workspace, run.run_id)
        target = directory / f"attempt-{run.attempt}.json"
        _reject_symlink(target)
        source = directory / "run.json"
        _reject_symlink(source)
        try:
            payload = json.loads(source.read_text(encoding="utf-8"))
            if target.exists():
                if json.loads(target.read_text(encoding="utf-8")) != payload:
                    raise PreflightError("This Delivery attempt has a different archived receipt.")
                return  # Recover a crash after archiving but before activating the next attempt.
        except (OSError, ValueError) as exc:
            raise PreflightError("Unable to archive the previous Delivery attempt.") from exc
        _atomic_write(target, payload)

    def restore_history(self, workspace: Path, run_id: str) -> None:
        path = self.path_for(workspace, run_id) / "history-deleted.json"
        _reject_symlink(path)
        path.unlink(missing_ok=True)

    def set_control(self, workspace: Path, poll_id: str, *, stopping: bool) -> None:
        directory = self.path_for(workspace, poll_id)
        _atomic_write(directory / "control.json", {"stopping": stopping})

    def save_session(self, workspace: Path, poll_id: str, session_id: str) -> None:
        UUID(session_id)
        directory = self.path_for(workspace, poll_id)
        _atomic_write(directory / "session.json", {"agent_session_id": session_id})

    def load_session(self, workspace: Path, poll_id: str) -> str | None:
        path = self.path_for(workspace, poll_id) / "session.json"
        _reject_symlink(path)
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            session_id = payload["agent_session_id"]
            return str(UUID(session_id))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise PreflightError("Unable to read Delivery Agent session.") from exc

    def stop_requested(self, workspace: Path, poll_id: str) -> bool | None:
        """None identifies legacy executions that cannot acknowledge a stop request."""

        path = self.path_for(workspace, poll_id) / "control.json"
        _reject_symlink(path)
        if not path.exists():
            return None
        try:
            payload: object = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("Invalid execution control receipt.")
            stopping = cast(dict[str, object], payload).get("stopping")
            if not isinstance(stopping, bool):
                raise ValueError("Invalid execution control receipt.")
            return stopping
        except (OSError, ValueError) as exc:
            raise PreflightError("Unable to read Delivery execution control.") from exc

    def load(self, workspace: Path, run_id: str) -> DeliveryRun:
        """Read one persisted run."""

        path = self.path_for(workspace, run_id) / "run.json"
        _reject_symlink(path)
        return self._read_run(path, run_id)

    @staticmethod
    def _read_run(path: Path, run_id: str) -> DeliveryRun:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PreflightError(f"Unable to read Delivery run: {path}") from exc
        run = _run_from_payload(payload, path)
        if run.run_id != run_id:
            raise PreflightError("Delivery receipt ID does not match its directory.")
        return run

    def list(self, workspace: Path) -> tuple[DeliveryRun, ...]:
        """List valid Story receipts, ignoring other workflow folders."""

        root, index = self._history(workspace)
        with index.lock:
            return self._runs(index, _run_directories(root))

    def _runs(self, index: _WorkspaceHistory, directories: _Directories) -> tuple[DeliveryRun, ...]:
        runs = index.runs.refresh(directories, "run.json", self._read_run)
        return tuple(
            sorted(runs, key=lambda run: run.attempt_started_at or run.started_at, reverse=True)
        )

    def delete_history(self, workspace: Path, run_id: str) -> None:
        """Hide a finished history entry while retaining audit and duplicate-run guards."""

        run = self.load(workspace, run_id)
        if run.state == DeliveryState.RUNNING:
            raise PreflightError("An active Delivery run cannot be deleted from history.")
        path = self.path_for(workspace, run_id) / "history-deleted.json"
        _reject_symlink(path)
        _atomic_write(path, {"deleted": True})

    def history_deleted(self, workspace: Path, run_id: str) -> bool:
        """Return the Dashboard-only soft-deletion marker; core receipts stay readable."""

        path = self.path_for(workspace, run_id) / "history-deleted.json"
        _reject_symlink(path)
        return path.is_file()

    def save_poll(self, workspace: Path, poll: DeliveryPoll) -> None:
        directory = self.path_for(workspace, poll.run_id)
        directory.mkdir(parents=True, exist_ok=True)
        _secure_directory(directory)
        payload = {
            "run_id": poll.run_id,
            "workspace_id": str(poll.workspace_id),
            "state": poll.state.value,
            "started_at": poll.started_at.isoformat(),
            "finished_at": poll.finished_at.isoformat() if poll.finished_at else None,
            "phase": poll.phase,
            "detail": poll.detail,
        }
        index = DeliveryIndex(directory.parent, self.state_root)
        with index.writing(poll):
            _atomic_write(directory / "poll.json", payload)

    def index(self, workspace: Path) -> DeliveryIndex:
        root, _ = self._history(workspace)
        index = DeliveryIndex(root, self.state_root)
        index.prepare(lambda: self.history(workspace))
        return index

    def for_poll(self, workspace: Path, poll_id: str) -> tuple[DeliveryRun, ...]:
        ids = self.index(workspace).claimed(poll_id)
        return tuple(run for key in ids if (run := self.load(workspace, key)).poll_id == poll_id)

    def discard_idle(
        self, workspace: Path, workspace_id: UUID, run_id: str, *, apply: bool
    ) -> bool:
        """Only discard standalone idle polls with a known file layout."""
        if not re.fullmatch(r"[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", run_id):
            return False
        directory = self.path_for(workspace, run_id)
        if not directory.is_dir():
            return False
        files = tuple(directory.iterdir())
        allowed = {"poll.json", "activity.json", "control.json", ".activity.lock"}
        if any(
            f.name not in allowed
            or f.is_symlink()
            or not f.is_file()
            or f.stat().st_nlink != 1
            or (f.name == ".activity.lock" and f.stat().st_size != 0)
            for f in files
        ):
            return False
        if not (directory / "poll.json").is_file():
            return False
        poll = self.load_poll(workspace, run_id)
        if (
            poll.state != DeliveryPollState.IDLE
            or poll.workspace_id != workspace_id
            or poll.finished_at is None
            or self.stop_requested(workspace, run_id)
        ):
            return False
        if apply:
            for path in sorted(files, key=lambda item: item.name == "poll.json"):
                path.unlink()
            directory.rmdir()
        return True

    def load_poll(self, workspace: Path, run_id: str) -> DeliveryPoll:
        path = self.path_for(workspace, run_id) / "poll.json"
        _reject_symlink(path)
        return self._read_poll(path, run_id)

    @staticmethod
    def _read_poll(path: Path, run_id: str) -> DeliveryPoll:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("Expected a poll receipt.")
            values = cast(dict[str, object], payload)
            poll = DeliveryPoll(
                run_id=_required_string(values, "run_id", path),
                workspace_id=UUID(_required_string(values, "workspace_id", path)),
                state=DeliveryPollState(_required_string(values, "state", path)),
                started_at=_timestamp(_required_string(values, "started_at", path)),
                finished_at=_optional_datetime(values.get("finished_at"), path),
                phase=_required_string(values, "phase", path),
                detail=_optional_string(values.get("detail"), path) or "",
            )
            if poll.run_id != run_id:
                raise ValueError("Poll ID does not match its directory.")
            return poll
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise PreflightError(f"Unable to read Delivery poll: {path}") from exc

    def list_polls(self, workspace: Path) -> tuple[DeliveryPoll, ...]:
        root, index = self._history(workspace)
        with index.lock:
            return self._polls(index, _run_directories(root))

    def _polls(
        self, index: _WorkspaceHistory, directories: _Directories
    ) -> tuple[DeliveryPoll, ...]:
        polls = index.polls.refresh(directories, "poll.json", self._read_poll)
        return tuple(sorted(polls, key=lambda poll: poll.started_at, reverse=True))

    def activity(self, workspace: Path, run_id: str) -> tuple[DeliveryActivity, ...]:
        path = self.path_for(workspace, run_id) / "activity.json"
        _reject_symlink(path)
        if not path.exists():
            return ()
        try:
            if path.stat().st_size > 1024 * 1024:
                raise ValueError("Activity receipt exceeds the size limit.")
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, list):
                raise ValueError("Invalid activity receipt.")
            entries = cast(list[object], payload)
            if len(entries) > 200:
                raise ValueError("Invalid activity receipt.")
            return tuple(_activity_from_payload(item, path) for item in entries)
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise PreflightError(f"Unable to read Delivery activity: {path}") from exc

    def record_activity(self, workspace: Path, run_id: str, activity: DeliveryActivity) -> None:
        directory = self.path_for(workspace, run_id)
        directory.mkdir(parents=True, exist_ok=True)
        _secure_directory(directory)
        manifest = WorkspaceLayout.from_root(workspace).manifest
        if manifest.exists():
            workspace_id = load_manifest(manifest).workspace_id
            lock = delivery_receipt_lock(self.state_root, workspace_id, wait=True)
        else:
            # Standalone legacy receipts have no registered Workspace ID.
            lock = transaction(directory / ".activity.lock")
        with lock:
            self._append_activity(workspace, run_id, activity, directory)

    def _append_activity(
        self, workspace: Path, run_id: str, activity: DeliveryActivity, directory: Path
    ) -> None:
        recent = (*self.activity(workspace, run_id), activity)[-200:]
        entries: list[dict[str, object]] = [
            {
                "at": item.at.isoformat(),
                "phase": item.phase,
                "detail": item.detail,
                "command": item.command,
                "operation_id": item.operation_id,
                "exit_code": item.exit_code,
            }
            for item in recent
        ]
        while (
            len(json.dumps(entries, ensure_ascii=False, indent=2).encode("utf-8")) > 1024 * 1024 - 1
        ):
            entries.pop(0)
        _atomic_write(directory / "activity.json", entries)

    def notification_sent(
        self, workspace: Path, run_id: str, event: DeliveryEvent, *, attempt: int
    ) -> bool:
        """Legacy unscoped receipts belong to the first attempt only."""

        payload = self._load_notifications(workspace, run_id)
        return f"{attempt}:{event.value}" in payload or (attempt == 1 and event.value in payload)

    def record_notification(
        self,
        workspace: Path,
        run_id: str,
        event: DeliveryEvent,
        detail: str,
        sent_at: datetime,
        *,
        attempt: int,
    ) -> None:
        """Record a safe successful notification receipt."""

        directory = self.path_for(workspace, run_id)
        directory.mkdir(parents=True, exist_ok=True)
        _secure_directory(directory)
        payload = self._load_notifications(workspace, run_id)
        payload[f"{attempt}:{event.value}"] = {"sent_at": sent_at.isoformat(), "detail": detail}
        _atomic_write(directory / "notifications.json", payload)

    def _load_notifications(self, workspace: Path, run_id: str) -> dict[str, object]:
        path = self.path_for(workspace, run_id) / "notifications.json"
        _reject_symlink(path)
        if not path.exists():
            return {}
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PreflightError(f"Unable to read Delivery notifications: {path}") from exc
        if not isinstance(payload, dict):
            raise PreflightError(f"Invalid Delivery notifications receipt: {path}")
        return cast(dict[str, object], payload)


def _read_stage_timings(raw: object) -> tuple[DeliveryStageTiming, ...]:
    try:
        return _STAGE_TIMINGS.validate_python(raw)
    except ValidationError:
        # A damaged optional timeline must not hide the Story or disable resume.
        return ()


def _run_from_payload(payload: object, source: Path) -> DeliveryRun:
    if not isinstance(payload, dict):
        raise PreflightError(f"Invalid Delivery run receipt: {source}")
    values = cast(dict[str, object], payload)
    try:
        workspace_id = values.get("workspace_id")
        state = DeliveryState(_required_string(values, "state", source))
        interrupted = state == DeliveryState.FAILED and values.get("recovery") == "interrupted"
        return DeliveryRun(
            run_id=_required_string(values, "run_id", source),
            story_key=_required_string(values, "story_key", source),
            story_title=_required_string(values, "story_title", source),
            state=state,
            phase=_required_string(values, "phase", source),
            started_at=_timestamp(_required_string(values, "started_at", source)),
            finished_at=_optional_datetime(values.get("finished_at"), source),
            workspace_id=(None if workspace_id is None else UUID(str(workspace_id))),
            jira_url=_optional_string(values.get("jira_url"), source),
            repository=_optional_string(values.get("repository"), source),
            branch=_optional_string(values.get("branch"), source),
            pull_request_url=_optional_string(values.get("pull_request_url"), source),
            reason=_optional_string(values.get("reason"), source),
            verification_summary=_optional_string(values.get("verification_summary"), source),
            detail=_optional_string(values.get("detail"), source),
            poll_id=_optional_string(values.get("poll_id"), source),
            attempt=_attempt(values.get("attempt", 1)),
            attempt_started_at=_optional_datetime(values.get("attempt_started_at"), source),
            agent_session_id=_optional_string(values.get("agent_session_id"), source),
            checkpoint=_optional_string(values.get("checkpoint"), source),
            worktree_snapshot=_optional_string(values.get("worktree_snapshot"), source),
            result_comment_id=_optional_string(values.get("result_comment_id"), source),
            jira_reentry_id=_optional_string(values.get("jira_reentry_id"), source),
            blocker_comment_id=_optional_string(values.get("blocker_comment_id"), source),
            stage_timings=_read_stage_timings(values.get("stage_timings", [])),
            recovery="interrupted" if interrupted else None,
        )
    except (TypeError, ValueError) as exc:
        raise PreflightError(f"Invalid Delivery run receipt: {source}") from exc


def _attempt(value: object) -> int:
    if type(value) is not int or value < 1:
        raise ValueError("Invalid Delivery attempt.")
    return value


def _required_string(payload: dict[str, object], key: str, source: Path) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value.strip():
        raise PreflightError(f"Invalid Delivery run field '{key}': {source}")
    return value


def _optional_string(value: object, source: Path) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise PreflightError(f"Invalid Delivery run text field: {source}")
    return value


def _optional_datetime(value: object, source: Path) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise PreflightError(f"Invalid Delivery run timestamp: {source}")
    try:
        return _timestamp(value)
    except ValueError as exc:
        raise PreflightError(f"Invalid Delivery run timestamp: {source}") from exc


def _activity_from_payload(payload: object, source: Path) -> DeliveryActivity:
    if not isinstance(payload, dict):
        raise PreflightError(f"Invalid Delivery activity: {source}")
    values = cast(dict[str, object], payload)
    exit_code = values.get("exit_code")
    if exit_code is not None and type(exit_code) is not int:
        raise PreflightError(f"Invalid Delivery activity exit code: {source}")
    return DeliveryActivity(
        at=_timestamp(_required_string(values, "at", source)),
        phase=_required_string(values, "phase", source),
        detail=_required_string(values, "detail", source),
        command=_optional_string(values.get("command"), source),
        operation_id=_optional_string(values.get("operation_id"), source),
        exit_code=exit_code,
    )


def _timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("Delivery timestamps must include a timezone.")
    return parsed


def _reject_symlink(path: Path) -> None:
    if path.is_symlink():
        raise PreflightError("Delivery receipt must not be a symbolic link.")


def _atomic_write(path: Path, payload: Mapping[str, object] | list[dict[str, object]]) -> None:
    content = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    atomic_write(path, content.encode())


def _secure_directory(path: Path) -> None:
    try:
        path.chmod(0o700)
    except OSError as exc:
        raise PreflightError(f"Unable to secure Delivery receipt directory: {path}") from exc
