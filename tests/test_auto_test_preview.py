"""Boundary tests for autonomous QA data and device recovery."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from lumon.auto_test import service
from lumon.auto_test.codex_runner import CodexTestRunner
from lumon.auto_test.config import AutoTestSettings, PlatformEnvironment, PlatformProfile
from lumon.auto_test.diagnostics import TestRedactor as Redactor
from lumon.auto_test.ios_computer import IosComputerUse, IosScreen
from lumon.auto_test.ios_host import IosHost
from lumon.auto_test.ios_preview import IosPreview, validate_preview
from lumon.auto_test.jira import JiraIssue
from lumon.auto_test.model import (
    AcceptanceCriterion,
    Case,
    CasePlan,
    DataPreparation,
    ScreenData,
    Step,
)
from lumon.auto_test.planning import CasePlanner, PlannedTest
from lumon.auto_test.runtime import IosBuild, IosRecording
from lumon.auto_test.sources import Sources
from lumon.errors import PreflightError

_NOTE = ScreenData(
    kind="ios_screen",
    target="Notes",
    reference="local-42",
    params='{"id":"{{fixture}}"}',
    screen="screens/Note.tsx",
    api_module="api/notes.ts",
    query="readNote",
    response='{"content":"測試文字"}',
    status=200,
)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    (tmp_path / "package.json").write_text("{}")
    (tmp_path / "screens").mkdir()
    (tmp_path / "api").mkdir()
    (tmp_path / _NOTE.screen).write_text("export default function Note() {}")
    (tmp_path / _NOTE.api_module).write_text("export async function readNote() {}")
    return tmp_path


@pytest.mark.parametrize(
    "changes",
    [
        {"api_module": "../api/notes.ts"},
        {"screen": "/screens/Note.tsx"},
        {"screen": "screens/Login.tsx"},
        {"query": "missing"},
        {"query": "readNote.constructor"},
        {"params": '{"id":"old"}'},
        {"mutation": "readNote"},
        {"response": '{"token":"bad"}'},
        {"response": '{"\\u005f_proto__":"bad"}'},
        {"response": '{"content":NaN}'},
    ],
)
def test_rejects_unsafe_or_unbound_screen_data(project: Path, changes: dict[str, str]) -> None:
    with pytest.raises(PreflightError):
        validate_preview(project, _NOTE.model_copy(update=changes), Redactor())


def test_preview_never_resolves_a_module_outside_the_disposable_copy(project: Path) -> None:
    api = project / _NOTE.api_module
    link = project / "api/linked.ts"
    link.symlink_to(api)
    for candidate in (str(api), "api/linked.ts"):
        with pytest.raises(PreflightError):
            validate_preview(
                project, _NOTE.model_copy(update={"api_module": candidate}), Redactor()
            )


def test_uses_only_declarative_data_and_a_copy_of_the_app(project: Path) -> None:
    manifest, entry = validate_preview(project, _NOTE, Redactor())
    assert json.loads(manifest)["params"] == {"id": "local-42"}
    assert "測試文字" not in entry and "local-42" not in entry
    original = project / "Notes.app"
    original.mkdir()
    (original / "main.jsbundle").write_text("original")
    bundle = project / "preview"
    bundle.write_text("local")
    preview = IosPreview(bundle, manifest, True)
    isolated = asyncio.run(preview.copy_app(original))
    assert (isolated / "main.jsbundle").read_text() == "local"
    assert (original / "main.jsbundle").read_text() == "original"
    assert not (original / "lumon-data.json").exists()
    assert "測試文字" not in repr(preview)
    events = project / "lumon-events"
    for calls in ("", "read", "read\nwrite", "read\nwrite\nwrite\nread-after"):
        events.write_text(calls)
        with pytest.raises(PreflightError):
            preview.verify(project)
    events.write_text("read\nwrite\nread-after")
    preview.verify(project)


def test_planner_can_rethink_missing_data_without_a_database(project: Path) -> None:
    case = Case(
        title="Open a private note",
        ac_refs=("AC-1",),
        primary_platform="ios",
        path="Happy",
        preconditions="QA note exists",
        test_data="{{fixture}}",
        steps=(Step(platform="ios", target="Notes", action="Open {{fixture}}"),),
        expected="Note appears",
        checks=(),
        backend_repositories=(),
    )

    def draft(*options: ScreenData) -> str:
        prep = DataPreparation(requirement="Isolated note", options=options)
        plan = CasePlan(
            criteria=(AcceptanceCriterion(id="AC-1", quote="Note appears", gap=None),),
            gaps=(),
            cases=(case.model_copy(update={"preparation": prep}),),
        )
        return PlannedTest(plan=plan, web=None, ios=None).model_dump_json()

    turn = AsyncMock(side_effect=[draft(), draft(_NOTE)])
    runner = Mock(spec=CodexTestRunner, turn=turn, available_mcp_servers=AsyncMock(return_value=()))
    sources = Mock(spec=Sources, registered=Mock(return_value=()))
    settings = AutoTestSettings(
        platforms=(
            PlatformProfile(
                name="Notes",
                platform="ios",
                repository="notes",
                environments=(
                    PlatformEnvironment(name="DEV", kind="development", build_command="make build"),
                ),
            ),
        )
    )
    planned = asyncio.run(
        CasePlanner(runner).generate(
            project, settings, JiraIssue("QA-1", "Note", "Note appears"), sources
        )
    )
    assert turn.await_count == 2
    assert "no data route" in turn.await_args_list[1].args[0]
    assert "independent" in turn.await_args_list[1].kwargs["instructions"]
    prep = planned.plan.cases[0].preparation
    assert prep and prep.options == (_NOTE,)


def test_recovery_opens_only_the_same_device(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build = IosBuild(tmp_path / "App.app", "qa.notes", "owned-device")
    recording = IosRecording(
        build, tmp_path / "video.mp4", time.monotonic(), app_pid=17, host=IosHost.DEVICE_HUB
    )
    host = tmp_path / "DeviceHub.app"
    monkeypatch.setattr(
        service, "simulator_host", AsyncMock(return_value=(IosHost.DEVICE_HUB, host))
    )
    reconnect = AsyncMock()
    monkeypatch.setattr(service, "command", reconnect)

    async def recover() -> None:
        tool = service.ios_device_tool(recording)
        assert tool
        await tool.handle({"field": "reconnect"})

    asyncio.run(recover())
    reconnect.assert_awaited_once_with(
        IosHost.DEVICE_HUB.open_command(host, build.udid), label="Reconnect Device Hub"
    )


def test_failed_preview_action_returns_control_to_the_agent(tmp_path: Path) -> None:
    screen = IosScreen(IosComputerUse(tmp_path, tmp_path, "owned"), 9, tmp_path)
    tool = screen.preview_tool(tmp_path)

    async def invalid_tap() -> dict[str, str]:
        return await tool.handle({"action": "tap", "x": "bad"})

    reply = asyncio.run(invalid_tap())
    assert reply["type"] == "inputText" and "Observe again" in reply["text"]
    assert not screen.actions


def test_cold_simulator_can_be_observed_again_before_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    screen = IosScreen(IosComputerUse(tmp_path, tmp_path, "owned"), 9, tmp_path)
    capture = AsyncMock(side_effect=[PreflightError("Automation session timed out"), b"image"])
    monkeypatch.setattr(screen, "screenshot", capture)
    foreground = AsyncMock(side_effect=PreflightError("Wrong app"))
    monkeypatch.setattr(screen, "require_target", foreground)

    async def recover() -> None:
        assert await screen.preview_start() is None
        tool = screen.preview_tool(tmp_path)
        assert (await tool.handle({"action": "observe"}))["type"] == "inputImage"
        denied = await tool.handle({"action": "input", "text": "測試"})
        assert denied["type"] == "inputText" and not (tmp_path / "lumon-input").exists()

    asyncio.run(recover())
    foreground.assert_awaited_once()
