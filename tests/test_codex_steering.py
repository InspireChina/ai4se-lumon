"""Hermetic native protocol tests: no accounts, model calls, Git pushes or Feishu."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import cast

import pytest

from lumon.agents.agent.steering_policy import steering_policy
from lumon.tools.codex import CodexErrorCode, CodexRequest, CodexTool
from lumon.tools.codex_app_server import execute_steerable
from lumon.tools.steering import SteeringControl, SteeringInput, SteeringPolicy

_SERVER = r"""
import json, os, subprocess, sys
from pathlib import Path
root = Path(os.environ['TEST_ROOT'])
mode = os.environ.get('TEST_MODE', 'steer')
turn = 0
thread_id = 'thread-1'
child = None
def send(data):
    print(json.dumps(data), flush=True)
def reply(req, result):
    send({'id': req['id'], 'result': result})
def done(status='completed'):
    send({'method': 'turn/completed', 'params': {
        'threadId': thread_id, 'turn': {'id': 'turn-'+str(turn), 'status': status}}})
def finish(text):
    send({'method': 'item/completed', 'params': {'threadId':thread_id,
        'turnId': 'turn-'+str(turn), 'item': {
        'type':'agentMessage', 'id':'answer', 'text':text, 'phase':'final_answer'}}})
    done()
for line in sys.stdin:
    req = json.loads(line)
    with (root/'requests').open('a') as f:
        f.write(json.dumps(req)+'\n')
    method = req['method']
    if method == 'initialized': continue
    if mode == 'invalid':
        print('private token=do-not-expose', flush=True)
        sys.exit(1)
    if method == 'initialize': reply(req, {})
    elif method == 'thread/resume' and mode.startswith('busy'):
        send({'id':req['id'],'error':{'code':-32600,
            'message':'thread previous-session already has an active writer'}})
    elif method == 'thread/resume' and mode == 'resume_error':
        send({'id':req['id'],'error':{'code':-32600,'message':'token=do-not-expose'}})
    elif method == 'thread/resume' and mode in ('missing', 'wrong_thread', 'wrong_code'):
        missing = 'other-session' if mode == 'wrong_thread' else req['params']['threadId']
        code = -32603 if mode == 'wrong_code' else -32600
        send({'id':req['id'],'error':{'code':code,
            'message':'no rollout found for thread id '+missing}})
    elif method == 'thread/fork':
        if mode == 'busy_fork_failed':
            send({'id':req['id'],'error':{'code':-32603,'message':'token=do-not-expose'}})
        else:
            thread_id = 'forked-thread'
            reply(req, {'thread': {'id':thread_id, 'forkedFromId':'previous-session'}})
    elif method in ('thread/start', 'thread/resume'):
        reply(req, {'thread': {'id':'thread-1'}})
    elif method == 'turn/start' and mode == 'turn_error':
        send({'id':req['id'],'error':{'code':-32600,
            'message':'no rollout found for thread id previous-session'}})
    elif method == 'turn/start':
        turn += 1
        if mode == 'items':
            for payload in json.loads((root/'items').read_text()):
                send({'method':'item/completed','params':{
                    'threadId':thread_id, 'turnId':'turn-'+str(turn), **payload}})
            done()
            reply(req, {'turn': {'id':'turn-'+str(turn)}})
            continue
        if mode == 'early':
            finish('early answer')
            reply(req, {'turn': {'id':'turn-'+str(turn)}})
            continue
        if mode == 'unrelated':
            send({'method':'turn/completed','params':{'threadId':'thread-1',
                'turn':{'id':'other-turn','status':'failed'}}})
        reply(req, {'turn': {'id':'turn-'+str(turn)}})
        if mode == 'eof': sys.exit(0)
        if turn > 1 or mode in ('immediate','unrelated','busy'): finish('updated answer')
        else:
            if mode in ('child', 'ignore_interrupt'):
                send({'method':'item/completed','params':{'threadId':thread_id,
                    'turnId':'turn-1','item':{'type':'agentMessage', 'delivery':'async',
                    'phase':'final_answer','questions':[{'title':'Stale question?'}]}}})
                child = subprocess.Popen([sys.executable, '-c',
                    "import time; from pathlib import Path; time.sleep(2); "
                    + "Path("+repr(str(root/'would-push'))+").write_text('stale push')"])
                (root/'child-pid').write_text(str(child.pid))
            send({'method':'item/started','params':{'threadId':'thread-1',
                'turnId':'turn-1','item':{'type':'commandExecution','id':'cmd-1',
                'command':'prepare then publish'}}})
    elif method == 'turn/steer':
        if mode == 'rpc_error':
            send({'id':req['id'],'error':{'code':-32601,'message':'token=do-not-expose'}})
        elif mode == 'stale':
            send({'id':req['id'],'error':{'code':-32600,'message':'turn ended'}})
            finish('first answer')
        elif mode == 'wrong_turn': reply(req, {'turnId':'other-turn'})
        else:
            reply(req, {'turnId':'turn-'+str(turn)})
            finish('updated answer')
    elif method == 'turn/interrupt':
        if mode == 'ignore_interrupt':
            reply(req, {})
            continue
        if child is not None:
            child.kill()
            child.wait()
        reply(req, {})
        done('interrupted')
"""


def fake_tool(tmp_path: Path, mode: str = "steer", timeout: float = 5) -> CodexTool:
    script = tmp_path / "fake-codex"
    script.write_text(f"#!{sys.executable}\n" + _SERVER, encoding="utf-8")
    script.chmod(0o700)
    return CodexTool(
        binary=str(script),
        timeout_seconds=timeout,
        environment={
            "TEST_ROOT": str(tmp_path),
            "TEST_MODE": mode,
        },
    )


def requests(tmp_path: Path) -> list[dict[str, object]]:
    return [
        cast(dict[str, object], json.loads(line))
        for line in (tmp_path / "requests").read_text().splitlines()
    ]


@pytest.mark.parametrize("session", [None, "previous-session"])
def test_steerable_execution_applies_workspace_skill_overrides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session: str | None
) -> None:
    from collections.abc import Mapping, Sequence

    from lumon.tools import codex_app_server
    from lumon.tools.codex_rpc import CodexRpc

    async def skill_config(*_args: object) -> tuple[str, ...]:
        return ('skills.config=[{path="/skill/SKILL.md",enabled=false}]',)

    original_start = CodexRpc.start
    started_with: list[tuple[str, ...]] = []

    async def capture_start(
        self: CodexRpc,
        binary: str,
        workspace: Path,
        environment: Mapping[str, str] | None,
        *,
        config: Sequence[str] = (),
    ) -> None:
        started_with.append(tuple(config))
        await original_start(self, binary, workspace, environment, config=config)

    monkeypatch.setattr(codex_app_server, "workspace_skill_config", skill_config)
    monkeypatch.setattr(CodexRpc, "start", capture_start)
    result = asyncio.run(
        execute_steerable(
            fake_tool(tmp_path, "immediate"),
            CodexRequest(tmp_path, "test", session),
            SteeringControl(),
        )
    )
    assert result.status == "succeeded"
    assert started_with == [('skills.config=[{path="/skill/SKILL.md",enabled=false}]',)]
    calls = requests(tmp_path)
    assert any(call["method"] == ("thread/resume" if session else "thread/start") for call in calls)


def test_steerable_execution_does_not_start_if_skill_settings_fail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lumon.errors import AgentRuntimeError
    from lumon.tools import codex_app_server

    async def failing_config(*_args: object) -> tuple[str, ...]:
        raise AgentRuntimeError("private provider data")

    monkeypatch.setattr(codex_app_server, "workspace_skill_config", failing_config)
    result = asyncio.run(
        execute_steerable(
            fake_tool(tmp_path, "immediate"), CodexRequest(tmp_path, "test"), SteeringControl()
        )
    )
    assert result.status == "failed"
    assert result.failure_diagnostic == "Unable to apply Workspace Skill settings."
    assert not (tmp_path / "requests").exists()


@pytest.mark.parametrize("policy", [None, "pause"])
def test_busy_conversation_forks_history_before_the_first_turn(
    tmp_path: Path, policy: SteeringPolicy | None
) -> None:
    tool = fake_tool(tmp_path, "busy")
    tool.model = "fixture-model"
    tool.reasoning_effort = "high"
    result = asyncio.run(
        execute_steerable(
            tool,
            CodexRequest(tmp_path, "inspect", resume_session_id="previous-session"),
            SteeringControl(policy=policy),
        )
    )
    assert result.status == "succeeded"
    assert result.agent_session_id == "forked-thread"
    assert result.final_text == "updated answer"
    calls = requests(tmp_path)
    methods = [item["method"] for item in calls]
    assert methods == ["initialize", "initialized", "thread/resume", "thread/fork", "turn/start"]
    expected = {
        "threadId": "previous-session",
        "excludeTurns": True,
        "cwd": str(tmp_path),
        "approvalPolicy": "never",
        "model": "fixture-model",
    }
    assert calls[2]["params"] == expected
    assert calls[3]["params"] == {**expected, "sandbox": "danger-full-access"}
    turn = cast(dict[str, object], calls[-1]["params"])
    assert turn["threadId"] == "forked-thread" and turn["effort"] == "high"
    if policy == "pause":
        assert turn["sandboxPolicy"] == {"type": "readOnly", "networkAccess": False}


@pytest.mark.parametrize(
    ("mode", "method", "error_code"),
    [
        ("resume_error", "thread/resume", CodexErrorCode.EXECUTION_FAILED),
        ("busy_fork_failed", "thread/fork", CodexErrorCode.EXECUTION_FAILED),
        ("missing", "thread/resume", CodexErrorCode.SESSION_UNAVAILABLE),
        ("wrong_thread", "thread/resume", CodexErrorCode.EXECUTION_FAILED),
        ("wrong_code", "thread/resume", CodexErrorCode.EXECUTION_FAILED),
        ("turn_error", "turn/start", CodexErrorCode.EXECUTION_FAILED),
    ],
)
def test_resume_recovery_is_bounded_and_does_not_replay_arbitrary_failures(
    tmp_path: Path, mode: str, method: str, error_code: CodexErrorCode
) -> None:
    result = asyncio.run(
        execute_steerable(
            fake_tool(tmp_path, mode),
            CodexRequest(tmp_path, "inspect", resume_session_id="previous-session"),
            SteeringControl(),
        )
    )
    assert result.status == "failed"
    assert result.error_code == error_code
    assert "do-not-expose" not in str(result)
    assert result.failure_diagnostic is not None
    assert method in result.failure_diagnostic
    methods = [item["method"] for item in requests(tmp_path)]
    assert "thread/start" not in methods
    assert methods.count("turn/start") == int(method == "turn/start")
    assert methods.count("thread/fork") == int(method == "thread/fork")


def test_native_steering_updates_same_turn_and_accepts_images(tmp_path: Path) -> None:
    tool = fake_tool(tmp_path)

    async def run() -> None:
        control = SteeringControl()
        started = asyncio.Event()

        async def observe(_event: object) -> None:
            started.set()

        execution = asyncio.create_task(
            execute_steerable(
                tool,
                CodexRequest(tmp_path, "original request"),
                control,
                observe,
            )
        )
        await asyncio.wait_for(started.wait(), 3)
        receipt = control.submit(SteeringInput("new instruction", (tmp_path / "image.png",)))
        assert receipt is not None and await asyncio.wait_for(receipt, 3)
        result = await execution
        assert result.status == "succeeded"
        assert result.final_text == "updated answer"
        assert result.agent_session_id == "thread-1"
        assert control.closed

    asyncio.run(run())
    calls = requests(tmp_path)
    assert len([r for r in calls if r["method"] == "turn/start"]) == 1
    steer = next(r for r in calls if r["method"] == "turn/steer")
    params = cast(dict[str, object], steer["params"])
    assert params["expectedTurnId"] == "turn-1"
    assert params["threadId"] == "thread-1"
    assert params["input"] == [
        {"type": "text", "text": "new instruction"},
        {"type": "localImage", "path": str(tmp_path / "image.png")},
    ]


@pytest.mark.parametrize("policy", ["pause", "resume"])
def test_safety_control_interrupts_before_starting_replacement(tmp_path: Path, policy: str) -> None:
    tool = fake_tool(tmp_path, "child")

    async def run() -> None:
        control = SteeringControl()
        started = asyncio.Event()

        async def observe(_event: object) -> None:
            started.set()

        task = asyncio.create_task(
            execute_steerable(
                tool,
                CodexRequest(tmp_path, "commit and push later"),
                control,
                observe,
            )
        )
        await asyncio.wait_for(started.wait(), 3)
        receipt = control.submit(
            SteeringInput("先不要 commit/push", policy="pause" if policy == "pause" else "resume")
        )
        assert receipt is not None and await asyncio.wait_for(receipt, 3)
        response = await task
        assert response.status == "succeeded"
        assert response.final_text == "updated answer"
        await asyncio.sleep(2.1)
        assert not (tmp_path / "would-push").exists()

    asyncio.run(run())
    calls = requests(tmp_path)
    methods = [r["method"] for r in calls]
    starts = [r for r in calls if r["method"] == "turn/start"]
    assert len(starts) == 2
    assert methods.index("turn/interrupt") < len(methods) - 1
    replacement = cast(dict[str, object], starts[1]["params"])
    assert replacement["sandboxPolicy"] == (
        {"type": "readOnly", "networkAccess": False}
        if policy == "pause"
        else {"type": "dangerFullAccess"}
    )


@pytest.mark.parametrize("mode", ["rpc_error", "wrong_turn", "invalid", "eof"])
def test_protocol_failure_is_safe_and_releases_pending_inputs(tmp_path: Path, mode: str) -> None:
    tool = fake_tool(tmp_path, mode)

    async def run() -> None:
        control = SteeringControl()
        receipt = control.submit(SteeringInput("new input"))
        result = await execute_steerable(tool, CodexRequest(tmp_path, "request"), control)
        assert result.status == "failed"
        assert receipt is not None and receipt.done()
        assert "do-not-expose" not in str(result)

    asyncio.run(run())


def test_turn_completion_race_returns_unaccepted_input_for_next_turn(tmp_path: Path) -> None:
    async def run() -> None:
        control = SteeringControl()
        receipt = control.submit(SteeringInput("next"))
        result = await execute_steerable(
            fake_tool(tmp_path, "stale"), CodexRequest(tmp_path, "first"), control
        )
        assert result.status == "succeeded"
        assert receipt is not None and not await receipt

    asyncio.run(run())


def test_timeout_kills_owned_tools(tmp_path: Path) -> None:
    async def run() -> None:
        result = await execute_steerable(
            fake_tool(tmp_path, "child", timeout=0.3),
            CodexRequest(tmp_path, "wait"),
            SteeringControl(),
        )
        assert result.status == "timed_out"
        await asyncio.sleep(2.1)
        assert not (tmp_path / "would-push").exists()

    asyncio.run(run())


def test_unconfirmed_interrupt_fails_closed_and_kills_stale_tool(tmp_path: Path) -> None:
    async def run() -> None:
        control = SteeringControl()
        started = asyncio.Event()

        async def observe(_event: object) -> None:
            started.set()

        task = asyncio.create_task(
            execute_steerable(
                fake_tool(tmp_path, "ignore_interrupt"),
                CodexRequest(tmp_path, "wait"),
                control,
                observe,
            )
        )
        await asyncio.wait_for(started.wait(), 3)
        receipt = control.submit(SteeringInput("/pause", policy="pause"))
        result = await asyncio.wait_for(task, 4)
        assert result.status != "succeeded"
        assert receipt is not None and not await receipt
        await asyncio.sleep(2.1)
        assert not (tmp_path / "would-push").exists()

    asyncio.run(run())


@pytest.mark.parametrize(
    "text",
    [
        "先不要 commit／push",
        "不要提交和推送",
        "Don't push yet",
        "commit 和 push 先別做",
        "/pause",
        "停止",
    ],
)
def test_publication_hold_detection(text: str) -> None:
    assert steering_policy(text) == "pause"


@pytest.mark.parametrize("text", ["Also add tests", "請使用綠色按鈕", "Please commit and push"])
def test_ordinary_followups_do_not_change_permissions(text: str) -> None:
    assert steering_policy(text) is None


def test_resume_requires_explicit_command() -> None:
    assert steering_policy("/resume 繼續目前任務") == "resume"


def test_mailbox_close_and_saturation_do_not_falsely_acknowledge() -> None:
    async def run() -> None:
        control = SteeringControl()
        receipts = [control.submit(SteeringInput(str(i))) for i in range(32)]
        assert control.submit(SteeringInput("overflow")) is None
        control.close()
        assert all(r is not None and r.done() and not r.result() for r in receipts)
        assert control.submit(SteeringInput("closed")) is None

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["early", "unrelated"])
def test_notifications_are_matched_to_exact_turn_even_before_start_reply(
    tmp_path: Path, mode: str
) -> None:
    result = asyncio.run(
        execute_steerable(
            fake_tool(tmp_path, mode),
            CodexRequest(tmp_path, "inspect"),
            SteeringControl(),
        )
    )
    assert result.status == "succeeded"
    assert result.final_text == ("early answer" if mode == "early" else "updated answer")


def test_callback_failure_does_not_leave_execution_running_or_leak_text(tmp_path: Path) -> None:
    async def run() -> None:
        async def failing(_event: object) -> None:
            raise RuntimeError("private content must not appear")

        result = await execute_steerable(
            fake_tool(tmp_path), CodexRequest(tmp_path, "inspect"), SteeringControl(), failing
        )
        assert result.status == "failed"
        assert "private content" not in str(result)

    asyncio.run(run())


def test_paused_session_resume_preserves_permissions_in_protocol(tmp_path: Path) -> None:
    result = asyncio.run(
        execute_steerable(
            fake_tool(tmp_path, "immediate"),
            CodexRequest(tmp_path, "inspect only", resume_session_id="thread-1"),
            SteeringControl(policy="pause"),
        )
    )
    assert result.status == "succeeded"
    calls = requests(tmp_path)
    resume = next(c for c in calls if c["method"] == "thread/resume")
    resume_params = cast(dict[str, object], resume["params"])
    assert resume_params["threadId"] == "thread-1"
    assert resume_params["excludeTurns"] is True
    turn = next(c for c in calls if c["method"] == "turn/start")
    assert cast(dict[str, object], turn["params"])["sandboxPolicy"] == {
        "type": "readOnly",
        "networkAccess": False,
    }


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        (None, "Which region?\n- A. East\n- B. West"),
        ("**Which region?**\n- East\n- West", "**Which region?**\n- East\n- West"),
        ("Which region?\n- B. West", "Which region?\n- A. East\n- B. West"),
        ("Which region?\n- A. East", "Which region?\n- A. East\n- B. West"),
    ],
)
def test_only_visible_questions_from_current_turn_survive(
    tmp_path: Path, answer: str | None, expected: str
) -> None:
    question = {
        "type": "agentMessage",
        "phase": "final_answer",
        "delivery": "async",
        "text": "Which region?\n- East\n- West",
        "questions": [{"title": "Which region?", "options": ["East", "West"]}],
    }
    unrelated = {**question, "questions": [{"title": "private"}]}
    items: list[dict[str, object]] = [
        {"item": unrelated, "threadId": "another-thread"},
        {"item": unrelated, "turnId": "another-turn"},
        {"item": {**unrelated, "phase": "commentary"}},
        {"item": {**unrelated, "type": "reasoning"}},
        {"item": question},
        {"item": {**question, "questions": [{"title": "When?", "options": None}]}},
        {"item": {**question, "questions": None, "text": "private status"}},
    ]
    if answer:
        items.append({"item": {"type": "agentMessage", "text": answer, "phase": "final_answer"}})
    items.append({"item": {"type": "agentMessage", "text": "private", "phase": "partial_answer"}})
    (tmp_path / "items").write_text(json.dumps(items))
    response = asyncio.run(
        execute_steerable(
            fake_tool(tmp_path, "items"), CodexRequest(tmp_path, "ask"), SteeringControl()
        )
    )
    assert response.final_text is not None
    assert response.final_text.count("When?") == 1
    assert response.final_text.replace("When?", "").strip() == expected


def test_questions_exclude_control_messages_and_sensitive_fields(tmp_path: Path) -> None:
    items = [
        {
            "item": {
                "type": "agentMessage",
                "delivery": "async",
                "phase": "final_answer",
                "text": "private",
                "questions": [
                    {
                        "title": "<lumon-flow>private</lumon-flow>Proceed?",
                        "options": [
                            "password=private",
                            "<lumon-progress>private</lumon-progress>",
                            {"unexpected": "private"},
                        ],
                    },
                    {"unexpected": "private"},
                ],
            }
        }
    ]
    (tmp_path / "items").write_text(json.dumps(items))
    response = asyncio.run(
        execute_steerable(
            fake_tool(tmp_path, "items"), CodexRequest(tmp_path, "ask"), SteeringControl()
        )
    )
    assert response.final_text == "Proceed?\n- A. password=[REDACTED]"


def test_ordinary_reply_keeps_only_the_final_message(tmp_path: Path) -> None:
    messages = [
        {"text": "earlier reply", "phase": "final_answer"},
        {"text": "final reply", "phase": "final_answer", "questions": None},
        {"text": "internal update", "phase": "commentary"},
        {"text": "unrelated async notification", "delivery": "async"},
        {"output": "unexpected payload", "phase": "final_answer"},
    ]
    items = [{"item": {"type": "agentMessage", **fields}} for fields in messages]
    (tmp_path / "items").write_text(json.dumps(items))
    response = asyncio.run(
        execute_steerable(
            fake_tool(tmp_path, "items"), CodexRequest(tmp_path, "ask"), SteeringControl()
        )
    )
    assert response.final_text == "final reply"
