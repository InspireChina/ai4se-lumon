"""Exercise the real Story dispatch and Chromium window boundary with a fake native helper."""

import asyncio
import json
import plistlib
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from playwright.async_api import Browser, Page, async_playwright
from playwright.async_api import Error as PlaywrightError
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
    expected = ChromiumHost(_HOST.value, str(tmp_path / "Chromium.app"))
    assert chromium_host(browser) == expected and expected.target == str(tmp_path / "Chromium.app")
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
        self.page.evaluate = AsyncMock(return_value=False)
        self.page.bring_to_front = AsyncMock()
        self.page.context.pages = [self.page]
        self.page.context.browser.contexts = [self.page.context]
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
    if name not in {"fill_web_login", "insert_web_text"}:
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
    worker.page.context.new_cdp_session.assert_not_called()
    worker.page.bring_to_front.assert_not_awaited()
    worker.page.evaluate.assert_not_awaited()
    assert worker.scope.recovery and worker.scope.recovery.reconnections == 0
    assert worker.actions.await_count == 21
    worker.actions.assert_awaited_with("press_key", {"app": _HOST.value, "key": "CMD+A"})


@pytest.mark.parametrize("failure", [CodexRpcError, TimeoutError, OSError])
def test_web_recovery_never_replays_a_click(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: type[Exception]
) -> None:
    worker = _BrowserStory(tmp_path)
    worker.actions.side_effect = [_IMAGE, failure()]
    after = AsyncMock(return_value=_IMAGE)
    monkeypatch.setattr(codex_runner, "CodexRpc", Mock(return_value=_rpc(after)))
    monkeypatch.setattr(worker.scope, "_start_thread", AsyncMock(return_value="second"))

    async def model(prompt: str, qa: AutoTestTool, *args: object, **kwargs: object) -> str:
        await _call(qa, "get_app_state")
        message = (await _call(qa, "click"))["text"]
        assert "Do not repeat" in message
        assert "get_app_state" in (await _call(qa, "click"))["text"]
        assert not worker.scope.successful_mcp_servers
        assert (await _call(qa, "get_app_state"))["type"] == "inputImage"
        return "{}"

    worker.model.side_effect = model
    assert worker.explore()
    worker.page.bring_to_front.assert_not_awaited()
    worker.page.goto.assert_not_called()
    assert worker.actions.await_count == 2
    after.assert_awaited_once_with("get_app_state", {"app": _HOST.value})
    assert worker.scope.recovery and worker.scope.recovery.uncertain_action


def test_web_selects_only_competing_live_pages_and_stops_on_popup(tmp_path: Path) -> None:
    worker = _BrowserStory(tmp_path)
    other = Mock(spec=Page)
    other.is_closed.return_value = True
    worker.page.context.browser.contexts.append(Mock(pages=[other]))

    async def observe(prompt: str, qa: AutoTestTool, *args: object, **kwargs: object) -> str:
        await _call(qa, "get_app_state")
        await _call(qa, "click")
        return "{}"

    worker.model.side_effect = observe
    assert worker.explore()
    worker.page.bring_to_front.assert_not_awaited()
    other.is_closed.return_value = False
    assert worker.explore()
    worker.page.bring_to_front.assert_awaited_once()

    async def popup(prompt: str, qa: AutoTestTool, *args: object, **kwargs: object) -> str:
        await _call(qa, "get_app_state")
        worker.page.context.pages.append(Mock(is_closed=Mock(return_value=False)))
        await _call(qa, "click")
        return "{}"

    worker.model.side_effect = popup
    with pytest.raises(PreflightError, match="Another Chromium page"):
        worker.explore()
    assert worker.actions.await_count == 5
    assert worker.scope.recovery and worker.scope.recovery.reconnections == 0


def test_web_only_screen_errors_reconnect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    worker = _BrowserStory(tmp_path)
    error = {"isError": True, "content": [{"type": "text", "text": "private"}]}
    worker.actions.side_effect = [_IMAGE, error, error]
    after = AsyncMock(return_value=_IMAGE)
    monkeypatch.setattr(codex_runner, "CodexRpc", Mock(return_value=_rpc(after)))
    monkeypatch.setattr(worker.scope, "_start_thread", AsyncMock(return_value="second"))

    async def model(prompt: str, qa: AutoTestTool, *args: object, **kwargs: object) -> str:
        await _call(qa, "get_app_state")
        recovery = worker.scope.recovery
        assert recovery
        assert "get_app_state" in (await _call(qa, "click"))["text"]
        assert recovery.needs_screen and recovery.reconnections == 0
        assert "private" not in (await _call(qa, "get_app_state"))["text"]
        assert recovery.needs_screen and not recovery.uncertain_action
        assert not worker.scope.successful_mcp_servers
        assert (await _call(qa, "get_app_state"))["type"] == "inputImage"
        return "{}"

    worker.model.side_effect = model
    assert worker.explore()
    assert worker.scope.recovery and worker.scope.recovery.reconnections == 1
    worker.page.bring_to_front.assert_not_awaited()


def test_web_reconnect_stops_if_the_page_closed_during_dispatch(tmp_path: Path) -> None:
    worker = _BrowserStory(tmp_path)

    async def disconnect(*args: object) -> None:
        worker.page.is_closed.return_value = True
        raise CodexRpcError()

    async def model(prompt: str, qa: AutoTestTool, *args: object, **kwargs: object) -> str:
        await _call(qa, "get_app_state")
        return "{}"

    worker.actions.side_effect = disconnect
    worker.model.side_effect = model
    with pytest.raises(PreflightError, match="closed"):
        worker.explore()
    worker.page.bring_to_front.assert_not_awaited()
    worker.actions.assert_awaited_once()


def test_web_does_not_send_unfiltered_native_tools_to_a_model(tmp_path: Path) -> None:
    worker = _BrowserStory(tmp_path)
    worker.scope.story = None
    with pytest.raises(PreflightError, match="story"):
        worker.explore()
    worker.actions.assert_not_awaited()


def test_web_text_limit_applies_across_screen_checks(tmp_path: Path) -> None:
    worker = _BrowserStory(tmp_path)
    worker.page.evaluate.return_value = True

    async def model(prompt: str, qa: AutoTestTool, *args: object, **kwargs: object) -> str:
        for _ in range(33):
            await _call(qa, "get_app_state")
            await _call(qa, "insert_web_text", text="測試")
        return "{}"

    worker.model.side_effect = model
    with pytest.raises(PreflightError, match="call limit"):
        worker.explore()
    assert worker.page.evaluate.await_count == 32


@pytest.mark.parametrize("verify", [False, True])
def test_web_inserts_chinese_locally_and_requires_a_fresh_screen(
    tmp_path: Path, verify: bool
) -> None:
    worker = _BrowserStory(tmp_path)
    worker.page.evaluate.return_value = True
    text = "【活動通知】明天 10:00 見！📣"

    async def model(prompt: str, qa: AutoTestTool, *args: object, **kwargs: object) -> str:
        assert "insert_web_text" in prompt and "non-ASCII" in prompt
        assert "get_app_state" in (await _call(qa, "insert_web_text", text=text))["text"]
        worker.page.evaluate.assert_not_awaited()
        await _call(qa, "get_app_state")
        await _call(qa, "click")
        reply = await _call(qa, "insert_web_text", text=text)
        assert "get_app_state" in reply["text"] and text not in reply["text"]
        assert "get_app_state" in (await _call(qa, "click"))["text"]
        if verify:
            assert (await _call(qa, "get_app_state"))["type"] == "inputImage"
        return "{}"

    worker.model.side_effect = model
    assert worker.explore() == verify
    worker.page.evaluate.assert_awaited_once()
    assert worker.page.evaluate.await_args.args[1] == {"origin": _URL, "text": text}
    assert text not in (tmp_path / "run.log").read_text()
    assert [call.args[0] for call in worker.actions.await_args_list] == (
        ["get_app_state", "click"] + (["get_app_state"] if verify else [])
    )


def test_web_text_rejects_secrets_and_invalid_targets_without_echo(tmp_path: Path) -> None:
    worker = _BrowserStory(tmp_path)
    worker.window = WebWindow(worker.page, _HOST, _URL, Redactor(passwords=("private-other",)))
    account = SavedLoginProfile(username="private.user", password=SecretStr("private-password"))
    login = PlatformLogin((), {}, (("QA-1-1-1", account),), "QA-1-1-1")

    async def model(prompt: str, qa: AutoTestTool, *args: object, **kwargs: object) -> str:
        assert "private" not in prompt and "fill_web_login" in prompt
        await _call(qa, "get_app_state")
        for text in (
            "",
            "字" * 2001,
            "private.user",
            "活動private-password",
            "private-other",
            "{{QA-1-1-1.password}}",
            "token=private-token",
        ):
            with pytest.raises(PreflightError) as caught:
                await _call(qa, "insert_web_text", text=text)
            assert "private" not in str(caught.value)
        with pytest.raises(PreflightError, match="Invalid"):
            await _call(qa, "insert_web_text", text="通知", selector="#other")
        worker.page.url = "https://other.example.test"
        with pytest.raises(PreflightError, match="origin"):
            await _call(qa, "insert_web_text", text="通知")
        worker.page.evaluate.assert_not_awaited()
        worker.page.url = _URL
        await _call(qa, "get_app_state")
        with pytest.raises(PreflightError, match="non-password"):
            await _call(qa, "insert_web_text", text="通知")
        await _call(qa, "get_app_state")
        worker.page.evaluate.side_effect = PlaywrightError("private error")
        with pytest.raises(PreflightError, match="Could not enter") as caught:
            await _call(qa, "insert_web_text", text="通知")
        assert "private" not in str(caught.value)
        return "{}"

    worker.model.side_effect = model
    assert not worker.explore(login)
    assert "private" not in (tmp_path / "run.log").read_text()


def test_web_text_without_endpoint_is_limited_to_blank_pages(tmp_path: Path) -> None:
    worker = _BrowserStory(tmp_path)
    worker.window = WebWindow(worker.page, _HOST, "", Redactor())
    worker.page.evaluate.return_value = True

    async def model(prompt: str, qa: AutoTestTool, *args: object, **kwargs: object) -> str:
        for url in (_URL, "data:text/html,<input>"):
            worker.page.url = url
            await _call(qa, "get_app_state")
            with pytest.raises(PreflightError, match="origin"):
                await _call(qa, "insert_web_text", text="通知")
        worker.page.url = "about:blank"
        await _call(qa, "get_app_state")
        await _call(qa, "insert_web_text", text="通知")
        return "{}"

    worker.model.side_effect = model
    assert not worker.explore()
    worker.page.evaluate.assert_awaited_once()
    assert worker.page.evaluate.await_args.args[1]["origin"] == "null"


def test_web_text_in_chromium_edits_only_the_focused_field(tmp_path: Path) -> None:
    worker = _BrowserStory(tmp_path)
    text = "【活動通知】明天見！"

    async def model(prompt: str, qa: AutoTestTool, *args: object, **kwargs: object) -> str:
        page = worker.window.page
        for selector in ("#plain", "textarea", "div"):
            await page.locator(selector).click()
            await _call(qa, "get_app_state")
            await _call(qa, "insert_web_text", text=text)
        assert await page.locator("#plain").input_value() == text
        assert await page.locator("textarea").input_value() == text
        assert await page.locator("div").inner_text() == text
        for selector in ("[type=password]", "[readonly]", "[data-lumon-login]", "button"):
            await page.locator(selector).click()
            await _call(qa, "get_app_state")
            with pytest.raises(PreflightError, match="non-password"):
                await _call(qa, "insert_web_text", text=text)
        assert await page.locator("[type=password]").input_value() == ""
        return "{}"

    async def exercise() -> None:
        async with async_playwright() as playwright:
            try:
                browser = await playwright.chromium.launch(timeout=10000)
            except PlaywrightError as exc:
                if "bootstrap_check_in" in str(exc) or "Executable doesn't exist" in str(exc):
                    pytest.skip("Local Chromium is unavailable or sandboxed.")
                raise
            async with browser:
                page = await browser.new_page()
                await page.set_content(
                    '<input id="plain"><textarea></textarea><div contenteditable></div>'
                    '<input type="password"><input readonly><input data-lumon-login>'
                    "<button>Go</button>"
                )
                worker.window = WebWindow(page, _HOST, "", Redactor())
                worker.model.side_effect = model
                await worker.window.explore(
                    Mock(spec=CodexTestRunner, session=worker.session),
                    tmp_path,
                    login=None,
                    log=None,
                    prompt="QA",
                    schema={},
                    instructions="Explore",
                )

    asyncio.run(exercise())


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
    worker.page.bring_to_front.assert_not_awaited()
    worker.page.evaluate.assert_not_awaited()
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


def test_web_app_path_isolation_elicitation_and_screen_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    app_path = str(tmp_path / "Chromium.app")
    host = ChromiumHost(_HOST.value, app_path)
    worker = _BrowserStory(tmp_path)
    worker.window = WebWindow(worker.page, host, _URL, Redactor())
    worker.scope.computer_use = host
    worker.scope.rpc = _rpc(worker.actions)

    async def model(prompt: str, qa: AutoTestTool, *args: object, **kwargs: object) -> str:
        assert json.dumps(app_path) in prompt
        with pytest.raises(PreflightError, match="outside"):
            await qa.handle(
                {
                    "tool": "computer-use/get_app_state",
                    "arguments_json": json.dumps({"app": _HOST.value}),
                }
            )
        response = await qa.handle(
            {
                "tool": "computer-use/get_app_state",
                "arguments_json": json.dumps({"app": app_path}),
            }
        )
        assert response["type"] == "inputImage"
        return "{}"

    worker.model.side_effect = model

    @asynccontextmanager
    async def session(
        *, computer_use: ChromiumHost, workspace: Path
    ) -> AsyncGenerator[CodexTestSession]:
        assert computer_use == host and workspace == tmp_path
        yield worker.scope

    reply = asyncio.run(
        worker.window.explore(
            Mock(spec=CodexTestRunner, session=session),
            tmp_path,
            login=None,
            log=RunLog(tmp_path / "run.log", str),
            prompt="QA",
            schema={},
            instructions="Explore",
        )
    )
    assert reply.confirmed

    home = tmp_path / "home"
    native_root = home / ".codex" / COMPUTER_USE_SERVER
    native = native_root / (
        "Codex Computer Use.app/Contents/SharedSupport/SkyComputerUseClient.app/"
        "Contents/MacOS/SkyComputerUseClient"
    )
    native.parent.mkdir(parents=True)
    native.touch(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    cli = tmp_path / "fake-codex"
    cli.write_text(
        f"#!{sys.executable}\n"
        """import json, sys

responses = []
thread_id = "thread-1"
for line in sys.stdin:
    msg = json.loads(line)
    mid = msg.get("id")
    method = msg.get("method")
    if method is None:
        responses.append(msg)
        continue
    if method == "initialize":
        print(json.dumps({"id": mid, "result": {}}), flush=True)
    elif method == "config/read":
        cfg = {"features": {"computer_use": True}}
        print(json.dumps({"id": mid, "result": {"config": cfg}}), flush=True)
    elif method == "thread/start":
        assert msg["params"]["approvalPolicy"] == {
            "granular": {"mcp_elicitations": True, "rules": False, "sandbox_approval": False}
        }
        print(json.dumps({"id": mid, "result": {"thread": {"id": thread_id}}}), flush=True)
    elif method == "mcpServerStatus/list":
        names = ("get_app_state", "press_key", "click", "type_text", "scroll")
        tools = {n: {"name": n} for n in names}
        data = [{"name": "computer-use", "tools": tools}]
        print(json.dumps({"id": mid, "result": {"data": data}}), flush=True)
    elif method == "mcpServer/tool/call":
        assert msg["params"]["arguments"] == {"app": """
        + json.dumps(app_path)
        + """}
        reqs = (
            (1, "thread-1", "computer-use"),
            (2, "other-thread", "computer-use"),
            (3, "thread-1", "other-server"),
        )
        schema = {"type": "object", "properties": {}}
        for rid, tid, srv in reqs:
            params = {
                "threadId": tid,
                "serverName": srv,
                "environmentId": None,
                "mode": "form",
                "requestedSchema": schema,
            }
            payload = {"id": rid, "method": "mcpServer/elicitation/request", "params": params}
            print(json.dumps(payload), flush=True)
        while len(responses) < 3:
            responses.append(json.loads(sys.stdin.readline()))
        assert [r["result"]["action"] for r in responses] == ["accept", "decline", "decline"]
        img = {"content": [{"type": "image", "mimeType": "image/png", "data": "YWJj"}]}
        print(json.dumps({"id": mid, "result": img}), flush=True)
""",
    )
    cli.chmod(0o700)
    runner = CodexTestRunner(CodexTool(str(cli)))
    monkeypatch.setattr(runner, "_workspace_mcp_configs", AsyncMock(return_value={}))
    asyncio.run(runner.require_computer_use(tmp_path, host))

    bad = tmp_path / "bad-codex"
    bad.write_text(
        cli.read_text().replace(
            '{"content": [{"type": "image", "mimeType": "image/png", "data": "YWJj"}]}',
            '{"isError": True, "content": [{"type": "text", "text": "denied"}]}',
        )
    )
    bad.chmod(0o700)
    bad_runner = CodexTestRunner(CodexTool(str(bad)))
    monkeypatch.setattr(bad_runner, "_workspace_mcp_configs", AsyncMock(return_value={}))
    with pytest.raises(PreflightError, match="Screen Recording"):
        asyncio.run(bad_runner.require_computer_use(tmp_path, host))
