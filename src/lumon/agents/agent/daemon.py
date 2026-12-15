"""Read Agent process status without mutating its runtime files."""

import os
from pathlib import Path


def read_runtime_pid(root: Path) -> tuple[Path, int | None]:
    for path in (root / "agent.pid", root / "mark-agent.pid"):
        pid = read_pid(path)
        if pid is not None:
            return path, pid
    return root / "agent.pid", None


def read_pid(path: Path) -> int | None:
    try:
        value = path.read_text(encoding="utf-8").strip()
        pid = int(value)
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return pid if 0 < pid <= 2**31 - 1 else None


def pid_is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def live_pid(root: Path) -> int | None:
    _, pid = read_runtime_pid(root)
    return pid if pid is not None and pid_is_running(pid) else None
