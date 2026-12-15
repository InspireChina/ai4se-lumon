"""Start a detached CLI worker while retaining its exclusive execution lock."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from threading import Thread
from typing import Literal
from uuid import UUID

from lumon.errors import PreflightError


def start_worker(
    command: Literal["delivery", "flow", "scan"],
    *,
    state_root: Path,
    workspace: Path,
    workspace_id: UUID,
    run_id: str,
    lock_fd: int,
    options: tuple[str, ...] = (),
) -> None:
    action = "resume" if command == "delivery" else "run"
    arguments = [
        sys.executable,
        "-m",
        "lumon",
        command,
        action,
        "--workspace",
        str(workspace),
        "--workspace-id",
        str(workspace_id),
        "--run-id",
        run_id,
        "--lock-fd",
        str(lock_fd),
        *options,
    ]
    try:
        process = subprocess.Popen(
            arguments,
            env={**os.environ, "LUMON_HOME": str(state_root)},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            pass_fds=(lock_fd,),
        )
    except OSError as exc:
        raise PreflightError(f"Unable to start the {command} worker.") from exc
    # Reap children while this server lives. Server shutdown never signals the worker.
    Thread(target=process.wait, daemon=True).start()
