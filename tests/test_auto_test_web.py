"""Exercise the real Story dispatch and Chromium window boundary with a fake native helper."""

import asyncio
import json
import plistlib
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from playwright.async_api import Browser, Page
from pydantic import SecretStr

from lumon.auto_test import codex_runner
from lumon.auto_test.codex_runner import (
    COMPUTER_USE_SERVER,
    AutoTestTool,
    CodexTestRunner,
    CodexTestSession,
    CommandEvidence,
    ComputerUseUnavailable,
)
from lumon.auto_test.config import (
    AutoTestSettings,
    LoginProfile,
    PlatformEnvironment,
    PlatformProfile,
    SavedLoginProfile,
    TargetSetup,
)
from lumon.auto_test.diagnostics import RunLog
from lumon.auto_test.diagnostics import TestRedactor as Redactor
from lumon.auto_test.isolation import ChromiumHost, chromium_host
from lumon.auto_test.platforms import PlatformLogin
from lumon.auto_test.story import StoryAgent
from lumon.auto_test.web_computer import WebWindow
from lumon.errors import PreflightError
from lumon.tools.codex import CodexTool
from lumon.tools.codex_rpc import CodexRpcError

_HOST = ChromiumHost("org.example.Playwright")
_URL = "https://qa.example.test"
_IMAGE = {"content": [{"type": "image", "mimeType": "image/png", "data": "YWJj"}]}
_TOOLS = ("get_app_state", "press_key", "click", "type_text", "scroll", "list_apps")


def test_bundle_is_read_from_the_playwright_executable_and_fails_closed(tmp_path: Path) -> None:
    browser = Mock(spec=Browser)
    app = tmp_path / "Chromium.app/Contents"
    executable = app / "MacOS/Chromium"
    executable.parent.mkdir(parents=True)
    executable.touch()
    browser.browser_type.executable_path = str(executable)
    info = app / "Info.plist"
    with pytest.raises(PreflightError, match="bundle"):
        chromium_host(browser)
    for invalid in (b"malformed", plistlib.dumps({}), plistlib.dumps({"CFBundleIdentifier": "*"})):
        info.write_bytes(invalid)
        with pytest.raises(PreflightError, match="bundle"):
            chromium_host(browser)
    info.write_bytes(plistlib.dumps({"CFBundleIdentifier": _HOST.value}, fmt=plistlib.FMT_BINARY))
    assert chromium_host(browser) == _HOST
    browser.browser_type.executable_path = "/usr/bin/chromium"
    with pytest.raises(PreflightError, match="macOS"):
        chromium_host(browser)


def _rpc(actions: AsyncMock, tools: tuple[str, ...] = _TOOLS) -> Mock:
    async def request(
        method: str, params: dict[str, object], *, timeout: float = 30
    ) -> dict[str, object]:
        if method == "mcpServerStatus/list":
            return {
                "data": [
                    {"name": COMPUTER_USE_SERVER, "tools": {name: {"name": name} for name in tools}}
                ]
            }
        assert method == "mcpServer/tool/call" and timeout == 90
        return await actions(params["tool"], params["arguments"])

    return Mock(request=request, start=AsyncMock(), close=AsyncMock())


class _BrowserStory:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.page = Mock(spec=Page, url=_URL, frames=[])
        self.page.is_closed.return_value = False
        self.page.evaluate = AsyncMock(return_value=True)
        self.page.bring_to_front = AsyncMock()
        self.cdp = Mock(send=AsyncMock())
        self.page.context.new_cdp_session = AsyncMock(return_value=self.cdp)
        self.actions = AsyncMock(return_value=_IMAGE)
        self.model = AsyncMock(return_value="{}")
        self.scope = CodexTestSession(CodexTool("fake"), root, computer_use=_HOST)
        self.scope.thread_id = "first"
        self.scope.rpc = _rpc(self.actions)
        self.scope.story = StoryAgent(root, "", Redactor())
        self.scope.story.thread = Mock(
            spec=CodexTestSession, commands=CommandEvidence(), turn=self.model
        )
        self.window = WebWindow(self.page, _HOST, _URL, Redactor())

    @asynccontextmanager
    async def session(
        self, *, computer_use: ChromiumHost, workspace: Path
    ) -> AsyncGenerator[CodexTestSession]:
        assert computer_use == _HOST and workspace == self.root
        yield self.scope

    def explore(self, login: PlatformLogin | None = None) -> bool:
        reply = asyncio.run(
            self.window.explore(
                Mock(spec=CodexTestRunner, session=self.session),
                self.root,
                login=login,
                log=RunLog(self.root / "run.log", str),
                prompt="QA",
                schema={},
                instructions="Explore",
            )
        )
        return reply.confirmed


async def _call(qa: AutoTestTool, name: str, **arguments: str) -> dict[str, str]:
    if name != "fill_web_login":
        name = "computer-use/" + name
        arguments.setdefault("app", _HOST.value)
    return await qa.handle({"tool": name, "arguments_json": json.dumps(arguments)})


def test_web_native_shortcuts_require_fresh_images_and_reject_other_apps(tmp_path: Path) -> None:
    worker = _BrowserStory(tmp_path)

    async def model(prompt: str, qa: AutoTestTool, *args: object, **kwargs: object) -> str:
        assert _HOST.value in prompt and "test_screen" not in prompt
        assert "list_apps" not in prompt and "fill_web_login" not in prompt
        assert "get_app_state" in (await _call(qa, "click"))["text"]
        for app in ("Chromium", "com.apple.finder", "com.apple.iphonesimulator"):
            with pytest.raises(PreflightError, match="outside"):
                await _call(qa, "get_app_state", app=app)
        worker.actions.assert_not_awaited()
        assert (await _call(qa, "get_app_state"))["type"] == "inputImage"
        for _ in range(20):
            await _call(qa, "press_key", key="CMD+A")
        return "{}"

    worker.model.side_effect = model
    assert worker.explore()
    worker.cdp.send.assert_awaited_once_with(
        "Emulation.setFocusEmulationEnabled", {"enabled": False}
    )
    assert worker.actions.await_count == 21
    worker.actions.assert_awaited_with("press_key", {"app": _HOST.value, "key": "CMD+A"})


@pytest.mark.parametrize("failure", ["disconnect", "timeout", "focus"])
def test_web_recovery_never_replays_a_click(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    worker = _BrowserStory(tmp_path)
    if failure == "focus":
        worker.page.evaluate.side_effect = [True, True, True, False, True, True, True, True]
    else:
        worker.actions.side_effect = [
            _IMAGE,
            TimeoutError() if failure == "timeout" else CodexRpcError(),
        ]
    after = AsyncMock(return_value=_IMAGE)
    monkeypatch.setattr(codex_runner, "CodexRpc", Mock(return_value=_rpc(after)))
    monkeypatch.setattr(worker.scope, "_start_thread", AsyncMock(return_value="second"))

    async def model(prompt: str, qa: AutoTestTool, *args: object, **kwargs: object) -> str:
        await _call(qa, "get_app_state")
        message = (await _call(qa, "click"))["text"]
        assert ("Action not sent" if failure == "focus" else "Do not repeat") in message
        assert "get_app_state" in (await _call(qa, "click"))["text"]
        assert not worker.scope.successful_mcp_servers
        assert (await _call(qa, "get_app_state"))["type"] == "inputImage"
        return "{}"

    worker.model.side_effect = model
    assert worker.explore()
    assert worker.page.bring_to_front.await_count == 2
    worker.page.goto.assert_not_called()
    assert worker.actions.await_count == (1 if failure == "focus" else 2)
    after.assert_awaited_once_with("get_app_state", {"app": _HOST.value})
    assert worker.scope.recovery and worker.scope.recovery.uncertain_action == (failure != "focus")


def test_web_rejects_text_only_evidence_and_closed_pages(tmp_path: Path) -> None:
    worker = _BrowserStory(tmp_path)
    worker.actions.return_value = {"content": [{"type": "text", "text": "private form values"}]}

    async def model(prompt: str, qa: AutoTestTool, *args: object, **kwargs: object) -> str:
        response = await _call(qa, "get_app_state")
        assert "private" not in response["text"]
        return "{}"

    worker.model.side_effect = model
    assert not worker.explore()
    worker.page.is_closed.return_value = True
    with pytest.raises(PreflightError, match="closed"):
        worker.explore()
    worker.model.assert_awaited_once()


def test_web_login_requires_a_local_masked_input_and_new_observation(tmp_path: Path) -> None:
    worker = _BrowserStory(tmp_path)
    account = SavedLoginProfile(username="private.user", password=SecretStr("private-password"))
    login = PlatformLogin((), {}, (("QA-1-1-1", account),), "QA-1-1-1")
    field = Mock(evaluate=AsyncMock(side_effect=[False, True]), fill=AsyncMock())
    worker.page.locator.return_value.element_handle = AsyncMock(return_value=field)

    async def model(prompt: str, qa: AutoTestTool, *args: object, **kwargs: object) -> str:
        assert "private" not in prompt
        await _call(qa, "get_app_state")
        worker.page.url = "https://other.example.test"
        with pytest.raises(PreflightError, match="origin"):
            await _call(qa, "fill_web_login", field="password")
        worker.page.url = _URL
        await _call(qa, "get_app_state")
        with pytest.raises(PreflightError, match="masked password"):
            await _call(qa, "fill_web_login", field="password")
        field.fill.assert_not_awaited()
        await _call(qa, "get_app_state")
        response = await _call(qa, "fill_web_login", field="password")
        assert "private" not in response["text"]
        assert "get_app_state" in (await _call(qa, "click"))["text"]
        return "{}"

    worker.model.side_effect = model
    assert not worker.explore(login)
    worker.page.locator.assert_called_with("input:focus")
    field.fill.assert_awaited_once_with("private-password", timeout=15000)
    assert "private" not in (tmp_path / "run.log").read_text()


def test_web_preflight_requires_keyboard_support_and_respects_inherited_denial(
    tmp_path: Path,
) -> None:
    worker = _BrowserStory(tmp_path)
    worker.scope.rpc = _rpc(worker.actions, tuple(t for t in _TOOLS if t != "press_key"))
    with pytest.raises(ComputerUseUnavailable):
        asyncio.run(worker.scope.check_computer_use())
    worker.scope.thread_id = None
    config = {"computer_use": {"macos": {"bundle_ids": {_HOST.value: "deny"}}}}
    worker.scope.rpc = Mock(
        start=AsyncMock(),
        initialize=AsyncMock(),
        request=AsyncMock(return_value={"config": config}),
    )
    with pytest.raises(PreflightError, match="not allowed"):
        asyncio.run(worker.scope.check_computer_use())


def test_web_setup_masks_custom_password_variables_and_final_png(tmp_path: Path) -> None:
    worker = _BrowserStory(tmp_path)
    login = LoginProfile(username_variable="LUMON_QA_USER", password_variable="LUMON_QA_CUSTOM")
    env = PlatformEnvironment(name="QA", kind="test", accounts=(login,))
    profile = PlatformProfile(name="QA", platform="web", repository="app", environments=(env,))
    values = {login.password_variable: "private-password"}
    redactor = Redactor.from_settings(AutoTestSettings(platforms=(profile,)), values)
    window = WebWindow(worker.page, _HOST, _URL, redactor, ("#secret",))
    field = Mock(evaluate=AsyncMock(return_value=True), fill=AsyncMock())
    worker.page.locator.return_value.element_handle = AsyncMock(return_value=field)
    step = TargetSetup(
        action="fill", selector="#secret", environment_variable=login.password_variable
    )
    asyncio.run(window.setup((step,), credentials=values))
    assert field.evaluate.await_args.args[1] == {"origin": _URL, "password": True}
    frame = Mock()
    worker.page.frames = [frame]
    worker.page.screenshot = AsyncMock(return_value=b"\x89PNG\r\n\x1a\n" + bytes(24))
    asyncio.run(window.capture_png())
    masks = worker.page.screenshot.await_args.kwargs["mask"]
    assert worker.page.locator.return_value in masks and frame.locator.return_value in masks
    assert 'input[type="password"]' in frame.locator.call_args.args[0]
    assert "private-password" not in redactor("received private-password")
