"""Exercise iOS recovery through the same scoped actions used by a story turn."""

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from lumon.auto_test import codex_runner
from lumon.auto_test.codex_runner import (
    COMPUTER_USE_SERVER,
    AutoTestTool,
    CodexTestSession,
    CommandEvidence,
    ComputerUseRecovery,
)
from lumon.auto_test.diagnostics import RunLog
from lumon.auto_test.ios_host import IosHost
from lumon.auto_test.story import StoryAgent
from lumon.errors import PreflightError
from lumon.tools.codex import CodexTool
from lumon.tools.codex_rpc import CodexRpcError


def _helper(thread: str, actions: AsyncMock) -> Mock:
    async def request(
        method: str, params: dict[str, object], *, timeout: float = 30
    ) -> dict[str, object]:
        if method == "mcpServerStatus/list":
            tools = {name: {"name": name} for name in ("click", "get_app_state")}
            return {"data": [{"name": COMPUTER_USE_SERVER, "tools": tools}]}
        assert method == "mcpServer/tool/call"
        assert params["threadId"] == thread
        assert timeout == 90
        return await actions(params["tool"])

    return Mock(request=request, start=AsyncMock(), close=AsyncMock())


async def _invoke(action: AutoTestTool, name: str) -> dict[str, str]:
    return await action.handle(
        {
            "tool": f"{COMPUTER_USE_SERVER}/{name}",
            "arguments_json": json.dumps({"app": IosHost.DEVICE_HUB.value, "text": "sensitive"}),
        }
    )


@pytest.mark.parametrize("read_only", [True, False])
def test_lost_click_reconnects_without_replaying_or_accepting_stale_evidence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, read_only: bool
) -> None:
    image = {"content": [{"type": "image", "mimeType": "image/png", "data": "YWJj"}]}
    before = AsyncMock(side_effect=[image, TimeoutError()])
    after = AsyncMock(side_effect=[{"isError": True, "content": []}, image, image])
    first = _helper("first", before)
    second = _helper("second", after)
    session = CodexTestSession(CodexTool("fake"), tmp_path, computer_use=IosHost.DEVICE_HUB)
    session.rpc = first
    session.thread_id = "first"
    monkeypatch.setattr(codex_runner, "CodexRpc", Mock(return_value=second))
    monkeypatch.setattr(session, "_start_thread", AsyncMock(return_value="second"))
    reconnect = AsyncMock()
    log = RunLog(tmp_path / "run.log", str)
    recovery = ComputerUseRecovery(reconnect, read_only, log)
    session.recovery = recovery
    login = AutoTestTool("fill_ios_login", "", {}, AsyncMock(), 8)

    async def model(prompt: str, action: AutoTestTool, *args: object, **kwargs: object) -> str:
        assert kwargs["timeout"] is None
        assert (await _invoke(action, "get_app_state"))["type"] == "inputImage"
        assert session.successful_mcp_servers
        assert "Do not repeat" in (await _invoke(action, "click"))["text"]
        first.close.assert_awaited_once()
        reconnect.assert_awaited_once()
        assert recovery.needs_screen and not session.successful_mcp_servers
        assert "get_app_state" in (await _invoke(action, "click"))["text"]
        blocked = await action.handle({"tool": login.name, "arguments_json": "{}"})
        assert "get_app_state" in blocked["text"]
        await _invoke(action, "get_app_state")
        assert recovery.needs_screen
        assert (await _invoke(action, "get_app_state"))["type"] == "inputImage"
        assert not recovery.needs_screen and session.successful_mcp_servers
        if read_only:
            assert recovery.restriction("computer-use/scroll") is None
        else:
            assert "Never resubmit" in (await _invoke(action, "click"))["text"]
        return "{}"

    session.story = StoryAgent(tmp_path, "", Mock())
    session.story.thread = Mock(spec=CodexTestSession, commands=CommandEvidence(), turn=model)
    asyncio.run(session.turn("check", login, {}, instructions="", timeout=None))
    assert [call.args[0] for call in before.await_args_list] == ["get_app_state", "click"]
    assert [call.args[0] for call in after.await_args_list] == ["get_app_state", "get_app_state"]
    assert "click did not respond" in log.read() and "sensitive" not in log.read()


@pytest.mark.parametrize("failure", [TimeoutError, CodexRpcError])
def test_repeated_hangs_stop_after_two_reconnections(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, failure: type[Exception]
) -> None:
    stalled = AsyncMock(side_effect=failure)
    session = CodexTestSession(CodexTool("fake"), tmp_path, computer_use=IosHost.DEVICE_HUB)
    session.rpc = _helper("first", stalled)
    session.thread_id = "first"
    helpers = [_helper(name, stalled) for name in ("second", "third")]
    monkeypatch.setattr(codex_runner, "CodexRpc", Mock(side_effect=helpers))
    monkeypatch.setattr(session, "_start_thread", AsyncMock(side_effect=["second", "third"]))
    reconnect = AsyncMock()
    session.recovery = ComputerUseRecovery(reconnect, True, None)

    async def exercise() -> None:
        tools = await session.scoped_tools()
        observe = next(tool for tool in tools if tool.name.endswith("/get_app_state"))
        for _ in range(3):
            await observe.handle({"app": IosHost.DEVICE_HUB.value})

    with pytest.raises(PreflightError, match="two reconnections"):
        asyncio.run(exercise())
    assert stalled.await_count == 3 and reconnect.await_count == 2


def test_stopping_an_inflight_tool_never_reconnects(tmp_path: Path) -> None:
    started = asyncio.Event()

    async def hang(name: str) -> None:
        started.set()
        await asyncio.Event().wait()

    session = CodexTestSession(CodexTool("fake"), tmp_path, computer_use=IosHost.DEVICE_HUB)
    session.rpc = _helper("worker", AsyncMock(side_effect=hang))
    session.thread_id = "worker"
    reconnect = AsyncMock()
    session.recovery = ComputerUseRecovery(reconnect, True, None)

    async def stop() -> None:
        tools = await session.scoped_tools()
        task = asyncio.ensure_future(tools[0].handle({"app": IosHost.DEVICE_HUB.value}))
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(stop())
    reconnect.assert_not_awaited()
