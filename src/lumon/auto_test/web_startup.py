"""Prepare a local Web server and verify its listening process before navigation."""

import asyncio
import os
import re
import shlex
import socket
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from lumon.auto_test.config import PlatformEnvironment
from lumon.auto_test.process import command
from lumon.auto_test.targets import node_commands
from lumon.errors import PreflightError

_LOOPBACK = {"localhost", "127.0.0.1", "::1"}
_CRA_START = re.compile(r"(?:(?:REACT_APP_\w+=[\w.-]+)\s+)*yarn\s+react-scripts\s+start")


@dataclass(frozen=True, slots=True, repr=False)
class WebStartup:
    url: str
    argv: tuple[str, ...]
    install: tuple[str, ...]
    environment: dict[str, str]


def check_startup_url(env: PlatformEnvironment) -> None:
    if not env.app_url:
        raise PreflightError("Set an App URL for the Web startup command.")
    if urlsplit(env.app_url).hostname not in _LOOPBACK and not _CRA_START.fullmatch(
        env.startup_command
    ):
        raise PreflightError(
            "Use a loopback App URL, or clear the startup command for a deployment."
        )


def prepare_startup(env: PlatformEnvironment, checkout: Path) -> WebStartup:
    check_startup_url(env)
    parsed = urlsplit(env.app_url)
    url = env.app_url
    overrides = {"BROWSER": "none"}
    if _CRA_START.fullmatch(env.startup_command):
        # A deployed sign-in URL cannot attest to a local React build. Start at the
        # local router root without forwarding remote query parameters or fragments.
        if parsed.hostname not in _LOOPBACK:
            with socket.socket() as reserve:
                reserve.bind(("127.0.0.1", 0))
                url = f"http://127.0.0.1:{reserve.getsockname()[1]}/"
            parsed = urlsplit(url)
        install, runner = node_commands(checkout)
        for item in shlex.split(env.startup_command)[:-3]:
            key, _, value = item.partition("=")
            overrides[key] = value
        overrides.update(
            HOST=parsed.hostname or "127.0.0.1",
            PORT=str(parsed.port or (443 if parsed.scheme == "https" else 80)),
            HTTPS="true" if parsed.scheme == "https" else "false",
        )
        return WebStartup(url, (*runner, "react-scripts", "start"), install, overrides)
    return WebStartup(url, ("/bin/sh", "-c", env.startup_command), (), overrides)


async def wait_for_web(url: str, process: asyncio.subprocess.Process, *, timeout: float) -> None:
    probe = asyncio.create_task(_probe_web(url))
    try:
        async with asyncio.timeout(timeout):
            while process.returncode is None:
                finished, _ = await asyncio.wait((probe,), timeout=0.25)
                if finished and process.returncode is None:
                    await probe
                    await _require_owned_listener(url, process)
                    return
    except TimeoutError as exc:
        raise PreflightError("Web startup timed out waiting for the App URL.") from exc
    finally:
        probe.cancel()
        await asyncio.gather(probe, return_exceptions=True)
    raise PreflightError(
        f"Web startup exited before the App URL was ready (exit {process.returncode})."
    )


async def _probe_web(url: str) -> None:
    async with httpx.AsyncClient(timeout=1, follow_redirects=False, trust_env=False) as client:
        while True:
            try:
                async with client.stream("GET", url) as response:
                    if 200 <= response.status_code < 400:
                        return
            except httpx.RequestError:
                pass
            await asyncio.sleep(0.25)


async def _require_owned_listener(url: str, process: asyncio.subprocess.Process) -> None:
    parsed = urlsplit(url)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        listing = await command(
            ("lsof", "-nP", "-a", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fp"),
            label="Identify the local Web server",
            read=True,
            timeout=5,
        )
        owners = {int(line[1:]) for line in listing.splitlines() if line.startswith(b"p")}
        if owners and all(os.getpgid(pid) == process.pid for pid in owners):
            return
    except (OSError, ValueError, PreflightError) as exc:
        raise PreflightError("Could not verify the local Web server's process group.") from exc
    raise PreflightError("The App URL is served by another process. Choose an unused local port.")
