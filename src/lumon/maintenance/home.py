"""Conservative maintenance of known files under the private state root."""

from __future__ import annotations

import re
from contextlib import nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID

from lumon.agents.agent.session_store import compact_sessions
from lumon.errors import PreflightError
from lumon.tools.storage import atomic_write, file_lock
from lumon.workspace.registry import WorkspaceRegistry
from lumon.workspace.settings import WorkspaceSettingsStore

_UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
_JOB_LOG = re.compile(rf"(delivery|scan|test|flow)-({_UUID})(?:-([a-z0-9_.-]+?))?(?:\.error)?\.log")
_SNAPSHOT = re.compile(rf"{_UUID}(?:\.\d+)?\.sh")
_MIB = 1024 * 1024


def regular(path: Path) -> bool:
    return path.resolve() == path and path.is_file() and path.stat().st_nlink == 1


def children(directory: Path) -> tuple[Path, ...]:
    if directory.resolve() != directory or not directory.is_dir():
        return ()
    return tuple(directory.iterdir())


def _unused(settings: WorkspaceSettingsStore, owner: UUID, before: float) -> bool:
    path = settings.path_for(owner)
    directory = path.parent
    if directory.resolve() != directory or directory.stat().st_mtime >= before:
        return False
    contents = children(directory)
    if not contents:
        return directory.is_dir()
    return (
        contents == (path,)
        and regular(path)
        and path.stat().st_mtime < before
        and settings.is_default_profile(owner)
    )


def _profiles(registry: WorkspaceRegistry, before: float, *, apply: bool) -> int:
    layout = registry.layout
    if not regular(layout.registry):
        return 0
    settings = WorkspaceSettingsStore(layout.root)
    count = 0
    with registry.locked() if apply else nullcontext():
        owners = {item.workspace_id for item in registry.list()}
        for directory in children(layout.profiles):
            if directory.is_symlink() or not re.fullmatch(_UUID, directory.name):
                continue
            owner = UUID(directory.name)
            if owner in owners or not _unused(settings, owner, before):
                continue
            if apply:
                with settings.locked(owner):
                    if not _unused(settings, owner, before):
                        continue
                    settings.path_for(owner).unlink(missing_ok=True)
                    directory.rmdir()
            count += 1
    return count


def _trim_log(path: Path, before: float, *, apply: bool) -> bool:
    info = path.stat()
    if info.st_mtime < before:
        if apply:
            path.unlink()
        return True
    if info.st_size <= 8 * _MIB:
        return False
    if apply:
        with path.open("rb") as stream:
            stream.seek(-_MIB, 2)
            tail = stream.read(_MIB)
        current = path.lstat()
        if (current.st_ino, current.st_size, current.st_mtime_ns) != (
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
        ):
            return False
        atomic_write(path, tail)
    return True


def _logs(root: Path, before: float, *, apply: bool) -> int:
    count = 0
    for path in children(root / "logs"):
        match = _JOB_LOG.fullmatch(path.name)
        if not match or not regular(path):
            continue
        command, owner, flow = match.groups()
        if bool(flow) != (command == "flow"):
            continue
        prefix = {"delivery": "delivery-execution", "test": "auto-test"}.get(command, command)
        suffix = f"-{flow}" if flow else ""
        lock = root / "locks" / f"{prefix}-{owner}{suffix}.lock"
        if apply and lock.exists():
            with file_lock(lock, wait=False) as fd:
                if fd is not None:
                    count += _trim_log(path, before, apply=True)
        else:
            count += _trim_log(path, before, apply=apply)
    return count


def _cache(root: Path, before: float, *, apply: bool) -> int:
    # This directory also contains login credentials, live threads and SQLite
    # databases. Never walk the complete Codex home or infer ownership by age.
    directory = root / "codex-agent"
    files = [directory / "models_cache.json"]
    files.extend(
        path for path in children(directory / "shell_snapshots") if _SNAPSHOT.fullmatch(path.name)
    )
    files.extend(
        path
        for path in children(directory / "log")
        if re.fullmatch(r"codex-tui\.log(?:\.\d+)?", path.name)
    )
    count = 0
    for path in files:
        if regular(path) and path.stat().st_mtime < before:
            if apply:
                path.unlink()
            count += 1
    return count


def clean_home(registry: WorkspaceRegistry, now: datetime, *, apply: bool) -> dict[str, int]:
    root = registry.layout.root
    if (root / "locks").resolve() != root / "locks":
        raise PreflightError("Unsafe maintenance lock directory.")
    before = (now - timedelta(days=30)).timestamp()
    return {
        "orphan_profiles": _profiles(registry, before, apply=apply),
        "scheduler_logs": _logs(root, before, apply=apply),
        "codex_cache": _cache(root, before, apply=apply),
        "session_payloads": compact_sessions(root, now - timedelta(days=180), apply=apply),
    }
