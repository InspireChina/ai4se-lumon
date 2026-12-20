"""Exercise the iOS runtime through fake simulator, host and AXe processes."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from lumon.auto_test import ios_computer, ios_recovery, runtime, service
from lumon.auto_test.codex_runner import ComputerUseRecovery
from lumon.auto_test.config import (
    AutoTestSettings,
    PlatformEnvironment,
    PlatformProfile,
    SavedLoginProfile,
    TargetSetup,
)
from lumon.auto_test.diagnostics import RunLog
from lumon.auto_test.diagnostics import TestRedactor as Redactor
from lumon.auto_test.ios_computer import IosComputerUse
from lumon.auto_test.ios_host import IosHost
from lumon.auto_test.process import CommandTimeout
from lumon.auto_test.runtime import IosBuild, IosRecording
from lumon.auto_test.runtime import TestRuntime as Runtime
from lumon.auto_test.sources import Sources
from lumon.errors import PreflightError

_PNG = b"\x89PNG\r\n\x1a\n" + bytes(8) + b"\0\0\0\1" * 2
_ORIGIN = "https://qa.example.org"
_ROLE = "QA-1-1-1"


@dataclass
class Device:
    root: Path
    worker: Runtime
    calls: list[str] = field(default_factory=list[str])
    failures: dict[str, int] = field(default_factory=dict[str, int])
    pid: int = 10
    name: str = "Lumon Auto Test"
    foreground: bool = True
    browser_fallback: bool = False

    async def command(self, argv: tuple[str, ...], **kwargs: object) -> bytes:
        if argv[0] == "open":
            assert argv == IosHost.DEVICE_HUB.open_command(self.root, "owned")
            action = "open"
        elif argv[0] == "axe":
            assert argv[-2:] == ("--udid", "owned")
            action = argv[1]
        else:
            assert argv[:2] == ("xcrun", "simctl")
            action = argv[2] if argv[2] != "io" else argv[4]
            assert action == "list" or "owned" in argv
        self.calls.append(action)
        if self.failures.get(action, 0):
            self.failures[action] -= 1
            if action in ("openurl", "screenshot", "describe-ui"):
                raise CommandTimeout("sensitive diagnostic")
            raise CommandTimeout(f"{action} timed out")
        if action == "list":
            device = dict(udid="owned", name=self.name, isAvailable=True, state="Booted")
            return json.dumps({"devices": {"ios": [device]}}).encode()
        if action == "launch":
            assert argv[3:] == ("--terminate-running-process", "owned", "qa.notes")
            self.pid += 1
            return f"qa.notes: {self.pid}".encode()
        if action == "describe-ui":
            root = dict(pid=self.pid)
            return json.dumps([root] if self.foreground else []).encode()
        if action == "screenshot":
            Path(argv[-1]).write_bytes(_PNG)
        if action == "openurl":
            self.foreground = not self.browser_fallback
            assert argv == ("xcrun", "simctl", "openurl", "owned", _ORIGIN + "/survey?id=21")
        return b""

    @asynccontextmanager
    async def video(self, *args: object) -> AsyncGenerator[None]:
        self.calls.append("video")
        yield

    @asynccontextmanager
    async def record(
        self, *, preserve: bool = False, account: str | None = None
    ) -> AsyncGenerator[IosRecording]:
        async with self.worker.record(
            "ios",
            self.root / "test.mp4",
            login_account=account,
            ios_preserve_data=preserve,
        ) as session:
            assert isinstance(session, IosRecording)
            yield session


@pytest.fixture
def device(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Device:
    env = PlatformEnvironment(
        name="DEV",
        kind="development",
        accounts=(
            SavedLoginProfile(username="manager"),
            SavedLoginProfile(username="viewer"),
        ),
    )
    profile = PlatformProfile(name="App", platform="ios", repository="notes", environments=(env,))
    settings = AutoTestSettings(
        platforms=(profile,),
        qa_origins=("https://legacy.example.org",),
        qa_environments={"development": (_ORIGIN,), "test": ("https://test.example.org",)},
    )
    worker = Runtime(
        settings,
        Mock(spec=Sources),
        tmp_path,
        AsyncExitStack(),
        redactor=Redactor(),
        log=RunLog(tmp_path / "run.log", str),
    )
    app = tmp_path / "Notes.app"
    app.mkdir()
    worker.ios_builds[None] = IosBuild(
        app,
        "qa.notes",
        "owned",
        (TargetSetup(action="wait", selector="Open test record"),),
        ("App", env),
    )
    fake = Device(tmp_path, worker)
    for adapter in (runtime, ios_computer, ios_recovery):
        monkeypatch.setattr(adapter, "command", fake.command)
    for adapter in (runtime, ios_recovery):
        monkeypatch.setattr(
            adapter, "simulator_host", AsyncMock(return_value=(IosHost.DEVICE_HUB, tmp_path))
        )
    computer = IosComputerUse(Path("axe"), "owned")
    monkeypatch.setattr(runtime, "prepare_ios_computer_use", AsyncMock(return_value=computer))
    monkeypatch.setattr(runtime, "_ios_video", fake.video)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    return fake


def test_simulated_session_cannot_seed_real_ios_case(device: Device) -> None:
    async def exercise() -> None:
        async with device.worker.record(
            "ios", device.root / "demo.mp4", login_account=_ROLE, simulated=True
        ):
            pass
        with pytest.raises(PreflightError, match="matching real"):
            async with device.record(account=_ROLE, preserve=True):
                pytest.fail("A simulation must never seed real acceptance")
        async with device.record(account=_ROLE):
            assert "uninstall" in device.calls

    asyncio.run(exercise())


def test_session_reuse_skips_setup_only_for_the_same_real_account(device: Device) -> None:
    async def exercise() -> None:
        with pytest.raises(PreflightError, match="matching real"):
            async with device.record(account=_ROLE, preserve=True):
                pytest.fail("Missing previous session")
        async with device.record(account=_ROLE) as session:
            assert session.login and session.login.setup
        async with device.record(account=_ROLE, preserve=True) as session:
            assert session.preserved
            assert session.login and not session.login.setup
            assert "uninstall" not in device.calls
        with pytest.raises(PreflightError, match="matching real"):
            async with device.record(account="QA-1-1-2", preserve=True):
                pytest.fail("Cannot share app data between roles")
        async with device.record(account=_ROLE):
            assert device.calls.count("uninstall") == device.calls.count("install") == 1

    asyncio.run(exercise())


@pytest.mark.parametrize("action", ["relaunch", "open_url"])
def test_device_operation_requires_fresh_evidence(device: Device, action: str) -> None:
    async def exercise() -> None:
        async with device.record() as session:
            assert session.link_origins == (_ORIGIN,)
            recovery = ComputerUseRecovery(AsyncMock(), None)
            tool = service.ios_device_tool(session, recovery)
            assert tool
            url = _ORIGIN + "/survey?id=21" if action == "open_url" else None
            reply = await tool.handle({"field": action, "url": url})
            assert recovery.needs_screen and "get_app_state" in reply["text"]
            assert session.app_pid == device.pid
            assert session.login_started.is_set()

    asyncio.run(exercise())
    assert "uninstall" not in device.calls and "install" not in device.calls
    assert device.calls.count("launch") == (2 if action == "relaunch" else 1)
    assert device.calls.count("openurl") == int(action == "open_url")
    assert ("describe-ui" in device.calls) == (action == "open_url")


@pytest.mark.parametrize(
    "url",
    [
        "http://qa.example.org",
        "https://legacy.example.org",
        "https://test.example.org",
        "https://qa.example.org.evil.org",
        "https://qa.example.org:8443/survey",
        "custom://qa.example.org",
        "https://user@qa.example.org",
        "https://qa.example.org\\@evil",
        _ORIGIN + "/?access_token=hidden",
        _ORIGIN + "/?to=https%3A%2F%2Fevil.org",
        _ORIGIN + "/%0A",
        _ORIGIN + "/private",
        _ORIGIN + "/?%74oken=hidden",
    ],
)
def test_invalid_link_is_never_sent(device: Device, url: str) -> None:
    async def exercise() -> None:
        async with device.record() as session:
            tool = service.ios_device_tool(session, redact=Redactor(passwords=("private",)))
            assert tool
            await tool.handle({"field": "open_url", "url": url})

    with pytest.raises(PreflightError, match="approved QA origin"):
        asyncio.run(exercise())
    assert "openurl" not in device.calls


def test_link_timeout_never_discloses_url_or_retries(device: Device) -> None:
    device.failures["openurl"] = 1

    async def exercise() -> None:
        async with device.record() as session:
            tool = service.ios_device_tool(session)
            assert tool
            await tool.handle({"field": "open_url", "url": _ORIGIN + "/survey?id=21"})

    with pytest.raises(PreflightError, match="timed out") as error:
        asyncio.run(exercise())
    assert device.calls.count("openurl") == 1
    assert "survey" not in str(error.value) and "sensitive" not in str(error.value)


@pytest.mark.parametrize("fallback", [False, True])
def test_case_link_keeps_query_local_and_rejects_browser_fallback(
    device: Device, fallback: bool
) -> None:
    device.browser_fallback = fallback

    async def exercise() -> None:
        async with device.record() as session:
            tool = service.ios_device_tool(session, test_data=_ORIGIN + "/survey?id=21")
            assert tool and "test_data" in tool.description and "id=21" not in tool.description
            await tool.handle({"field": "open_url", "url": "test_data"})

    if fallback:
        with pytest.raises(PreflightError, match="foreground"):
            asyncio.run(exercise())
    else:
        asyncio.run(exercise())
    assert device.calls.count("openurl") == 1


def test_failed_or_mixed_account_session_cannot_be_reused(device: Device) -> None:
    async def exercise() -> None:
        with pytest.raises(PreflightError, match="aborted"):
            async with device.record(account=_ROLE):
                raise PreflightError("aborted")
        with pytest.raises(PreflightError, match="matching real"):
            async with device.record(account=_ROLE, preserve=True):
                pytest.fail("Aborted session")
        async with device.record(account=_ROLE) as session:
            session.other_account_used = True
        with pytest.raises(PreflightError, match="matching real"):
            async with device.record(account=_ROLE, preserve=True):
                pytest.fail("Mixed accounts")

    asyncio.run(exercise())


def test_recovery_opens_only_the_same_device(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build = IosBuild(tmp_path / "App.app", "qa.notes", "owned-device")
    recording = IosRecording(
        build, tmp_path / "video.mp4", time.monotonic(), app_pid=17, host=IosHost.DEVICE_HUB
    )
    host = tmp_path / "DeviceHub.app"
    monkeypatch.setattr(
        ios_recovery, "simulator_host", AsyncMock(return_value=(IosHost.DEVICE_HUB, host))
    )
    inventory = {
        "devices": {
            "ios": [
                {
                    "udid": build.udid,
                    "name": "Lumon Auto Test",
                    "state": "Booted",
                    "isAvailable": True,
                }
            ]
        }
    }
    reconnect = AsyncMock(side_effect=[json.dumps(inventory).encode(), b""])
    monkeypatch.setattr(ios_recovery, "command", reconnect)
    helper = AsyncMock()
    monkeypatch.setattr(runtime, "prepare_ios_computer_use", helper)

    async def recover() -> None:
        recovery = ComputerUseRecovery(AsyncMock(), None)
        tool = service.ios_device_tool(recording, recovery)
        assert tool
        await tool.handle({"field": "reconnect"})
        assert recovery.needs_screen

    asyncio.run(recover())
    helper.assert_not_awaited()
    reconnect.assert_awaited_with(
        IosHost.DEVICE_HUB.open_command(host, build.udid), label="Reconnect Device Hub", timeout=10
    )
