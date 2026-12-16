"""Exercise the iOS runtime through fake simulator, host and AXe processes."""

from __future__ import annotations

import asyncio
import json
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
from lumon.auto_test.ios_preview import IosPreview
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
        if action == "get_app_container":
            return str(self.root).encode()
        if action == "describe-ui":
            frame = {"width": 32, "height": 32}
            root = dict(pid=self.pid, frame=frame, AXLabel="Open test record")
            return json.dumps([root] if self.foreground else []).encode()
        if action == "screenshot":
            Path(argv[-1]).write_bytes(_PNG)
        if action == "tap":
            assert "Open test record" in argv
            (self.root / "Documents/lumon-events").write_text("read\n")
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
        self, *, preview: bool = False, preserve: bool = False, account: str | None = None
    ) -> AsyncGenerator[IosRecording]:
        mock = IosPreview(self.root / "bundle", "{}", False) if preview else None
        async with self.worker.record(
            "ios",
            self.root / "test.mp4",
            login_account=account,
            mock=mock,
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
    (tmp_path / "bundle").write_bytes(b"offline")
    (tmp_path / "Documents").mkdir()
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
    computer = IosComputerUse(tmp_path, Path("axe"), "owned")
    monkeypatch.setattr(runtime, "prepare_ios_computer_use", AsyncMock(return_value=computer))
    monkeypatch.setattr(runtime, "_ios_video", fake.video)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    return fake


@pytest.mark.parametrize(
    ("action", "failures", "boots"),
    [
        ("screenshot", 1, 0),
        ("describe-ui", 1, 0),
        ("screenshot", 2, 1),
    ],
)
def test_offline_recovery_verifies_fresh_pid_before_recording(
    device: Device, action: str, failures: int, boots: int
) -> None:
    device.failures[action] = failures

    async def exercise() -> None:
        async with device.record(preview=True) as session:
            assert session.preview and session.preview_documents
            assert service.ios_device_tool(session) is None
            screen, frame = session.preview
            assert screen.app_pid == session.app_pid == device.pid and frame == _PNG
            assert device.calls[-3:] == ["screenshot", "video", "get_app_container"]
            tool = screen.preview_tool(session.preview_documents)
            reply = await tool.handle({"action": "tap", "label": "Open test record"})
            assert reply["type"] == "inputImage"
        with pytest.raises(PreflightError, match="matching real"):
            async with device.record(preserve=True):
                pytest.fail("A preview cannot persist into real tests")

    asyncio.run(exercise())
    assert device.calls.count("shutdown") == device.calls.count("bootstatus") == boots
    assert device.calls.count("install") == device.calls.count("tap") == 1
    assert device.worker.log and "timed out" in device.worker.log.read()
    assert "sensitive" not in device.worker.log.read()


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        ("hang", "timed out"),
        ("shared", "owned"),
        ("probe", "CoreSimulator"),
        ("launch", "launch timed out"),
        ("boot", "bootstatus timed out"),
    ],
)
def test_preview_stops_before_input_with_device_cause(
    device: Device, failure: str, reason: str
) -> None:
    device.failures["screenshot"] = 10
    if failure == "shared":
        device.name = "Personal phone"
    if failure == "probe":
        device.failures["list"] = 10
    if failure == "launch":
        device.failures["launch"] = 1
    if failure == "boot":
        device.failures["bootstatus"] = 1

    async def exercise() -> None:
        async with device.record(preview=True):
            pytest.fail("No usable initial frame")

    with pytest.raises(PreflightError, match=reason):
        asyncio.run(exercise())
    assert "video" not in device.calls and "tap" not in device.calls
    assert device.calls.count("shutdown") == int(failure in ("hang", "boot"))
    assert device.calls.count("screenshot") <= 4
    if failure == "probe":
        assert device.calls.count("list") == 2


@pytest.mark.parametrize("action", ["tap", "screenshot"])
def test_uncertain_action_is_not_replayed_or_hidden_by_api_verification(
    device: Device, action: str
) -> None:
    async def exercise() -> None:
        async with device.record(preview=True) as session:
            assert session.preview and session.preview_documents
            device.failures[action] = 2
            tool = session.preview[0].preview_tool(session.preview_documents)
            await tool.handle({"action": "tap", "label": "Open test record"})

    with pytest.raises(PreflightError, match="timed out"):
        asyncio.run(exercise())
    assert "shutdown" not in device.calls and device.calls.count("tap") == 1


def test_session_reuse_skips_setup_only_for_the_same_real_account(device: Device) -> None:
    async def exercise() -> None:
        with pytest.raises(PreflightError, match="matching real"):
            async with device.record(account=_ROLE, preserve=True):
                pytest.fail("Missing previous session")
        async with device.record(account=_ROLE):
            assert device.calls.count("describe-ui") == 1
        async with device.record(account=_ROLE, preserve=True) as session:
            assert session.preserved
            assert device.calls.count("describe-ui") == 1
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


def test_no_tap_is_reported_before_api_verification(device: Device) -> None:
    async def exercise() -> None:
        async with device.record(preview=True) as session:
            assert session.preview and session.preview_documents
            tool = session.preview[0].preview_tool(session.preview_documents)
            await tool.handle({"action": "observe"})

    with pytest.raises(PreflightError, match="Open test record"):
        asyncio.run(exercise())


def test_wrong_foreground_never_receives_preview_input(device: Device) -> None:
    async def exercise() -> None:
        async with device.record(preview=True) as session:
            assert session.preview and session.preview_documents
            device.foreground = False
            tool = session.preview[0].preview_tool(session.preview_documents)
            await tool.handle({"action": "input", "text": "private"})

    with pytest.raises(PreflightError, match="foreground"):
        asyncio.run(exercise())
    assert not (device.root / "Documents/lumon-input").exists()
    assert "shutdown" not in device.calls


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
