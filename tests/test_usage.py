"""Exercise offline CLI and app-server accounting through the Dashboard API."""

from __future__ import annotations

import asyncio
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from lumon.agents.agent.config import AgentConfig, AgentConfigStore
from lumon.agents.agent.runner import CodexAgentRunner
from lumon.dashboard.routes import create_app
from lumon.dashboard.service import DashboardService
from lumon.flows.catalog import FlowCatalog
from lumon.flows.service import FlowService
from lumon.skills.installer import SkillInstaller
from lumon.tools.codex import CodexTool
from lumon.tools.codex_rpc import CodexRpc
from lumon.tools.codex_usage import RpcUsage, cli_usage
from lumon.tools.storage import connect_sqlite
from lumon.usage import Tokens, UsagePage, record_usage, start_turn, usage_page
from lumon.workspace.initializer import WorkspaceInitializer
from lumon.workspace.model import InitRequest
from lumon.workspace.registry import WorkspaceRegistry
from lumon.workspace.settings import WorkspaceSettingsStore


def _binary(root: Path, script: str) -> str:
    path = root / "offline-fixture"
    path.write_text(f"#!{sys.executable}\nimport json,sys\n{script}")
    path.chmod(0o700)
    return str(path)


def _window() -> tuple[datetime, datetime]:
    now = datetime.now(UTC)
    return now - timedelta(hours=1), now + timedelta(hours=1)


def test_flow_usage_through_http_and_workspace_isolation(tmp_path: Path) -> None:
    root = tmp_path / "state"
    registry = WorkspaceRegistry(root)
    workspace = tmp_path / "workspace"
    WorkspaceInitializer(
        skill_installer=SkillInstaller(tmp_path / "skills"),
        registry=registry,
        settings_store=WorkspaceSettingsStore(root),
    ).initialize(InitRequest(workspace, name="Reports"))
    key = registry.list()[0].workspace_id
    store = AgentConfigStore(root)
    store.save(
        AgentConfig(
            enabled=True,
            feishu_app_id="fixture",
            feishu_app_secret="hidden",
            agent_model="gpt-6.1-terra",
            agent_reasoning_effort="xhigh",
        )
    )
    cli = _binary(
        tmp_path,
        """
sys.stdin.read()
print(json.dumps({"type":"turn.started"}))
print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"private text"}}))
print(json.dumps({"type":"turn.completed","usage":{"input_tokens":100000,
  "cached_input_tokens":80000,"output_tokens":10000,"reasoning_output_tokens":1200}}))
""",
    )
    runner = CodexAgentRunner(tool=CodexTool(binary=cli, model="gpt-6.1-terra"))
    FlowCatalog(workspace).create(
        '---\nid = "review"\nname = "Review"\nenabled = true\n'
        'brief = "Test review."\n---\n\n# Review\n'
    )
    client = TestClient(create_app(DashboardService(state_root=root)))
    start, end = _window()
    query = {"start": start.isoformat(), "end": end.isoformat()}
    assert client.get("/api/usage", params=query).json()["records"] == []
    assert not (root / "usage.sqlite3").exists()
    result = asyncio.run(FlowService(registry, store, runner).run(key, "review"))
    assert result.status == "succeeded"
    _sample(root, uuid4(), "removed")
    response = client.get("/api/usage", params=query)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert "private text" not in response.text and "hidden" not in response.text
    assert b"private text" not in (root / "usage.sqlite3").read_bytes()
    page = UsagePage.model_validate(response.json())
    assert page.workspaces == {key: "Reports"}
    (record,) = page.records
    assert record.feature == "workflow" and record.flow_id == "review"
    assert record.workspace_id == key and record.effort == "xhigh"
    (turn,) = record.turns
    assert turn.tokens == Tokens(input=100000, cached=80000, output=10000, reasoning=1200)
    assert turn.usd == 0.074 and turn.credits == 1.85
    assert (
        client.get("/api/usage", params=query | {"workspace_id": str(uuid4())}).status_code == 404
    )
    assert client.get("/api/usage", params=query | {"end": query["start"]}).status_code == 422
    assert client.get("/api/usage", params=query | {"start": "2025-01-01"}).status_code == 422


def test_rpc_resumed_conversation_replayed_totals_and_subsequent_turn(tmp_path: Path) -> None:
    key = uuid4()
    cli = _binary(
        tmp_path,
        """
def counts(size):
    return dict(inputTokens=size,cachedInputTokens=size//2,outputTokens=size//4,
                reasoningOutputTokens=0,totalTokens=size+size//4)
for line in sys.stdin:
    req=json.loads(line)
    turn=str(req["id"])
    reply = json.dumps({"id":req["id"],"result":{"turn":{"id":turn}}})
    if turn!="1": print(reply,flush=True)
    replay = [("other",4000),("thread",1040),("thread",1040),("thread",1080)]
    for thread,n in replay if turn=="1" else [("thread",1100)]:
        print(json.dumps(dict(method="thread/tokenUsage/updated",params=dict(threadId=thread,
              turnId=turn,tokenUsage=dict(total=counts(n),last=counts(40))))),flush=True)
    if turn=="1": print(reply,flush=True)
    print(json.dumps({"method":"turn/completed","params":{"threadId":"thread",
                       "turn":{"id":turn}}}),flush=True)
""",
    )

    async def execute() -> None:
        rpc = CodexRpc()
        await rpc.start(cli, tmp_path, None)
        try:
            for _ in range(2):
                await rpc.request("turn/start", {"threadId": "thread"})
                async with asyncio.timeout(2):
                    while (await rpc.notifications.get()).get("method") != "turn/completed":
                        pass
        finally:
            await rpc.close()

    with record_usage(
        tmp_path, key, "agent", model="unknown", effort="medium", run_id="run-1"
    ) as run:
        asyncio.run(execute())
        run.status = "succeeded"
        run.flow_id = "review"
    (record,) = usage_page(tmp_path, {key: "A"}, *_window()).records
    assert record.flow_id == "review" and record.run_id == "run-1"
    first, second = record.turns
    assert first.tokens == Tokens(input=80, cached=40, output=20, reasoning=0)
    assert second.tokens == Tokens(input=20, cached=10, output=5, reasoning=0)
    assert first.usd is None and first.credits is None


def _sample(root: Path, key: UUID, identifier: str) -> None:
    with record_usage(root, key, "auto-scan", model="gpt-6-luna", effort="high", run_id=identifier):
        turn = start_turn()
        assert turn
        cli_usage(turn, "turn.failed", {"usage": {"input_tokens": 100, "output_tokens": 60}})


def test_usage_pagination_and_failed_runs(tmp_path: Path) -> None:
    key = uuid4()
    for identifier in ("one", "two", "three"):
        _sample(tmp_path, key, identifier)
    start, end = _window()
    first = usage_page(tmp_path, {key: "A"}, start, end, limit=2)
    assert first.before and [r.run_id for r in first.records] == ["three", "two"]
    _sample(tmp_path, key, "newer")
    second = usage_page(tmp_path, {key: "A"}, start, end, first.before, limit=2)
    assert second.before is None and [r.run_id for r in second.records] == ["one"]
    assert second.records[0].status == "failed"
    assert not usage_page(tmp_path, {key: "A"}, end, end + timedelta(days=1)).records


def test_bad_or_missing_counters_do_not_become_zero_cost(tmp_path: Path) -> None:
    key = uuid4()
    with (
        pytest.raises(asyncio.CancelledError),
        record_usage(
            tmp_path, key, "auto-test", model="gpt-6.1-terra", effort="high", issue_key="DEMO-42"
        ),
    ):
        first = start_turn()
        assert first
        cli_usage(first, "turn.completed", {"usage": {"input_tokens": True, "output_tokens": 42}})
        stream = RpcUsage()
        stream.start("test")
        stream.bind({"id": "one"})
        stream.observe(
            {
                "method": "thread/tokenUsage/updated",
                "params": {
                    "threadId": "test",
                    "turnId": "one",
                    "tokenUsage": {"total": {"inputTokens": 100}},
                },
            }
        )
        raise asyncio.CancelledError()
    (record,) = usage_page(tmp_path, {key: "A"}, *_window()).records
    assert record.status == "cancelled" and record.issue_key == "DEMO-42"
    assert len(record.turns) == 2
    assert all(turn.tokens is None and turn.usd is None for turn in record.turns)
    assert start_turn() is None


def test_tool_time_excludes_overlapping_calls_and_unwritable_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = uuid4()
    with record_usage(tmp_path, key, "auto-delivery", model="gpt-6-luna", effort="high"):
        turn = start_turn()
        assert turn
        turn.started = 10
        ticks = iter([11.0, 15.0, 19.0])
        with monkeypatch.context() as patch:
            patch.setattr("lumon.usage.time.monotonic", lambda: next(ticks))
            for event, item in (
                ("started", "a"),
                ("started", "b"),
                ("completed", "a"),
                ("completed", "b"),
            ):
                cli_usage(
                    turn, f"item.{event}", {"item": {"id": item, "type": "command_execution"}}
                )
            cli_usage(turn, "turn.completed", {"usage": {"input_tokens": 2, "output_tokens": 1}})
    (record,) = usage_page(tmp_path, {key: "A"}, *_window()).records
    assert record.turns[0].active_ms == 5000
    _sample(tmp_path / "usage.sqlite3", key, "cannot-write")


def test_concurrent_usage_writers_and_read_only_wal(tmp_path: Path) -> None:
    workspace_id = uuid4()

    def finish(index: int) -> None:
        _sample(tmp_path, workspace_id, str(index))

    with ThreadPoolExecutor(max_workers=12) as pool:
        list(pool.map(finish, range(60)))
    page = usage_page(tmp_path, {workspace_id: "local"}, *_window())
    assert {r.run_id for r in page.records} == {str(i) for i in range(60)}
    with closing(connect_sqlite(tmp_path / "usage.sqlite3", readonly=True)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert db.execute("PRAGMA busy_timeout").fetchone() == (5000,)
        assert db.execute("PRAGMA query_only").fetchone() == (1,)
