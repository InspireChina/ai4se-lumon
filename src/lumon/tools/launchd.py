"""Owner-only macOS LaunchAgents for Lumon poll commands."""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path
from typing import Literal
from uuid import UUID

from lumon.errors import PreflightError
from lumon.tools.storage import atomic_write
from lumon.workspace.settings import validate_schedule_expression


def launchd_path() -> str:
    """Keep the current PATH order and add the standard tool directories."""

    current = os.environ.get("PATH", "").split(os.pathsep)
    fallback = (
        str(Path.home() / ".local" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
        "/usr/sbin",
        "/sbin",
    )
    directories = [directory for directory in (*current, *fallback) if directory]
    return os.pathsep.join(dict.fromkeys(directories))


def launchd_timing(
    expression: str,
    *,
    label: str = "Auto Delivery",
) -> dict[str, object]:
    """Translate the supported cron subset into Launchd calendar settings."""

    fields = validate_schedule_expression(expression, label=label).split()
    minute, hour, day_of_week = fields[0], fields[1], fields[4]
    if fields[2:4] != ["*", "*"]:
        raise PreflightError(
            f"{label} schedule supports minute/hour schedules only; use * for day and month."
        )
    if minute.startswith("*/") and hour == "*" and day_of_week == "*":
        return {"StartInterval": int(minute[2:]) * 60}
    if not minute.isdigit() or not hour.isdigit():
        raise PreflightError(
            f"{label} schedule must use a numeric minute and hour or */N intervals."
        )
    minute_value = int(minute)
    hour_value = int(hour)
    if not 0 <= minute_value <= 59 or not 0 <= hour_value <= 23:
        raise PreflightError(f"{label} schedule contains an invalid minute or hour.")
    weekdays = _weekday_values(day_of_week, label)
    entries = [
        {
            "Minute": minute_value,
            "Hour": hour_value,
            **({"Weekday": day} if day is not None else {}),
        }
        for day in weekdays
    ]
    return {"StartCalendarInterval": entries[0] if len(entries) == 1 else entries}


def _weekday_values(value: str, label: str) -> list[int | None]:
    if value == "*":
        return [None]
    values: list[int | None] = []
    try:
        for item in value.split(","):
            if item.startswith("*/"):
                raise ValueError
            if "-" in item:
                start, end = (int(part) for part in item.split("-", 1))
                if start > end:
                    raise ValueError
                values.extend(range(start, end + 1))
            else:
                values.append(int(item))
    except ValueError as exc:
        raise PreflightError(f"{label} schedule contains an invalid weekday.") from exc
    if any(item is None or not 0 <= item <= 7 for item in values):
        raise PreflightError(f"{label} schedule contains an invalid weekday.")
    return values


def install_job(
    path: Path,
    *,
    command: Literal["flow", "delivery", "auto-test", "scan"],
    workspace: Path,
    workspace_id: UUID,
    state_root: Path,
    expression: str,
    label: str,
    flow_id: str | None = None,
) -> None:
    if sys.platform != "darwin":
        raise PreflightError(f"{label} scheduling currently requires macOS.")
    timing = launchd_timing(expression, label=label)
    logs = state_root / "logs"
    name = f"{command}-{workspace_id}"
    arguments = [sys.executable, "-m", "lumon", command, "poll"]
    if command != "auto-test":
        arguments.extend(["--workspace", str(workspace)])
    arguments.extend(["--workspace-id", str(workspace_id)])
    if flow_id is not None:
        arguments.extend(["--flow-id", flow_id])
        name += f"-{flow_id}"
    payload = {
        "Label": path.stem,
        "ProgramArguments": [*arguments, "--json"],
        "WorkingDirectory": str(workspace),
        "EnvironmentVariables": {
            "HOME": str(Path.home()),
            "PATH": launchd_path(),
            "LUMON_HOME": str(state_root),
        },
        "StandardOutPath": str(logs / f"{name}.log"),
        "StandardErrorPath": str(logs / f"{name}.error.log"),
        "RunAtLoad": False,
        **timing,
    }
    try:
        for directory in (logs, path.parent):
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            directory.chmod(0o700)
        if path.is_symlink():
            raise PreflightError("LaunchAgent paths must not be symlinks.")
        previous = path.read_bytes() if path.exists() else None
        atomic_write(path, plistlib.dumps(payload))
        try:
            _launchctl("bootout", path)
            _launchctl("bootstrap", path)
        except PreflightError:
            if previous is None:
                path.unlink(missing_ok=True)
            else:
                atomic_write(path, previous)
                _launchctl("bootstrap", path)
            raise
    except OSError as exc:
        raise PreflightError(f"Unable to prepare {label} schedule.") from exc


def remove_job(path: Path) -> None:
    try:
        if sys.platform == "darwin" and path.is_file() and not path.is_symlink():
            _launchctl("bootout", path)
        path.unlink(missing_ok=True)
    except OSError as exc:
        raise PreflightError("Unable to remove the Lumon schedule.") from exc


def _launchctl(action: str, path: Path) -> None:
    try:
        result = subprocess.run(
            ["launchctl", action, f"gui/{os.getuid()}", str(path)],
            check=False,
            capture_output=True,
            timeout=10,
        )
        if action == "bootout" and result.returncode:
            # A job that was never loaded needs no cleanup. Keep the plist for retry
            # if the job still exists after bootout.
            remaining = subprocess.run(
                ["launchctl", "print", f"gui/{os.getuid()}/{path.stem}"],
                check=False,
                capture_output=True,
                timeout=10,
            )
            if remaining.returncode == 0:
                raise PreflightError("Unable to unload the Lumon schedule.")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PreflightError("Unable to communicate with launchd.") from exc
    if result.returncode and action == "bootstrap":
        raise PreflightError("Unable to install the Lumon schedule.")
