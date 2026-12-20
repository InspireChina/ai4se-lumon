"""Scope simulator evidence, QA links and protected login to the owned app."""

from __future__ import annotations

import asyncio
import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from urllib.parse import unquote, urlsplit

from lumon.auto_test.config import https_origin
from lumon.auto_test.diagnostics import Redact
from lumon.auto_test.drivers import MAX_PNG_BYTES, validated_png
from lumon.auto_test.process import (
    CommandTimeout,
    build_environment,
    command,
    owned_process,
)
from lumon.errors import PreflightError

_VERSION = "2.7.0"


@dataclass(frozen=True, slots=True)
class IosComputerUse:
    axe: Path
    simulator_id: str


async def prepare_ios_computer_use(simulator_id: str) -> IosComputerUse:
    npx = shutil.which("npx")
    if npx is None:
        raise PreflightError("Install Node.js and npx for protected iOS login.")
    output = await command(
        (npx, "--yes", f"--package=xcodebuildmcp@{_VERSION}", "--", "which", "xcodebuildmcp"),
        label="Prepare protected iOS login",
        read=True,
        timeout=300,
        max_output=4096,
    )
    executable = Path(output.decode().strip())
    package = executable.resolve().parent.parent
    axe = package / "bundled" / "axe"
    try:
        metadata: object = json.loads((package / "package.json").read_bytes())
    except (OSError, ValueError) as exc:
        raise PreflightError("The iOS login helper is unavailable.") from exc
    if (
        not isinstance(metadata, dict)
        or cast(dict[str, object], metadata).get("name") != "xcodebuildmcp"
        or cast(dict[str, object], metadata).get("version") != _VERSION
        or not executable.is_file()
        or not axe.is_file()
    ):
        raise PreflightError("The iOS login helper is unavailable.")
    return IosComputerUse(axe, simulator_id)


def approved_link(url: str, origins: tuple[str, ...], redact: Redact) -> bool:
    if not 1 <= len(url) <= 2048:
        return False
    try:
        if https_origin(url) not in origins or not urlsplit(url).netloc.isascii():
            return False
        decoded = unquote(url, errors="strict")
    except ValueError:
        return False
    # Never pass credentials, nested destinations or redaction markers to simctl.
    return (
        "[REDACTED]" not in decoded
        and redact(decoded) == decoded
        and not re.search(r"[\x00-\x1f\x7f\\]|%[0-9a-fA-F]{2}", decoded)
        and "//" not in decoded.partition("://")[2]
        and not re.search(
            r"(?i)(token|secret|password|passwd|auth|api[_-]?key|signature|session|credential)"
            r"\s*=",
            decoded,
        )
    )


async def open_qa_link(udid: str, url: str, origins: tuple[str, ...], redact: Redact) -> None:
    if not approved_link(url, origins, redact):
        raise PreflightError("Use a credential-free HTTPS link on an approved QA origin.")
    try:
        await command(
            ("xcrun", "simctl", "openurl", udid, url),
            label="Open the approved iOS QA link",
            timeout=15,
            redact=lambda _: "[REDACTED]",
        )
    except (PreflightError, TimeoutError) as exc:
        reason = "timed out" if isinstance(exc, (CommandTimeout, TimeoutError)) else "failed"
        raise PreflightError(f"iOS link {reason}. Do not repeat the action.") from exc


class _ForegroundPending(PreflightError):
    """The app may still be launching."""


async def simulator_png(udid: str, directory: Path) -> bytes:
    with TemporaryDirectory(prefix="ios-screenshot-", dir=directory) as folder:
        path = Path(folder) / "screen.png"
        await command(
            ("xcrun", "simctl", "io", udid, "screenshot", str(path)),
            label="Capture the iOS test screen",
            timeout=20,
        )
        try:
            with path.open("rb") as stream:
                return validated_png(stream.read(MAX_PNG_BYTES + 1))
        except OSError as exc:
            raise PreflightError("The iOS test screenshot is unavailable.") from exc


@dataclass(frozen=True, slots=True)
class IosScreen:
    computer: IosComputerUse
    app_pid: int

    async def require_target(self) -> None:
        for attempt in range(4):
            try:
                await self._read_root()
                return
            except _ForegroundPending:
                if attempt == 3:
                    raise
                await asyncio.sleep(0.5)

    async def _read_root(self) -> None:
        output = await command(
            (str(self.computer.axe), "describe-ui", "--udid", self.computer.simulator_id),
            label="Read the iOS test screen",
            read=True,
            timeout=20,
            max_output=8 * 1024 * 1024,
            redact=lambda _: "[REDACTED]",
        )
        try:
            hierarchy: object = json.loads(output)
        except ValueError as exc:
            raise PreflightError("The iOS computer-use skill returned an invalid screen.") from exc
        if isinstance(hierarchy, list):
            for entry in cast(list[object], hierarchy):
                if (
                    isinstance(entry, dict)
                    and cast(dict[str, object], entry).get("pid") == self.app_pid
                ):
                    return
        raise _ForegroundPending("The configured iOS QA app is no longer in the foreground.")

    async def fill_focused_login(self, value: str) -> None:
        """Send a local QA value only to the owned app on this simulator."""
        await self.require_target()
        if len(value) > 4096 or any(not 32 <= ord(char) <= 126 for char in value):
            raise PreflightError("The iOS computer-use keyboard needs US keyboard characters.")
        async with (
            asyncio.timeout(180),
            owned_process(
                (str(self.computer.axe), "type", "--stdin", "--udid", self.computer.simulator_id),
                write=True,
                environment=build_environment(),
            ) as process,
        ):
            await process.communicate(value.encode("ascii"))
            if process.returncode:
                raise PreflightError("The iOS computer-use skill could not fill the test field.")
