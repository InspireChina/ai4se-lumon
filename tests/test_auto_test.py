"""Auto Test contracts with local Git, a fixture UI, and a fake Jira site."""

from __future__ import annotations

import asyncio
import base64
import json
import re
import subprocess
import sys
import time
from collections.abc import AsyncGenerator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from textwrap import dedent
from typing import Literal, cast
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4
from zipfile import ZipFile

import httpx
import pytest
from fastapi.testclient import TestClient
from playwright.async_api import APIResponse, Browser, Route
from pydantic import SecretStr, ValidationError

from lumon.agents.agent.config import AgentConfig, AgentConfigStore
from lumon.auto_test import service as auto_test
from lumon.auto_test.codex_runner import AutoTestTool, CodexTestRunner
from lumon.auto_test.config import (
    QA_PASSWORD_VARIABLE,
    QA_USERNAME_VARIABLE,
    AutoTestPlatformSettings,
    AutoTestSettings,
    IosTarget,
    Platform,
    PlatformEnvironment,
    PlatformProfile,
    QABackend,
    SavedLoginProfile,
    TargetSetup,
    WebTarget,
)
from lumon.auto_test.drivers import PointerAction, Screen, UiAction
from lumon.auto_test.ios_computer import IosComputerUse, IosScreen, prepare_ios_computer_use
from lumon.auto_test.jira import JiraError, JiraIssue, allow_status_retest
from lumon.auto_test.jira import TestJira as Jira
from lumon.auto_test.model import (
    AcceptanceCriterion,
    Case,
    CasePlan,
    Check,
    ClarificationQuestion,
    JiraReceipt,
    Step,
)
from lumon.auto_test.model import TestRun as RunReceipt
from lumon.auto_test.planning import CasePlanner, PlannedTest, validate_plan
from lumon.auto_test.platforms import (
    ios_environment,
    ios_login_setup,
    planner_platform_context,
    web_login_setup,
)
from lumon.auto_test.process import owned_process
from lumon.auto_test.runtime import (
    IosBuild,
    Recording,
    WebBuild,
    _simulator,  # pyright: ignore[reportPrivateUsage]
    _start_ios_app,  # pyright: ignore[reportPrivateUsage]
    forward_web_request,
)
from lumon.auto_test.runtime import TestRuntime as Runtime
from lumon.auto_test.sources import Sources
from lumon.auto_test.targets import IosChoice, WebChoice, ios_target, web_target
from lumon.auto_test.workbook import read_workbook_preview
from lumon.dashboard.routes import create_app
from lumon.dashboard.service import DashboardService
from lumon.errors import InvalidInputError, PreflightError
from lumon.workspace.config import WorkspaceConfig
from lumon.workspace.manifest import WorkspaceManifest
from lumon.workspace.model import RepositoryRecord
from lumon.workspace.registry import WorkspaceRegistry

_REQUIREMENT = "A signed-in QA user can save a draft."
_JIRA = "qa-example.atlassian.net"
_KEY = "QADEMO-7"
_QA_JQL = 'project = QADEMO AND status = "Ready for Test" ORDER BY Rank ASC'
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jN1sAAAAASUVORK5CYII="
)


class _CommentText(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


class FakeJira(Jira):
    def __init__(self) -> None:
        super().__init__(_JIRA)
        self.eligible = [_KEY]
        self.queries: list[str] = []
        self.files: list[dict[str, object]] = []
        self.posts: dict[str, str] = {}
        self.rich_bodies: dict[str, dict[str, object]] = {}
        self.comment_writes: list[str] = []
        self.uploads: list[str] = []
        self.upload_failure: Literal["rejected", "unconfirmed"] | None = None
        self.comment_failure: Literal["rejected", "unconfirmed"] | None = None
        self.replies: list[dict[str, object]] = []
        self.status = "Ready for Test"
        self.qa_target = "IN QA"
        self.blocked_target = "Block (migrated)"
        self.qa_requirements: list[str] = []
        self.block_requirements: list[str] = []
        self.qa_transition_available = True
        self.transition_failure: Literal["rejected", "unconfirmed"] | None = None
        self.unconfirmed_block = False
        self.transitions: list[str] = []

    async def _call(self, *arguments: str, timeout: float = 30) -> dict[str, object]:
        del timeout
        match arguments:
            case ("query", "--jql", query, "--fields", "summary", "--first", limit):
                self.queries.append(query)
                retest = re.search(r"AND key = (\w+-\d+)", query)
                exclude = re.search(r"AND key NOT IN \(([^)]+)\)", query)
                excluded = exclude.group(1).split(", ") if exclude else []
                issues = [
                    {"key": key}
                    for key in self.eligible
                    if key not in excluded and (retest is None or retest.group(1) == key)
                ]
                if (
                    self.status != "Ready for Test"
                    and 'status = "Ready for Test"' in query
                    and f"status = {json.dumps(self.status, ensure_ascii=False)}" not in query
                ):
                    issues = []
                return {"data": {"issues": issues[: int(limit)]}}
            case ("get", key, "--full"):
                return {
                    "data": [{"key": key, "summary": "Save draft", "description": _REQUIREMENT}]
                }
            case ("get", key, "--fields", "status"):
                return {"data": [{"key": key, "status": {"name": self.status}}]}
            case ("transition", "--id", "QADEMO-7"):
                transitions = [
                    {
                        "id": "block",
                        "toName": self.blocked_target,
                        "requirements": self.block_requirements,
                    }
                ]
                if self.qa_transition_available:
                    transitions.append(
                        {"id": "qa", "toName": self.qa_target, "requirements": self.qa_requirements}
                    )
                return {"data": {"transitions": transitions}}
            case ("transition", "--id", "QADEMO-7", "--transition-id", "qa"):
                self.transitions.append("qa")
                if self.transition_failure == "rejected":
                    raise JiraError("Jira rejected the IN QA transition.", rejected=True)
                self.status = self.qa_target
                if self.transition_failure == "unconfirmed":
                    raise JiraError("Jira did not confirm the IN QA transition.")
                return {}
            case ("transition", "--id", "QADEMO-7", "--transition-id", "block"):
                self.transitions.append("block")
                self.status = self.blocked_target
                if self.unconfirmed_block:
                    raise JiraError("Jira did not confirm the block transition.")
                return {}
            case ("attachment", "query", "--issue-id", "QADEMO-7"):
                return {"data": list(self.files)}
            case ("attachment", "upload", "--issue-id", "QADEMO-7", "--file", raw_path):
                path = Path(raw_path)
                self.uploads.append(path.name)
                failure = self.upload_failure if path.suffix == ".webm" else None
                if failure:
                    self.upload_failure = None
                if failure == "rejected":
                    raise JiraError(
                        "Jira rejected the fixture attachment (HTTP 413).", rejected=True
                    )
                self.files.append(
                    {
                        "id": str(len(self.files) + 1),
                        "filename": path.name,
                        "size": path.stat().st_size,
                    }
                )
                if failure == "unconfirmed":
                    raise JiraError("The fixture connection closed before returning the response.")
                return {}
            case ("comment", "query", *_):
                comments = [
                    {
                        "id": key,
                        "body": self.rich_bodies.get(key, body),
                        "created": "2026-10-12T10:00:00Z",
                    }
                    for key, body in self.posts.items()
                ]
                return {"data": [*comments, *self.replies]}
            case (
                "comment",
                "create",
                "--issue-id",
                "QADEMO-7",
                "--body-format",
                body_format,
                "--body",
                body,
            ) if body_format in {"markdown", "html"}:
                self.comment_writes.append("create")
                self.posts[str(len(self.posts) + 100)] = body
                return {}
            case (
                "comment",
                "update",
                "--id",
                comment_id,
                "--issue-id",
                "QADEMO-7",
                "--body-format",
                body_format,
                "--body",
                body,
            ) if body_format in {"markdown", "html"}:
                self.comment_writes.append(comment_id)
                failure = self.comment_failure
                self.comment_failure = None
                if failure == "rejected":
                    raise JiraError("Jira rejected the comment update.", rejected=True)
                self.posts[comment_id] = body
                if body_format == "html":
                    parser = _CommentText()
                    parser.feed(body)
                    self.rich_bodies[comment_id] = {
                        "type": "doc",
                        "version": 1,
                        "content": [
                            {
                                "type": "paragraph",
                                "content": [{"type": "text", "text": " ".join(parser.parts)}],
                            }
                        ],
                    }
                else:
                    self.rich_bodies.pop(comment_id, None)
                if failure == "unconfirmed":
                    raise JiraError("Jira did not confirm the comment update.")
                return {}
            case _:
                raise AssertionError(arguments)


class FixtureScreen(Screen):
    async def require_target(self) -> None:
        pass

    async def capture(self) -> bytes:
        return _PNG

    async def apply(self, action: UiAction) -> None:
        assert action == PointerAction(type="click", x=0, y=0)

    async def element(self, selector: str, *, read_text: bool) -> tuple[bool, str]:
        return True, {"#saved": "Saved", "draft-status": "Draft", "#absent": ""}[selector]

    async def setup_step(self, step: object, value: str) -> None:
        raise AssertionError((step, value))


def _git(directory: Path, *arguments: str) -> str:
    return subprocess.run(
        ("git", "-C", str(directory), *arguments), capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture
def workspace(tmp_path: Path) -> tuple[WorkspaceRegistry, UUID, Path, Path, str]:
    root, remote = tmp_path / "workspace", tmp_path / "upstream"
    (root / "lumon").mkdir(parents=True)
    (root / "repos").mkdir()
    remote.mkdir()
    _git(remote, "init", "-q", "-b", "main")
    _git(remote, "config", "user.name", "Fixture")
    _git(remote, "config", "user.email", "fixture@example.invalid")
    (remote / "index.html").write_text("installed revision")
    _git(remote, "add", "index.html")
    _git(remote, "commit", "-qm", "initial")
    _git(root, "clone", "-q", remote.as_uri(), "repos/app")
    record = RepositoryRecord("app", remote.as_uri(), "repos/app", "main")
    manifest = WorkspaceManifest.create("test", "1.0.0")
    manifest.write(root / "lumon" / "manifest.json")
    WorkspaceConfig("test", (record,)).write(root / "lumon" / "workspace.toml")
    registry = WorkspaceRegistry(tmp_path / "profile")
    registry.register(root)
    (remote / "index.html").write_text("latest registered branch")
    _git(remote, "commit", "-qam", "advance")
    return registry, manifest.workspace_id, root, remote, _git(remote, "rev-parse", "HEAD")


def _settings(*, enabled: bool = True) -> AutoTestSettings:
    return AutoTestSettings(
        enabled=enabled,
        jira_site=_JIRA,
        jira_project="QADEMO",
        trigger_jql=_QA_JQL,
        web=WebTarget(repository="app", output="dist"),
        ios=IosTarget(
            repository="app",
            project="App.xcodeproj",
            scheme="Fixture",
            app="Fixture.app",
            bundle_id="com.example.fixture",
            device_type="com.apple.CoreSimulator.SimDeviceType.iPhone-18",
            runtime="com.apple.CoreSimulator.SimRuntime.iOS-27-0",
        ),
    )


def _case(
    title: str,
    platform: Platform = "web",
    *,
    selector: str = "#saved",
    checked: bool = True,
    backends: tuple[str, ...] = (),
) -> Case:
    assertion = Check(
        platform=platform, selector=selector, operator="text_equals", expected="Saved"
    )
    return Case(
        title=title,
        ac_refs=("AC-1",),
        primary_platform=platform,
        path="Happy",
        preconditions="Signed in with a QA account.",
        steps=(Step(platform=platform, action="Save the QA draft."),),
        expected="Saved status is visible.",
        checks=(assertion,) if checked else (),
        backend_repositories=backends,
    )


def _plan(*cases: Case) -> CasePlan:
    return CasePlan(
        criteria=(AcceptanceCriterion(id="AC-1", quote=_REQUIREMENT, gap=None),),
        cases=cases,
        gaps=(),
    )


def _service(
    registry: WorkspaceRegistry, workspace_id: UUID, jira: FakeJira
) -> auto_test.AutoTestService:
    service = auto_test.AutoTestService(registry, jira=lambda site: jira)
    settings = service.settings_store.load(workspace_id)
    service.settings_store.save(replace(settings, auto_test=_settings()))
    return service


def _fixture_builds(
    monkeypatch: pytest.MonkeyPatch, plan: CasePlan | None = None
) -> list[tuple[Platform, str]]:
    builds: list[tuple[Platform, str]] = []

    async def ready(self: CodexTestRunner) -> None:
        pass

    async def build(
        self: Runtime, platform: Platform, *, choice: WebChoice | IosChoice | None = None
    ) -> str:
        source = await self.sources.pin("app")
        copy = await source.copy_for_build(self.directory / platform)
        builds.append((platform, (copy / "index.html").read_text()))
        return source.revision.sha

    monkeypatch.setattr(CodexTestRunner, "require_ready", ready)
    if plan is not None:
        planned = PlannedTest(plan=plan, web=None, ios=None)

        async def generate(self: CasePlanner, *args: object) -> PlannedTest:
            return planned

        monkeypatch.setattr(CasePlanner, "generate", generate)
    monkeypatch.setattr(Runtime, "build", build)
    return builds


def test_agent_discovers_web_build_from_pinned_source_without_a_profile(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, root, remote, _ = workspace
    (remote / "package.json").write_text(json.dumps({"scripts": {"build:uat": "fixture-build"}}))
    (remote / "yarn.lock").write_text("# yarn lockfile v1\n")
    (remote / ".nvmrc").write_text("16\n")
    (remote / ".env").write_text("SYNTHETIC_TEST_VALUE=never-send")
    _git(remote, "add", ".")
    _git(remote, "commit", "-qm", "register UAT build")
    head = _git(remote, "rev-parse", "HEAD")

    choice = WebChoice(
        repository="app",
        environment="uat",
        directory=".",
        script="build:uat",
        output="dist",
        base_path="/uat",
        start_path="/uat/",
    )
    binary = root.parent / "fake-codex"
    plan = PlannedTest(plan=_plan(_case("Check QA draft")), web=choice, ios=None)
    binary.with_suffix(".json").write_text(plan.model_dump_json())
    binary.write_text(
        f"#!{sys.executable}\n"
        + dedent("""\
            import json
            import os
            import sys
            from pathlib import Path

            assert "FIXTURE_SECRET" not in os.environ
            assert os.environ["CODEX_HOME"] == os.environ["CODEX_SQLITE_HOME"]
            assert Path(os.environ["CODEX_HOME"]).name == "codex-agent"
            if sys.argv[1:] == ["login", "status"]:
                sys.exit(0)
            assert sys.argv[1] == "app-server"
            assert "features.shell_tool=false" in sys.argv

            def read(method):
                message = json.loads(sys.stdin.readline())
                assert message["method"] == method
                return message

            def send(message):
                print(json.dumps(message), flush=True)

            def reply(message, result):
                send({"id": message["id"], "result": result})

            initialize = read("initialize")
            assert initialize["params"]["capabilities"]["experimentalApi"]
            reply(initialize, {})
            read("initialized")
            settings = read("config/read")
            reply(settings, {"config": {"mcp_servers": {"fixture": {"enabled": True}}}})
            thread = read("thread/start")
            config = thread["params"]
            assert config["model"] == "shared-agent-model"
            assert config["config"]["mcp_servers"] == {"fixture": {"enabled": False}}
            assert config["ephemeral"] and config["environments"] == []
            assert config["sandbox"] == "read-only" and config["approvalPolicy"] == "never"
            tool, = config["dynamicTools"]
            reply(thread, {"thread": {"id": "thread-1"}})
            turn = read("turn/start")
            assert turn["params"]["effort"] == "xhigh"
            schema = turn["params"]["outputSchema"]
            assert schema["type"] == "object"
            if tool["name"] == "source_context":
                target_schema = schema["$defs"]["CasePlan"]
                assert set(target_schema["required"]) == {"criteria", "cases", "gaps"}
                assert set(target_schema["properties"]) == {"criteria", "cases", "gaps"}
            else:
                assert set(schema["required"]) == {"status"}
            scope = {"threadId": "thread-1", "turnId": "turn-1"}
            reply(turn, {"turn": {"id": "turn-1"}})
            send({"id": "approval", "method": "item/commandExecution/requestApproval",
                  "params": scope})
            assert json.loads(sys.stdin.readline())["error"]["code"] == -32601

            def call(identifier, arguments):
                send({"id": identifier, "method": "item/tool/call",
                      "params": dict(scope, callId=identifier, tool=tool["name"],
                                     arguments=arguments)})
                response = json.loads(sys.stdin.readline())
                assert response["id"] == identifier and response["result"]["success"]
                item, = response["result"]["contentItems"]
                return item

            if tool["name"] == "source_context":
                evidence = turn["params"]["input"][0]["text"]
                assert '"registered_test_environments": ["uat"]' in evidence
                assert "uat.example.test" not in evidence
                for index in range(33):
                    context = call(
                        f"source-{index}",
                        {"repository": "app", "action": "read", "query": "package.json"},
                    )
                    assert "fixture-build" in context["text"]
                lock = call("lock", {"repository": "app", "action": "read", "query": "yarn.lock"})
                assert "Lockfile present: yarn.lock" in lock["text"]
                assert "# yarn lockfile" not in lock["text"]
                restricted = call("config", {"repository": "app", "action": "read",
                                               "query": ".env"})
                assert "outside the allowed repository files" in restricted["text"]
                assert "never-send" not in restricted["text"]
                result = Path(__file__).with_suffix(".json").read_text()
            else:
                assert tool["name"] == "test_screen"
                image = turn["params"]["input"][1]
                assert image["type"] == "localImage" and Path(image["path"]).is_file()
                updated = call("click", {"action": {"type": "click", "x": 0, "y": 0}})
                assert updated["type"] == "inputImage"
                assert updated["imageUrl"].startswith("data:image/png;base64,")
                result = '{"status":"performed"}'
            send({"method": "item/completed", "params":
                  dict(scope, item={"type": "agentMessage", "text": result})})
            send({"method": "turn/completed", "params":
                  dict(scope, turn={"id": "turn-1", "status": "completed"})})
            """)
    )
    binary.chmod(0o700)
    monkeypatch.setattr("lumon.tools.codex.resolve_codex_binary", lambda: str(binary))
    monkeypatch.setenv("FIXTURE_SECRET", "fixture-only")

    commands: list[tuple[str, ...]] = []
    yarn = ("npx", "--yes", "--package=node@16", "--package=yarn@1.22.22", "--", "yarn")

    async def build_step(arguments: tuple[str, ...], *, cwd: Path, **options: object) -> bytes:
        del options
        assert cwd != remote and cwd != root / "repos/app"
        assert arguments[0] == "offline-fixture"
        commands.append(arguments[1:])
        if arguments[1:] == (*yarn, "run", "build:uat"):
            (cwd / "dist").mkdir()
            (cwd / "dist/index.html").write_text("built from pinned source")
        return b""

    async def build_web(self: Runtime, target: WebTarget, checkout: Path, sha: str) -> str:
        assert target.environment == "uat" and target.start_path == "/uat/"
        assert (checkout / target.output / "index.html").is_file()
        return sha

    def add_isolation(arguments: tuple[str, ...]) -> tuple[str, ...]:
        return ("offline-fixture", *arguments)

    monkeypatch.setattr("lumon.auto_test.runtime.offline_build", add_isolation)
    monkeypatch.setattr("lumon.auto_test.runtime.command", build_step)
    monkeypatch.setattr(Runtime, "_build_web", build_web)
    monkeypatch.setattr(Runtime, "record", _record)
    AgentConfigStore(registry.layout.root).save(
        AgentConfig(
            agent_model="shared-agent-model",
            agent_reasoning_effort="xhigh",
            feishu_app_id="fixture-app",
            feishu_app_secret="fixture-secret",
        )
    )
    jira = FakeJira()
    service = auto_test.AutoTestService(registry, jira=lambda site: jira)
    saved = service.settings_store.load(workspace_id)
    settings = AutoTestSettings(
        enabled=True,
        jira_site=_JIRA,
        jira_project="QADEMO",
        trigger_jql=_QA_JQL,
        qa_environments={"uat": ("https://uat.example.test",)},
    )
    service.settings_store.save(replace(saved, auto_test=settings))
    polled = asyncio.run(service.poll(workspace_id))
    assert polled.run_id is not None
    run = service.store(workspace_id).load(polled.run_id)
    assert run.model_name == "shared-agent-model"
    assert run.status == "completed", run.detail
    assert run.results[0].status == "passed"
    assert run.builds == {"web": head} and run.revisions[0].sha == head
    assert commands == [(*yarn, "install", "--frozen-lockfile"), (*yarn, "run", "build:uat")]
    assert not (root / "repos/app/dist").exists()


@pytest.mark.parametrize("variant", ["uat", "qa", "staging", "local", "dev", "development", "test"])
def test_ios_build_uses_shared_qa_scheme_and_worker_simulator(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    variant: str,
) -> None:
    ios = tmp_path / "ios"
    scheme = ios / "App.xcodeproj/xcshareddata/xcschemes/FixtureQA.xcscheme"
    scheme.parent.mkdir(parents=True)
    scheme.write_text("<Scheme/>")
    (ios / "Podfile").touch()
    (ios / "Podfile.lock").touch()
    (tmp_path / f"config.{variant}.js").write_text("QA config")

    async def simulators(*args: object, **options: object) -> bytes:
        del args, options
        iphone = "com.apple.CoreSimulator.SimDeviceType.iPhone-18"
        return json.dumps(
            {
                "devices": {
                    "com.apple.CoreSimulator.SimRuntime.iOS-27-0": [
                        {
                            "isAvailable": True,
                            "deviceTypeIdentifier": iphone,
                        },
                    ]
                }
            }
        ).encode()

    monkeypatch.setattr("lumon.auto_test.targets.command", simulators)
    choice = IosChoice(
        repository="app",
        project="ios/App.xcodeproj",
        scheme="FixtureQA",
        configuration="Debug",
        app="Fixture.app",
        bundle_id="com.example.fixture",
        qa_config_file=f"config.{variant}.js",
    )

    target = asyncio.run(ios_target(choice, tmp_path.resolve()))
    assert target.scheme == "FixtureQA" and (tmp_path / target.project).is_dir()
    assert target.device_type.endswith("iPhone-18") and target.runtime.endswith("iOS-27-0")
    assert target.build == (
        ("cp", f"./config.{variant}.js", "./config.js"),
        ("pod", "install", "--deployment", "--project-directory=ios"),
    )


def test_ios_build_and_record_use_the_configured_simulator(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, root, _, head = workspace
    built: list[tuple[IosTarget, Path, str]] = []
    recorded: list[tuple[IosBuild, Path]] = []
    commands: list[tuple[str, ...]] = []
    target = _settings().ios
    assert target is not None
    target = target.model_copy(update={"build": (("yarn", "install"),)})
    settings = _settings().model_copy(update={"ios": target})

    async def build_command(arguments: tuple[str, ...], **kwargs: object) -> bytes:
        commands.append(arguments)
        return b""

    async def build_ios(self: Runtime, target: IosTarget, checkout: Path, sha: str) -> str:
        built.append((target, checkout, sha))
        self.ios = IosBuild(target, checkout / target.app, "fixture-device", Mock())
        return "fixture iOS build"

    @asynccontextmanager
    async def ios_recording(
        build: IosBuild,
        path: Path,
        setup: tuple[TargetSetup, ...],
        credentials: Mapping[str, str],
    ) -> AsyncGenerator[Recording]:
        recorded.append((build, path))
        assert setup == () and credentials == {}
        yield Recording(FixtureScreen(), path, time.monotonic())

    monkeypatch.setattr(Runtime, "_build_ios", build_ios)
    monkeypatch.setattr("lumon.auto_test.runtime._ios_recording", ios_recording)
    monkeypatch.setattr("lumon.auto_test.runtime.command", build_command)

    async def run() -> None:
        sources = Sources(root, "ios-run")
        try:
            async with AsyncExitStack() as stack:
                runtime = Runtime(settings, sources, root / "build", stack)
                assert await runtime.build("ios") == "fixture iOS build"
                async with runtime.record("ios", root / "video.mp4") as session:
                    assert isinstance(session.screen, FixtureScreen)
            assert len(built) == len(recorded) == 1
            target, checkout, sha = built[0]
            assert target == settings.ios and sha == head
            assert commands == [("yarn", "install")]
            assert (checkout / "index.html").read_text() == "latest registered branch"
            assert recorded[0][0].profile == target
            assert recorded[0][1] == root / "video.mp4"
        finally:
            await sources.close()

    asyncio.run(run())


def test_ios_simulator_passes_uppercase_udid_to_computer_use_and_cleans_up(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = _settings().ios
    assert target is not None
    simulator_id = "abcdef12-3456-4789-9012-abcdef123456"
    commands: list[tuple[str, ...]] = []

    async def simulator_command(arguments: tuple[str, ...], **kwargs: object) -> bytes:
        commands.append(arguments)
        return simulator_id.encode() if arguments[2] == "create" else b""

    monkeypatch.setattr("lumon.auto_test.runtime.command", simulator_command)

    async def run() -> None:
        async with _simulator(target) as actual:
            assert actual == simulator_id.upper()
        assert [command[2] for command in commands] == [
            "create",
            "bootstatus",
            "shutdown",
            "delete",
        ]
        assert all(command[3] == simulator_id.upper() for command in commands[1:])

    asyncio.run(run())


@pytest.mark.parametrize("script", ["deploy:uat", "build:publish", "sh -c arbitrary"])
def test_agent_cannot_select_non_build_commands(tmp_path: Path, script: str) -> None:
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {script: "unsafe-command"}}))
    choice = WebChoice(
        repository="app",
        environment="uat",
        directory=".",
        script=script,
        output="dist",
        base_path="/",
        start_path="/",
    )
    with pytest.raises(PreflightError, match="declared Web build script"):
        web_target(choice, tmp_path)


@pytest.mark.parametrize(
    ("script", "message"),
    [
        ("build", "does not confirm"),
        ("build:staging", "does not confirm"),
        ("build:uat-dev", "more than one"),
        ("build:uat-production", "Production builds"),
    ],
)
def test_agent_environment_must_match_the_pinned_build(
    tmp_path: Path, script: str, message: str
) -> None:
    (tmp_path / "package.json").write_text(json.dumps({"scripts": {script: "fixture"}}))
    choice = WebChoice(
        repository="app",
        environment="uat",
        directory=".",
        script=script,
        output="dist",
        base_path="/",
        start_path="/",
    )
    with pytest.raises(PreflightError, match=message):
        web_target(choice, tmp_path.resolve())


@pytest.mark.parametrize(
    "environments",
    [
        {"production": ["https://service.example.test"]},
        {"uat": ["https://prod.example.test"]},
        {"staging": ["https://qa.example.test"], "uat": ["https://qa.example.test"]},
        {"staging": ["https://qa.example.test"], "uat": ["https://qa.example.test:443"]},
        {"development": ["http://dev.example.test"]},
    ],
)
def test_environment_registrations_accept_only_distinct_nonproduction_https_origins(
    environments: dict[str, list[str]],
) -> None:
    with pytest.raises(ValidationError):
        AutoTestSettings.model_validate({"qa_environments": environments})


@pytest.mark.parametrize(
    ("script", "message"),
    [
        ("build:prod", "Production builds"),
        ("build:uat", "conflicts with its configured test environment"),
        ("build:staging", "No HTTPS origins are approved for the staging environment"),
    ],
)
def test_configured_build_requires_confirmation_before_preparing_the_project(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str], script: str, message: str
) -> None:
    _, _, root, _, _ = workspace
    settings = AutoTestSettings(
        web=WebTarget(
            repository="app", build=(("npm", "run", script),), environment="staging", output="dist"
        ),
        qa_origins=("https://staging.example.test",),
        qa_environments={"uat": ("https://uat.example.test",)},
    )

    async def run() -> None:
        sources = Sources(root, "blocked-environment")
        directory = root / "build"
        try:
            async with AsyncExitStack() as stack:
                with pytest.raises(PreflightError, match=message):
                    await Runtime(settings, sources, directory, stack).build("web")
                assert not directory.exists()
        finally:
            await sources.close()

    asyncio.run(run())


def test_unapproved_backend_url_cannot_trigger_a_probe(tmp_path: Path) -> None:
    settings = AutoTestSettings(
        qa_environments={"uat": ("https://uat.example.test",)},
        backends=(QABackend(repository="backend", version_url="https://uat.example.test/version"),),
    )

    async def run() -> None:
        sources = Sources(tmp_path, "unapproved-backend")
        async with AsyncExitStack() as stack:
            runtime = Runtime(settings, sources, tmp_path, stack)
            # A registration for another environment cannot authorize a URL on its own.
            with pytest.raises(PreflightError, match="selected test environment"):
                await runtime.verify_backends(("backend",))
        assert not sources.revisions

    asyncio.run(run())


def test_ios_case_verifies_backend_in_its_configured_environment(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, root, _, head = workspace
    target = _settings().ios
    assert target is not None
    target = target.model_copy(update={"build": (("cp", "config.dev.js", "config.js"),)})
    settings = AutoTestSettings(
        ios=target,
        qa_environments={"development": ("https://dev.example.test",)},
        backends=(QABackend(repository="app", version_url="https://dev.example.test/version"),),
    )
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"revision": head})

    client = httpx.AsyncClient

    def fake_client(*, timeout: int, follow_redirects: bool, trust_env: bool) -> httpx.AsyncClient:
        return client(
            transport=httpx.MockTransport(handle),
            timeout=timeout,
            follow_redirects=follow_redirects,
            trust_env=trust_env,
        )

    monkeypatch.setattr("lumon.auto_test.runtime.httpx.AsyncClient", fake_client)

    async def run() -> None:
        sources = Sources(root, "ios-backend")
        try:
            async with AsyncExitStack() as stack:
                runtime = Runtime(settings, sources, root / "build", stack)
                runtime.ios = IosBuild(target, root / target.app, "fixture-device", Mock())
                await runtime.verify_backends(("app",), platforms=("ios",))
            assert len(requests) == 1
            assert str(requests[0].url) == "https://dev.example.test/version"
        finally:
            await sources.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("host", "location", "fetched", "forwarded"),
    [
        ("staging.example.test", "", True, True),
        ("staging.example.test", "/login", True, True),
        ("uat.example.test", "", False, False),
        ("staging.example.test", "https://uat.example.test/login", True, False),
    ],
)
def test_web_request_mediation_checks_the_origin_and_every_redirect(
    host: str, location: str, fetched: bool, forwarded: bool
) -> None:
    response = Mock(
        spec=APIResponse,
        status=302 if location else 200,
        headers={"location": location} if location else {},
        dispose=AsyncMock(),
    )
    route = Mock(
        spec=Route,
        request=Mock(url=f"https://{host}/app"),
        fetch=AsyncMock(return_value=response),
        fulfill=AsyncMock(),
    )
    scope = frozenset({"https://staging.example.test"})
    assert asyncio.run(forward_web_request(cast(Route, route), scope)) is forwarded
    if fetched:
        route.fetch.assert_awaited_once_with(max_redirects=0, timeout=20000)
        response.dispose.assert_awaited_once()
    else:
        route.fetch.assert_not_awaited()
    if forwarded:
        route.fulfill.assert_awaited_once_with(response=response)
    else:
        route.fulfill.assert_not_awaited()


@asynccontextmanager
async def _record(
    self: Runtime, platform: Platform, path: Path, *, login_account: str | None = None
) -> AsyncGenerator[Recording]:
    try:
        yield Recording(FixtureScreen(), path, time.monotonic())
    finally:
        path.write_bytes(b"fixture recording" * 20)


@pytest.mark.parametrize("failed_legacy_retry", (False, True))
def test_old_question_allows_one_new_run_after_the_issue_matches_jql(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    failed_legacy_retry: bool,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    service = _service(registry, workspace_id, jira)
    question = ClarificationQuestion(criterion=_REQUIREMENT, question="Which draft can QA save?")
    _fixture_builds(monkeypatch, _plan())
    old_run = RunReceipt(
        run_id=uuid4(),
        workspace_id=workspace_id,
        jira_site=_JIRA,
        issue_key=_KEY,
        issue_title="Save draft",
        status="blocked",
        plan=_plan().model_copy(update={"questions": (question,)}),
        jira=JiraReceipt(status="partial", comment_id="80"),
    )
    jira.posts["80"] = f"## Lumon Auto Test run {old_run.run_id}\n\n{question.question}"

    async def run() -> None:
        store = service.store(workspace_id)
        store.save(old_run)
        if failed_legacy_retry:
            store.save(
                RunReceipt(
                    run_id=uuid4(),
                    workspace_id=workspace_id,
                    jira_site=_JIRA,
                    issue_key=_KEY,
                    issue_title="Save draft",
                    status="blocked",
                    clarification_run_id=old_run.run_id,
                )
            )
        assert store.load(old_run.run_id) == old_run
        with pytest.raises(PreflightError, match="Retest this issue"):
            await service.retry_publication(workspace_id, old_run.run_id)
        assert not jira.comment_writes and not jira.uploads
        jira.eligible = []
        assert (await service.poll(workspace_id)).status == "idle"

        jira.eligible = [_KEY]
        resumed = await service.poll(workspace_id)
        assert resumed.run_id is not None and resumed.run_id != old_run.run_id
        result = store.load(resumed.run_id)
        assert result.jira.comment_id == "80"
        assert result.clarification_run_id is None
        assert jira.posts["80"].count(question.question) == 1
        assert str(result.run_id) in jira.posts["80"]
        assert jira.comment_writes == ["80"]
        assert store.load(old_run.run_id) == old_run
        assert (await service.poll(workspace_id)).status == "idle"

    asyncio.run(run())


def test_business_gap_does_not_stop_a_supported_case_or_publish_a_question(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    provisional = "The draft expiry copy is still provisional."
    jira.replies.append({"id": "80", "body": provisional})
    service = _service(registry, workspace_id, jira)
    settings = service.settings_store.load(workspace_id)
    uat_web = WebTarget(repository="app", build=(("yarn", "build:uat"),), output="dist")
    service.settings_store.save(
        replace(settings, auto_test=settings.auto_test.model_copy(update={"web": uat_web}))
    )
    plan = _plan(_case("Save draft"))
    gap = "Exact draft expiry copy awaits approval."
    question = ClarificationQuestion(criterion=provisional, question="What is the final copy?")
    plan = plan.model_copy(
        update={
            "criteria": (
                *plan.criteria,
                AcceptanceCriterion(id="AC-2", quote=provisional, gap=gap),
            ),
            "questions": (question,),
        }
    )
    _fixture_builds(monkeypatch)
    monkeypatch.setattr(Runtime, "record", _record)

    async def respond(
        self: CodexTestRunner,
        prompt: str,
        tool: AutoTestTool,
        output_schema: dict[str, object],
        *,
        instructions: str,
        timeout: float,
        screenshot: bytes | None = None,
        computer_use: dict[str, object] | None = None,
    ) -> str:
        if tool.name == "source_context":
            assert jira.status == "IN QA"
            assert provisional in prompt
            assert "workspace_case_design_guidance" not in prompt
            assert '"configured_web_environment": "uat"' in prompt
            assert '"registered_test_environments": []' in prompt
            return PlannedTest(plan=plan, web=None, ios=None).model_dump_json()
        return '{"status":"performed"}'

    monkeypatch.setattr(CodexTestRunner, "turn", respond)

    async def run() -> None:
        outcome = await service.poll(workspace_id)
        assert outcome.run_id is not None
        result = service.store(workspace_id).load(outcome.run_id)
        assert result.status == "completed", result.detail
        assert result.results[0].status == "passed"
        assert result.jira.qa_claim_status == "confirmed"
        assert jira.status == "IN QA" and jira.transitions == ["qa"]
        assert result.plan is not None and not result.plan.questions
        assert result.plan.gaps == (f"AC-2 · {gap}",)
        assert result.workbook is not None
        assert result.jira.status == "published" and not result.jira.block_confirmed
        comment = next(iter(jira.posts.values()))
        assert "**Coverage gaps**" in comment and gap in comment
        assert question.question not in comment

    asyncio.run(run())


def test_planner_compares_jira_linked_source_against_the_pinned_revision(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, _, remote, _ = workspace
    jira = FakeJira()
    copy = remote / "draft-copy.json"
    restricted = remote / ".env"
    link = remote / "reference.html"
    copy.write_text('{"expired": "Earlier fixture wording"}\n')
    restricted.write_text("FIXTURE=earlier-local-value\n")
    link.symlink_to("local-fixture-file")
    _git(remote, "add", "--", copy.name, restricted.name, link.name)
    _git(remote, "commit", "-qm", "Add draft fixtures")
    baseline = _git(remote, "rev-parse", "HEAD")
    copy.write_text('{"expired": "New fixture wording"}\n')
    restricted.write_text("FIXTURE=new-local-value\n")
    link.unlink()
    link.write_text("Now a regular fixture file\n")
    _git(remote, "commit", "-qam", "Revise expired draft copy\n\nRefs QADEMO-7")
    change = _git(remote, "rev-parse", "HEAD")
    (remote / "unrelated.md").write_text("Another issue\n")
    _git(remote, "add", "--", "unrelated.md")
    _git(remote, "commit", "-qm", "QADEMO-70 adds a separate note")
    pinned = _git(remote, "rev-parse", "HEAD")
    service = _service(registry, workspace_id, jira)
    _fixture_builds(monkeypatch)

    async def respond(
        self: CodexTestRunner,
        prompt: str,
        tool: AutoTestTool,
        output_schema: dict[str, object],
        *,
        instructions: str,
        timeout: float,
        screenshot: bytes | None = None,
    ) -> str:
        assert tool.name == "source_context" and '"compare"' in instructions

        async def compare(path: str) -> str:
            evidence = await tool.handle({"repository": "app", "action": "compare", "query": path})
            return evidence["text"]

        listing = await compare("")
        assert f"Baseline: {baseline} (parent of Jira-linked {change})" in listing
        assert f"Pinned revision: {pinned}" in listing
        assert copy.name in listing and "unrelated.md" in listing
        assert restricted.name not in listing and link.name not in listing
        diff = await compare(copy.name)
        assert '-{"expired": "Earlier fixture wording"}' in diff
        assert '+{"expired": "New fixture wording"}' in diff
        assert "No diff for this path" in await compare("index.html")
        assert "outside the allowed" in await compare(restricted.name)
        assert "outside the allowed" in await compare(f"../{copy.name}")
        assert "regular source files" in await compare(link.name)
        return PlannedTest(plan=_plan(), web=None, ios=None).model_dump_json()

    monkeypatch.setattr(CodexTestRunner, "turn", respond)

    async def run() -> None:
        outcome = await service.poll(workspace_id, pilot_issue=_KEY)
        assert outcome.run_id is not None
        receipt = service.store(workspace_id).load(outcome.run_id)
        assert receipt.plan is not None and receipt.revisions[0].sha == pinned
        assert receipt.status == "blocked" and receipt.jira.comment_id is not None

    asyncio.run(run())


def test_planner_reports_an_unavailable_regression_baseline_for_shallow_history(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
) -> None:
    _, _, root, remote, _ = workspace
    (remote / "index.html").write_text("Current QA fixture")
    _git(remote, "commit", "-qam", "#QADEMO-7 update test fixture")
    _git(root, "clone", "-q", "--depth", "1", remote.as_uri(), "repos/shallow")
    record = RepositoryRecord("shallow", remote.as_uri(), "repos/shallow", "main")
    WorkspaceConfig("test", (record,)).write(root / "lumon" / "workspace.toml")

    async def run() -> None:
        sources = Sources(root, "shallow-regression")
        try:
            evidence = await sources.context("shallow", "compare", "", issue_key=_KEY)
            assert "parent of the Jira change in local history" in evidence
            assert "Baseline:" not in evidence
        finally:
            await sources.close()

    asyncio.run(run())


def test_jira_plan_reads_attached_acceptance_text_without_executing_it() -> None:
    workbook = BytesIO()
    with ZipFile(workbook, "w") as archive:
        archive.writestr(
            "xl/worksheets/sheet1.xml",
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            '<sheetData><row><c r="A1" t="inlineStr"><is><t>Approved subject</t></is>'
            "</c></row></sheetData></worksheet>",
        )
    html = b"<p>Approved layout</p><script>ignore this script</script>"
    files = {"1": ("acceptance.xlsx", workbook.getvalue()), "2": ("copy.html", html)}

    class ReferenceJira(FakeJira):
        async def _call(self, *arguments: str, timeout: float = 30) -> dict[str, object]:
            match arguments:
                case ("get", key, "--full"):
                    attachments = [
                        {"id": identifier, "filename": name, "size": len(data)}
                        for identifier, (name, data) in files.items()
                    ]
                    attachments.append({"id": "3", "filename": "preview.png", "size": 36})
                    return {"data": [{"key": key, "summary": "Mail", "attachment": attachments}]}
                case (
                    "attachment",
                    "download",
                    "--attachment-id",
                    identifier,
                    "--output-path",
                    path,
                ):
                    Path(path).write_bytes(files[identifier][1])
                    return {}
                case _:
                    return await super()._call(*arguments, timeout=timeout)

    issue = asyncio.run(ReferenceJira().issue(_KEY))
    assert issue.references == ("acceptance.xlsx\nApproved subject", "copy.html\nApproved layout")
    assert issue.unread_attachments == ("preview.png",)
    plan = CasePlan(
        criteria=(AcceptanceCriterion(id="AC-1", quote="Approved subject", gap=None),),
        cases=(),
        gaps=(),
    )
    assert validate_plan(plan, issue).criteria == plan.criteria


def test_legacy_question_during_execution_preserves_results_and_continues(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    service = _service(registry, workspace_id, jira)
    _fixture_builds(monkeypatch, _plan(_case("First"), _case("Second"), _case("Third")))
    replies = iter(
        (
            '{"status":"performed"}',
            '{"status":"needs_answer","question":"What outcome should a duplicate draft show?"}',
            '{"status":"performed"}',
        )
    )

    async def respond(self: CodexTestRunner, *args: object, **kwargs: object) -> str:
        return next(replies)

    monkeypatch.setattr(CodexTestRunner, "turn", respond)
    monkeypatch.setattr(Runtime, "record", _record)

    async def run() -> None:
        outcome = await service.poll(workspace_id)
        assert outcome.run_id is not None
        result = service.store(workspace_id).load(outcome.run_id)
        assert result.status == "completed" and result.jira.block_confirmed
        assert jira.status == "Block (migrated)" and jira.transitions == ["qa", "block"]
        assert [item.status for item in result.results] == ["passed", "blocked", "passed"]
        assert result.results[0].artifacts and result.results[1].artifacts
        assert "duplicate draft" not in next(iter(jira.posts.values()))

    asyncio.run(run())


def test_pilot_moves_the_card_and_publishes_a_blocker(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    jira.eligible = []
    service = _service(registry, workspace_id, jira)
    _fixture_builds(monkeypatch, _plan())

    async def run() -> None:
        assert (await service.poll(workspace_id, pilot_issue="OTHER-7")).status == "failed"
        outcome = await service.poll(workspace_id, pilot_issue=_KEY)
        assert outcome.run_id is not None
        result = service.store(workspace_id).load(outcome.run_id)
        assert result.pilot and result.issue_key == _KEY
        assert not jira.queries and result.status == "blocked"
        assert jira.status == "Block (migrated)" and jira.transitions == ["qa", "block"]
        assert jira.comment_writes == ["create"]
        jira.status = "Ready for Test"
        jira.eligible = [_KEY]
        following = await service.poll(workspace_id)
        assert following.run_id is not None and following.run_id != outcome.run_id
        assert jira.comment_writes == ["create", "100"]

    asyncio.run(run())


@pytest.mark.parametrize(
    ("condition", "expected"),
    [
        ("missing", "did not offer a transition to IN QA"),
        ("fields", "requires additional fields"),
        ("rejected", "rejected the IN QA transition"),
    ],
)
def test_in_qa_transition_failure_blocks_before_planning(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    condition: str,
    expected: str,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    if condition == "missing":
        jira.qa_transition_available = False
    elif condition == "fields":
        jira.qa_requirements = ["assignee"]
    else:
        jira.transition_failure = "rejected"
    service = _service(registry, workspace_id, jira)
    builds = _fixture_builds(monkeypatch, _plan(_case("Save draft")))

    async def run() -> None:
        outcome = await service.poll(workspace_id)
        assert outcome.run_id is not None
        result = service.store(workspace_id).load(outcome.run_id)
        assert result.status == "blocked" and result.plan is None
        assert expected in result.detail and result.jira.qa_claim_status == "none"
        assert jira.status == "Ready for Test" and not builds
        assert result.jira.status == "published"
        assert expected in next(iter(jira.posts.values()))

    asyncio.run(run())


def test_retest_recovers_an_unconfirmed_in_qa_transition(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    jira.transition_failure = "unconfirmed"
    service = _service(registry, workspace_id, jira)
    builds = _fixture_builds(monkeypatch, _plan(_case("Save draft")))
    monkeypatch.setattr(Runtime, "record", _record)

    async def operate(*args: object) -> None:
        pass

    monkeypatch.setattr(auto_test, "_operate", operate)

    async def run() -> None:
        first = await service.poll(workspace_id)
        assert first.run_id is not None
        failed = service.store(workspace_id).load(first.run_id)
        assert failed.status == "blocked" and failed.jira.qa_claim_status == "pending"
        assert jira.status == "IN QA" and not builds
        jira.eligible = []
        assert (await service.poll(workspace_id, retest=first.run_id)).status == "idle"
        jira.eligible = [_KEY]
        retry = await service.poll(workspace_id, retest=first.run_id)
        assert retry.run_id is not None
        result = service.store(workspace_id).load(retry.run_id)
        assert result.status == "completed" and result.jira.qa_claim_status == "confirmed"
        assert result.results[0].status == "passed" and jira.transitions == ["qa"]
        assert 'status = "IN QA"' in jira.queries[-1]

    asyncio.run(run())


def test_scheduled_run_does_not_claim_a_card_already_in_qa(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, _, _, _ = workspace

    class StaleJira(FakeJira):
        async def candidate(
            self, settings: AutoTestSettings, claimed: frozenset[str], issue_key: str | None = None
        ) -> str | None:
            return _KEY

    jira = StaleJira()
    jira.status = "IN QA"
    service = _service(registry, workspace_id, jira)
    builds = _fixture_builds(monkeypatch, _plan(_case("Save draft")))

    async def run() -> None:
        outcome = await service.poll(workspace_id)
        assert outcome.run_id is not None
        result = service.store(workspace_id).load(outcome.run_id)
        assert result.status == "blocked" and "already IN QA" in result.detail
        assert result.jira.qa_claim_status == "none"
        assert not jira.transitions and not builds

    asyncio.run(run())


def test_retest_uses_configured_statuses_and_keeps_the_old_run(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    jira.qa_target = "QA Verification"
    jira.blocked_target = "Waiting for QA Input"
    service = _service(registry, workspace_id, jira)
    profile = service.settings_store.load(workspace_id)
    settings = profile.auto_test.model_copy(
        update={
            "qa_status": jira.qa_target,
            "blocked_status": jira.blocked_target,
            "trigger_jql": (
                'status = "Ready for Test" AND sprint in openSprints() AND Flagged = Impediment'
            ),
        }
    )
    service.settings_store.save(replace(profile, auto_test=settings))
    _fixture_builds(monkeypatch, _plan())

    async def run() -> None:
        first = await service.poll(workspace_id)
        assert first.run_id is not None
        original = service.store(workspace_id).load(first.run_id)
        assert original.status == "blocked" and original.jira.block_confirmed
        assert jira.status == jira.blocked_target and jira.transitions == ["qa", "block"]

        jira.eligible = []
        assert (await service.poll(workspace_id, retest=first.run_id)).status == "idle"
        jira.eligible = [_KEY]
        second = await service.poll(workspace_id, retest=first.run_id)
        assert second.run_id is not None and second.run_id != first.run_id
        assert service.store(workspace_id).load(first.run_id) == original
        assert jira.transitions == ["qa", "block", "qa", "block"]
        assert 'status = "Waiting for QA Input"' in jira.queries[-1]
        assert "AND sprint in openSprints() AND Flagged = Impediment" in jira.queries[-1]

    asyncio.run(run())


@pytest.mark.parametrize("unconfirmed", [False, True])
def test_retry_reconciles_the_block_transition_without_reposting(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    unconfirmed: bool,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    jira.unconfirmed_block = unconfirmed
    if not unconfirmed:
        jira.block_requirements = ["resolution"]
    service = _service(registry, workspace_id, jira)
    _fixture_builds(monkeypatch, _plan())

    async def run() -> None:
        first = await service.poll(workspace_id)
        assert first.run_id is not None
        result = service.store(workspace_id).load(first.run_id)
        assert result.status == "blocked" and result.jira.status == "partial"
        assert result.jira.comment_id and not result.jira.block_confirmed
        expected = "did not confirm" if unconfirmed else "requires additional fields"
        assert expected in result.jira.detail
        if not unconfirmed:
            jira.block_requirements = []
            jira.status = "Done"
            skipped = await service.retry_publication(workspace_id, first.run_id)
            assert "no longer in IN QA" in skipped.jira.detail
            assert jira.status == "Done" and jira.transitions == ["qa"]
            jira.status = jira.qa_target
        retried = await service.retry_publication(workspace_id, first.run_id)
        assert retried.jira.status == "published" and retried.jira.block_confirmed
        assert jira.status == jira.blocked_target and jira.transitions == ["qa", "block"]
        assert jira.comment_writes == ["create"]

    asyncio.run(run())


def _legacy_blocker_document(run_id: UUID, description: str) -> dict[str, object]:
    return {
        "type": "doc",
        "version": 1,
        "content": [
            {
                "type": "heading",
                "attrs": {"level": 2},
                "content": [{"type": "text", "text": f"Lumon Auto Test run {run_id}"}],
            },
            {
                "type": "paragraph",
                "content": [
                    {
                        "type": "text",
                        "text": "Questions blocking Auto Test",
                        "marks": [{"type": "strong"}],
                    }
                ],
            },
            {
                "type": "orderedList",
                "attrs": {"order": 1},
                "content": [
                    {
                        "type": "listItem",
                        "content": [
                            {
                                "type": "paragraph",
                                "content": [{"type": "text", "text": description}],
                            }
                        ],
                    }
                ],
            },
        ],
    }


def test_preflight_failure_appends_a_blocker_before_starting(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    jira.posts["101"] = "Latest blocker"
    jira.rich_bodies["101"] = _legacy_blocker_document(uuid4(), "Existing question")
    service = _service(registry, workspace_id, jira)
    _fixture_builds(monkeypatch, _plan())

    async def unavailable(self: CodexTestRunner) -> None:
        raise PreflightError("The Agent login is unavailable.")

    monkeypatch.setattr(CodexTestRunner, "require_ready", unavailable)

    async def run() -> None:
        outcome = await service.poll(workspace_id)
        assert outcome.run_id is not None
        result = service.store(workspace_id).load(outcome.run_id)
        assert result.status == "blocked" and result.jira.qa_claim_status == "none"
        assert jira.status == "Ready for Test" and not jira.transitions
        assert result.jira.comment_id == "101" and jira.comment_writes == ["101"]
        assert "The Agent login is unavailable." in jira.posts["101"]

    asyncio.run(run())


def test_blocked_result_appends_to_the_latest_blocker_without_losing_content(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    jira.posts.update({"100": "Earlier blocker", "101": "Latest blocker"})
    jira.rich_bodies["100"] = _legacy_blocker_document(uuid4(), "Earlier question")
    jira.rich_bodies["101"] = _legacy_blocker_document(uuid4(), "Existing question <keep>")
    service = _service(registry, workspace_id, jira)
    _fixture_builds(
        monkeypatch,
        _plan().model_copy(update={"gaps": ("The QA fixture is unavailable.",)}),
    )

    async def run() -> None:
        outcome = await service.poll(workspace_id)
        assert outcome.run_id is not None
        result = service.store(workspace_id).load(outcome.run_id)
        assert result.status == "blocked" and result.jira.comment_id == "101"
        assert jira.comment_writes == ["101"] and jira.posts["100"] == "Earlier blocker"
        updated = jira.posts["101"]
        assert "<strong>Questions blocking Auto Test</strong>" in updated
        assert '<ol start="1">' in updated and "Existing question &lt;keep&gt;" in updated
        assert "The QA fixture is unavailable." in updated and str(result.run_id) in updated
        await service.retry_publication(workspace_id, result.run_id)
        assert jira.comment_writes == ["101"]

    asyncio.run(run())


def test_latest_blocker_is_found_across_jira_comment_pages(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, _, _, _ = workspace

    class PaginatedJira(FakeJira):
        async def _call(self, *arguments: str, timeout: float = 30) -> dict[str, object]:
            if arguments[:2] != ("comment", "query"):
                return await super()._call(*arguments, timeout=timeout)
            response = await super()._call(*arguments, timeout=timeout)
            comments = cast(list[dict[str, object]], response["data"])
            if "--after" in arguments:
                return {"data": comments[50:], "pageInfo": {"hasNextPage": False}}
            return {
                "data": comments[:50],
                "pageInfo": {"hasNextPage": True, "nextCursor": "page-2"},
            }

    jira = PaginatedJira()
    jira.posts["100"] = "Earlier blocker"
    jira.rich_bodies["100"] = _legacy_blocker_document(uuid4(), "Earlier question")
    jira.posts.update({str(index): "Unrelated comment" for index in range(101, 150)})
    jira.posts["200"] = "Latest blocker"
    jira.rich_bodies["200"] = _legacy_blocker_document(uuid4(), "Latest question")
    service = _service(registry, workspace_id, jira)
    _fixture_builds(monkeypatch, _plan())

    async def run() -> None:
        outcome = await service.poll(workspace_id)
        assert outcome.run_id is not None
        result = service.store(workspace_id).load(outcome.run_id)
        assert result.jira.status == "published" and result.jira.comment_id == "200"
        assert jira.comment_writes == ["200"] and len(jira.posts) == 51
        assert "Latest question" in jira.posts["200"]
        assert jira.posts["100"] == "Earlier blocker"

    asyncio.run(run())


@pytest.mark.parametrize("origin", ["labelled", "delivery"])
def test_latest_other_blocker_is_reused_with_its_mention(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    origin: str,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    jira.posts.update({"101": "Earlier Auto Test blocker", "102": "Later blocker"})
    jira.rich_bodies["101"] = _legacy_blocker_document(uuid4(), "Earlier question")
    label = "Blocker" if origin == "labelled" else "Lumon Delivery Blocker: fixture"
    jira.rich_bodies["102"] = {
        "type": "doc",
        "version": 1,
        "content": [
            {
                "type": "paragraph",
                "content": [
                    {"type": "text", "text": label},
                    {"type": "text", "text": " "},
                    {"type": "mention", "attrs": {"id": "fixture-account", "text": "@QA"}},
                ],
            },
            {
                "type": "paragraph",
                "content": [{"type": "text", "text": "Existing blocker details."}],
            },
        ],
    }
    service = _service(registry, workspace_id, jira)
    _fixture_builds(monkeypatch, _plan())

    async def run() -> None:
        outcome = await service.poll(workspace_id)
        assert outcome.run_id is not None
        result = service.store(workspace_id).load(outcome.run_id)
        assert result.jira.status == "published" and result.jira.comment_id == "102"
        assert jira.comment_writes == ["102"] and jira.posts["101"] == "Earlier Auto Test blocker"
        assert 'data-type="mention" data-user-id="fixture-account"' in jira.posts["102"]
        assert "Existing blocker details." in jira.posts["102"]

    asyncio.run(run())


def test_unconfirmed_blocker_update_is_reconciled_before_retry(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    jira.posts["101"] = "Latest blocker"
    jira.rich_bodies["101"] = _legacy_blocker_document(uuid4(), "Existing question")
    jira.comment_failure = "unconfirmed"
    service = _service(registry, workspace_id, jira)
    _fixture_builds(monkeypatch, _plan())

    async def run() -> None:
        outcome = await service.poll(workspace_id)
        assert outcome.run_id is not None
        first = service.store(workspace_id).load(outcome.run_id)
        assert first.jira.status == "failed" and first.jira.uncertain_writes == ("comment",)
        retried = await service.retry_publication(workspace_id, first.run_id)
        assert retried.jira.status == "published" and retried.jira.comment_id == "101"
        assert not retried.jira.uncertain_writes and jira.comment_writes == ["101"]

    asyncio.run(run())


def test_missing_previous_blocker_content_stays_unconfirmed_on_retry(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, _, _, _ = workspace

    class DroppingJira(FakeJira):
        async def _call(self, *arguments: str, timeout: float = 30) -> dict[str, object]:
            response = await super()._call(*arguments, timeout=timeout)
            if arguments[:2] == ("comment", "update"):
                comment_id = arguments[3]
                parser = _CommentText()
                parser.feed(self.posts[comment_id])
                text = " ".join(parser.parts)
                text = text[text.rfind("Lumon Auto Test run ") :]
                self.rich_bodies[comment_id] = {
                    "type": "doc",
                    "version": 1,
                    "content": [{"type": "paragraph", "content": [{"type": "text", "text": text}]}],
                }
            return response

    jira = DroppingJira()
    jira.posts["101"] = "Latest blocker"
    jira.rich_bodies["101"] = _legacy_blocker_document(uuid4(), "Existing question")
    service = _service(registry, workspace_id, jira)
    _fixture_builds(monkeypatch, _plan())

    async def run() -> None:
        outcome = await service.poll(workspace_id)
        assert outcome.run_id is not None
        first = service.store(workspace_id).load(outcome.run_id)
        assert first.jira.status == "failed" and first.jira.uncertain_writes == ("comment",)
        assert first.jira.blocker_comment_id == "101" and first.jira.blocker_previous_sha256
        assert "previous Jira blocker content" in first.jira.detail
        retried = await service.retry_publication(workspace_id, first.run_id)
        assert retried.jira.status == "failed" and retried.jira.uncertain_writes == ("comment",)
        assert jira.comment_writes == ["101"]

    asyncio.run(run())


def test_rejected_blocker_update_does_not_create_a_replacement(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    jira.posts["101"] = "Latest blocker"
    jira.rich_bodies["101"] = _legacy_blocker_document(uuid4(), "Existing question")
    jira.comment_failure = "rejected"
    service = _service(registry, workspace_id, jira)
    _fixture_builds(monkeypatch, _plan())

    async def run() -> None:
        outcome = await service.poll(workspace_id)
        assert outcome.run_id is not None
        first = service.store(workspace_id).load(outcome.run_id)
        assert first.jira.status == "failed" and not first.jira.uncertain_writes
        assert jira.posts["101"] == "Latest blocker" and jira.comment_writes == ["101"]
        retried = await service.retry_publication(workspace_id, first.run_id)
        assert retried.jira.status == "published" and retried.jira.comment_id == "101"
        assert jira.comment_writes == ["101", "101"] and len(jira.posts) == 1

    asyncio.run(run())


def test_changed_result_cannot_hide_missing_earlier_blocker_content(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    jira.posts["101"] = "Latest blocker"
    jira.rich_bodies["101"] = _legacy_blocker_document(uuid4(), "Existing question")
    service = _service(registry, workspace_id, jira)
    _fixture_builds(monkeypatch, _plan())

    async def run() -> None:
        outcome = await service.poll(workspace_id)
        assert outcome.run_id is not None
        store = service.store(workspace_id)
        first = store.load(outcome.run_id)
        assert first.jira.status == "published" and first.jira.blocker_previous_sha256
        jira.rich_bodies["101"] = {
            "type": "doc",
            "version": 1,
            "content": [
                {
                    "type": "paragraph",
                    "content": [{"type": "text", "text": f"Lumon Auto Test run {first.run_id}"}],
                }
            ],
        }
        store.save(first.model_copy(update={"detail": "A different QA error."}))
        retried = await service.retry_publication(workspace_id, first.run_id)
        assert (
            retried.jira.status == "partial"
            and "previous Jira blocker content" in retried.jira.detail
        )
        assert jira.comment_writes == ["101"]

    asyncio.run(run())


def test_blocker_changed_during_preparation_is_not_overwritten(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
) -> None:
    registry, workspace_id, _, _, _ = workspace

    class ChangingJira(FakeJira):
        def __init__(self) -> None:
            super().__init__()
            self.read_count = 0

        async def comments(self, key: str) -> list[dict[str, object]]:
            self.read_count += 1
            if self.read_count == 2:
                self.rich_bodies["101"] = _legacy_blocker_document(uuid4(), "New human edit")
            return await super().comments(key)

    jira = ChangingJira()
    jira.posts["101"] = "Latest blocker"
    jira.rich_bodies["101"] = _legacy_blocker_document(uuid4(), "Existing question")
    service = _service(registry, workspace_id, jira)
    receipt = RunReceipt(
        run_id=uuid4(),
        workspace_id=workspace_id,
        jira_site=_JIRA,
        issue_key=_KEY,
        issue_title="Save draft",
        status="blocked",
        detail="The QA fixture is unavailable.",
    )
    service.store(workspace_id).save(receipt)

    async def run() -> None:
        result = await service.retry_publication(workspace_id, receipt.run_id)
        assert result.jira.status == "failed" and "comment changed" in result.jira.detail
        assert not jira.comment_writes
        assert "New human edit" in str(jira.rich_bodies["101"])
        retried = await service.retry_publication(workspace_id, receipt.run_id)
        assert retried.jira.status == "published" and jira.comment_writes == ["101"]

    asyncio.run(run())


def test_unsupported_blocker_format_is_left_intact(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    original = _legacy_blocker_document(uuid4(), "Existing question")
    original["content"] = [*cast(list[object], original["content"]), {"type": "mediaSingle"}]
    jira.posts["101"] = "Latest blocker"
    jira.rich_bodies["101"] = original
    service = _service(registry, workspace_id, jira)
    _fixture_builds(monkeypatch, _plan())

    async def run() -> None:
        outcome = await service.poll(workspace_id)
        assert outcome.run_id is not None
        result = service.store(workspace_id).load(outcome.run_id)
        assert result.jira.status == "failed"
        assert "unsupported formatting" in result.jira.detail
        assert jira.rich_bodies["101"] == original and not jira.comment_writes

    asyncio.run(run())


def test_poll_pins_latest_branch_and_tests_once_until_an_eligible_retest(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, root, _, head = workspace
    jira = FakeJira()
    service = _service(registry, workspace_id, jira)
    builds = _fixture_builds(
        monkeypatch,
        _plan(
            _case("=1+1").model_copy(update={"test_data": "Synthetic account"}),
            _case("Repeatable iOS issue", "ios", selector="draft-status"),
            _case("Visual outcome", checked=False),
            _case("Needs a deployment probe", backends=("backend",)),
        ),
    )
    monkeypatch.setattr(Runtime, "record", _record)

    async def operate(*args: object) -> None:
        pass

    monkeypatch.setattr(auto_test, "_operate", operate)

    async def run() -> None:
        first = await service.poll(workspace_id)
        assert first.status == "ran" and first.run_id is not None
        result = service.store(workspace_id).load(first.run_id)
        assert result.revisions[0].sha == head
        assert result.revisions[0].branch == "main"
        assert (root / "repos" / "app" / "index.html").read_text() == "installed revision"
        assert builds == [("web", "latest registered branch"), ("ios", "latest registered branch")]
        assert [case.status for case in result.results] == ["passed", "failed", "review", "blocked"]
        assert [(file.kind, file.attempt) for file in result.results[1].artifacts] == [
            ("video", 1),
            ("screenshot", 1),
            ("video", 2),
            ("screenshot", 2),
        ]
        assert not result.results[3].artifacts
        assert result.jira.status == "published"
        assert all(not name.endswith(".png") for name in jira.uploads)
        assert jira.comment_writes == ["create"]
        assert "Repeatable iOS issue" in jira.posts["100"] and "Saved" in jira.posts["100"]
        assert result.plan is not None
        assert result.workbook is not None
        _, path = service.store(workspace_id).artifact(result.run_id, result.workbook.filename)
        with ZipFile(path) as book:
            assert b"A1:O5" in book.read("xl/worksheets/sheet1.xml")
            assert b"<f>" not in book.read("xl/worksheets/sheet1.xml")
            assert b"=1+1" in book.read("xl/sharedStrings.xml")
            assert b"Evidence" in book.read("xl/workbook.xml")
            assert head.encode() in book.read("xl/sharedStrings.xml")
        sheets = read_workbook_preview(path)
        assert sheets[0].rows[0][7] == "Test Data"
        assert sheets[0].rows[1][7] == "Synthetic account"
        dashboard = DashboardService(registry=registry, state_root=registry.layout.root)
        prefix = f"/api/workspaces/{workspace_id}/auto-test/runs/{result.run_id}/artifacts"
        with TestClient(create_app(dashboard)) as client:
            detail = client.get(f"/api/workspaces/{workspace_id}/auto-test/runs/{result.run_id}")
            assert detail.status_code == 200
            assert detail.json()["revisions"][0]["sha"] == head
            assert detail.json()["builds"] == result.builds
            assert detail.json()["model_name"] == result.model_name
            assert detail.json()["gaps"] == list(result.plan.gaps)
            assert detail.json()["criteria"][0] == {
                "id": "AC-1",
                "quote": _REQUIREMENT,
                "gap": None,
            }
            assert detail.json()["cases"][0]["test_data"] == "Synthetic account"
            assert detail.json()["cases"][0]["title"] == "=1+1"
            assert detail.json()["cases"][0]["status"] == "passed"
            assert detail.json()["cases"][0]["artifacts"]
            workbook = client.get(f"{prefix}/{result.workbook.filename}/preview")
            assert workbook.status_code == 200
            cases, evidence = workbook.json()
            assert cases["name"] == "Test Cases" and evidence["name"] == "Evidence"
            assert cases["rows"][1][5:8] == [
                "=1+1",
                result.plan.cases[0].preconditions,
                "Synthetic account",
            ]
            assert head in evidence["rows"][1][4]

            video, screenshot = result.results[0].artifacts
            png = client.get(f"{prefix}/{screenshot.filename}?inline=true")
            assert png.status_code == 200 and png.content == _PNG
            assert png.headers["content-type"] == "image/png"
            assert png.headers["content-disposition"].startswith("inline")
            download = client.get(f"{prefix}/{screenshot.filename}")
            assert download.headers["content-disposition"].startswith("attachment")
            segment = client.get(
                f"{prefix}/{video.filename}?inline=true", headers={"Range": "bytes=0-19"}
            )
            assert segment.status_code == 206 and len(segment.content) == 20
            assert segment.headers["content-type"] == "video/webm"
            assert client.get(f"{prefix}/{video.filename}/preview").status_code == 409
            assert client.get(f"{prefix}/unregistered.png?inline=true").status_code == 409
        assert (await service.poll(workspace_id)).status == "idle"
        assert (await service.poll(workspace_id, manual=True)).status == "idle"
        jira.eligible = []
        assert (
            await service.poll(workspace_id, manual=True, retest=result.run_id)
        ).status == "idle"
        jira.eligible = [_KEY]
        retry = await service.poll(workspace_id, manual=True, retest=result.run_id)
        assert retry.status == "ran" and retry.run_id != result.run_id
        assert len(jira.posts) == 1 and jira.comment_writes == ["create", "100"]
        assert jira.transitions == ["qa", "block", "qa", "block"]
        assert all('status = "Ready for Test"' in query for query in jira.queries)
        assert 'status = "Block (migrated)"' in jira.queries[-1]

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["rejected", "unconfirmed"])
def test_retry_jira_publication_reuses_the_comment_and_reconciles_uploads(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    failure: Literal["rejected", "unconfirmed"],
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    jira.upload_failure = failure
    service = _service(registry, workspace_id, jira)
    _fixture_builds(monkeypatch, _plan(_case("Save draft")))
    monkeypatch.setattr(Runtime, "record", _record)

    async def operate(*args: object) -> None:
        pass

    monkeypatch.setattr(auto_test, "_operate", operate)

    async def run() -> None:
        poll = await service.poll(workspace_id)
        assert poll.run_id is not None
        first = service.store(workspace_id).load(poll.run_id)
        assert first.jira.status == "partial" and first.jira.comment_id == "100"
        assert "available in Lumon" in jira.posts["100"]
        retried = await service.retry_publication(workspace_id, first.run_id)
        assert retried.jira.status == "published"
        assert retried.jira.comment_id == "100"
        assert jira.comment_writes == ["create", "100"]
        assert len(jira.files) == 2
        assert len(jira.uploads) == (3 if failure == "rejected" else 2)
        assert "/attachment/content/" in jira.posts["100"]
        await service.retry_publication(workspace_id, first.run_id)
        assert jira.comment_writes == ["create", "100"]

    asyncio.run(run())


def test_stop_finalizes_the_current_recording_and_cleans_owned_processes(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, root, _, _ = workspace
    jira = FakeJira()
    service = _service(registry, workspace_id, jira)
    builds = _fixture_builds(monkeypatch, _plan(_case("Stop during the Web case")))
    reached = asyncio.Event()
    children: list[asyncio.subprocess.Process] = []

    @asynccontextmanager
    async def record(
        self: Runtime, platform: Platform, path: Path, *, login_account: str | None = None
    ) -> AsyncGenerator[Recording]:
        async with _record(self, platform, path) as recording:
            async with owned_process((sys.executable, "-c", "import time; time.sleep(60)")) as proc:
                children.append(proc)
                reached.set()
                yield recording

    async def operate(*args: object) -> None:
        await asyncio.sleep(60)

    monkeypatch.setattr(Runtime, "record", record)
    monkeypatch.setattr(auto_test, "_operate", operate)

    async def run() -> None:
        pending = asyncio.create_task(service.poll(workspace_id))
        await asyncio.wait_for(reached.wait(), 10)
        store = service.store(workspace_id)
        active = store.list()[0]
        assert active.status == "running"
        assert (await service.poll(workspace_id, manual=True)).status == "busy"
        store.stop(active.run_id)
        await asyncio.wait_for(pending, 10)
        completed = store.load(active.run_id)
        assert completed.status == "stopped" and completed.results[0].status == "not_run"
        assert {item.kind for item in completed.artifacts} == {"workbook", "video"}
        assert builds == [("web", "latest registered branch")]
        assert not jira.posts
        assert not tuple(store.directory(active.run_id).glob("build-*"))
        assert len(_git(root / "repos" / "app", "worktree", "list").splitlines()) == 1

    asyncio.run(run())
    assert len(children) == 1 and children[0].returncode is not None


def test_queue_excludes_only_previously_claimed_candidates_in_the_active_query() -> None:
    jira = FakeJira()
    claimed = frozenset(f"QADEMO-{index}" for index in range(10_000, 11_000))
    jira.eligible = [*sorted(claimed)[:50], _KEY]
    assert asyncio.run(jira.candidate(_settings(), claimed)) == _KEY
    assert len(jira.queries) == 2
    assert "key NOT IN" not in jira.queries[0]
    assert sorted(claimed)[0] in jira.queries[1]
    assert sorted(claimed)[-1] not in jira.queries[1]
    assert all('status = "Ready for Test"' in query for query in jira.queries)
    assert all(query.endswith("ORDER BY Rank ASC") for query in jira.queries)


def test_retest_query_preserves_other_conditions_and_quoted_text() -> None:
    query = (
        'project = QADEMO AND sprint in openSprints() AND status in (READY, "Ready For QA") '
        'AND Flagged = Impediment AND summary ~ "status = READY" ORDER BY Rank ASC'
    )
    widened = allow_status_retest(query, 'QA "Review"')
    assert r'(status in (READY, "Ready For QA") OR status = "QA \"Review\"")' in widened
    assert 'summary ~ "status = READY"' in widened
    assert "sprint in openSprints() AND" in widened and "AND Flagged = Impediment" in widened
    assert widened.endswith("ORDER BY Rank ASC")
    assert allow_status_retest("status = currentUser()", "IN QA") == "status = currentUser()"
    assert allow_status_retest("status != Done", "IN QA") == "status != Done"


def test_case_plan_requires_jira_criteria_and_a_nonempty_text_check() -> None:
    plan = _plan(_case("Save draft"))
    with pytest.raises(PreflightError, match="unsupported by Jira"):
        validate_plan(plan, JiraIssue(_KEY, "Save draft", "Unrelated text"))
    empty = plan.cases[0].checks[0].model_copy(update={"expected": ""})
    invalid = plan.cases[0].model_copy(update={"checks": (empty,)})
    with pytest.raises(PreflightError, match="expected value"):
        validate_plan(_plan(invalid), JiraIssue(_KEY, "Save draft", _REQUIREMENT))


def test_planner_accepts_ios_target_when_saved_workflow_has_old_isolation_note(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
) -> None:
    _, _, root, _, _ = workspace
    directory = root / "lumon" / "flows"
    directory.mkdir()
    diagram = directory / "auto-test-case-generation.puml"
    diagram.write_text(
        "@startuml\nAlice -> Bob: Plan tests\nnote over Bob\n"
        "Return a null iOS target until the simulator has network isolation.\n"
        "end note\n@enduml\n",
        encoding="utf-8",
    )
    choice = IosChoice(
        repository="app",
        project="ios/App.xcodeproj",
        scheme="FixtureDev",
        configuration="Debug",
        app="Fixture.app",
        bundle_id="com.example.fixture",
        qa_config_file="config.dev.js",
    )
    planned = PlannedTest(plan=_plan(_case("iOS draft", "ios")), web=None, ios=choice)
    runner = Mock(spec=CodexTestRunner)
    runner.turn = AsyncMock(return_value=planned.model_dump_json())
    result = asyncio.run(
        CasePlanner(runner).generate(
            root, _settings(), JiraIssue(_KEY, "Save draft", _REQUIREMENT), Sources(root, "ios")
        )
    )
    assert result.ios == choice
    instructions = runner.turn.await_args_list[0].kwargs["instructions"]
    assert "Do not require network isolation" in instructions
    assert "even if the workspace diagram contains an older restriction" in instructions
    assert "Return a null iOS target until the simulator has network isolation." in instructions


@pytest.mark.parametrize("corrected", [True, False])
def test_planner_requests_one_citation_correction_and_validates_it(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str], corrected: bool
) -> None:
    _, _, root, _, _ = workspace
    good = PlannedTest(plan=_plan(_case("Save draft")), web=None, ios=None)
    bad_ac = AcceptanceCriterion(id="AC-1", quote="Unrelated requirement", gap=None)
    bad = good.model_copy(update={"plan": good.plan.model_copy(update={"criteria": (bad_ac,)})})
    runner = Mock(spec=CodexTestRunner)
    runner.turn = AsyncMock(
        side_effect=[bad.model_dump_json(), (good if corrected else bad).model_dump_json()]
    )
    generate = CasePlanner(runner).generate(
        root, _settings(), JiraIssue(_KEY, "Save draft", _REQUIREMENT), Sources(root, "citations")
    )
    if corrected:
        assert asyncio.run(generate).plan == good.plan
    else:
        with pytest.raises(PreflightError, match="AC-1 is unsupported"):
            asyncio.run(generate)
    assert runner.turn.await_count == 2
    assert _REQUIREMENT in runner.turn.await_args_list[1].args[0]


def test_dashboard_workflow_saves_a_sequence_and_uses_it_for_planning(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
) -> None:
    registry, workspace_id, root, _, _ = workspace
    directory = root / "lumon" / "flows"
    directory.mkdir()
    legacy = directory / "test-case-generation.md"
    legacy.write_text(
        '---\nid = "test-case-generation"\nname = "Test case generation"\n'
        'brief = "Plan test cases"\n---\n\nLegacy guidance for case planning.\n',
        encoding="utf-8",
    )
    diagram = directory / "auto-test-case-generation.puml"
    client = TestClient(
        create_app(DashboardService(registry=registry, state_root=registry.layout.root))
    )
    path = f"/api/workspaces/{workspace_id}/auto-test/workflow"
    opened = client.get(path).json()
    assert not opened["saved"] and opened["source"].startswith("@startuml")
    assert not diagram.exists()

    plan = PlannedTest(plan=_plan(_case("Save draft")), web=None, ios=None)
    runner = Mock(spec=CodexTestRunner)
    runner.turn = AsyncMock(return_value=plan.model_dump_json())
    planner = CasePlanner(runner)
    issue = JiraIssue(_KEY, "Save draft", _REQUIREMENT)
    asyncio.run(planner.generate(root, _settings(), issue, Sources(root, "diagram")))
    assert "认领 Jira 卡片" in runner.turn.await_args_list[-1].kwargs["instructions"]
    assert "Legacy guidance for case planning." not in runner.turn.await_args_list[-1].args[0]

    invalid = "@startuml\n!include other.puml\nAlice -> Bob: Draft cases\n@enduml\n"
    assert client.post(path + "/validate", json={"source": invalid}).is_error
    assert client.put(path, json={"source": invalid, "revision": opened["revision"]}).is_error
    assert not diagram.exists()

    source = "@startuml\n' Editor comment\nAlice -> Bob: Group cases by behavior\n@enduml\n"
    assert client.post(path + "/validate", json={"source": source}).status_code == 204
    saved = client.put(path, json={"source": source, "revision": opened["revision"]})
    assert saved.status_code == 200
    assert client.get(path).json() == saved.json()
    assert saved.json()["saved"] and diagram.read_text(encoding="utf-8") == source
    assert client.put(path, json={"source": source, "revision": opened["revision"]}).is_error

    asyncio.run(planner.generate(root, _settings(), issue, Sources(root, "diagram")))
    instructions = runner.turn.await_args_list[-1].kwargs["instructions"]
    assert "@startuml\nAlice -> Bob: Group cases by behavior\n@enduml\n" in instructions
    assert "Editor comment" not in instructions
    assert "Legacy guidance for case planning." not in runner.turn.await_args_list[-1].args[0]
    assert "Legacy guidance for case planning." in legacy.read_text(encoding="utf-8")


def test_ios_computer_use_checks_the_owned_app_and_exact_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root: dict[str, object] = {
        "pid": 123,
        "frame": {"x": 0, "y": 0, "width": 400, "height": 800},
        "children": [
            {
                "AXUniqueId": "draft-status",
                "AXLabel": "Saved",
                "frame": {"width": 100, "height": 40},
            }
        ],
    }
    commands: list[tuple[str, ...]] = []

    async def fake_command(arguments: tuple[str, ...], **options: object) -> bytes:
        commands.append(arguments)
        if "describe-ui" in arguments:
            return json.dumps([root]).encode()
        if "screenshot" in arguments:
            Path(arguments[-1]).write_bytes(_PNG)
        return b""

    monkeypatch.setattr("lumon.auto_test.ios_computer.command", fake_command)
    computer = IosComputerUse(tmp_path / "xcodebuildmcp", tmp_path / "axe", "fixture-device")
    screen = IosScreen(computer, 123, tmp_path)
    check = _case("Save draft", "ios", selector="draft-status").checks[0]

    async def run() -> None:
        assert await screen.observe(check) == (True, True, "Saved")
        label_check = check.model_copy(update={"selector": "Saved"})
        assert await screen.observe(label_check) == (True, True, "Saved")
        await screen.setup((TargetSetup(action="click", selector="Saved"),))
        assert any("--label" in argv for argv in commands)
        assert await screen.screenshot() == _PNG
        children = cast(list[object], root["children"])
        children.append(children[0])
        with pytest.raises(PreflightError, match="more than one element"):
            await screen.observe(check)
        children.pop()
        root["frame"] = {}
        with pytest.raises(PreflightError, match="invalid bounds"):
            await screen.observe(check)
        root["frame"] = {"x": 0, "y": 0, "width": 400, "height": 800}
        root["pid"] = 456
        with pytest.raises(PreflightError, match="foreground"):
            await screen.observe(check)

    asyncio.run(run())


def test_ios_computer_use_prepares_a_pinned_tool_and_scopes_the_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = tmp_path / "xcodebuildmcp"
    (package / "build").mkdir(parents=True)
    (package / "bundled").mkdir()
    executable = package / "build" / "cli.js"
    executable.touch()
    (package / "bundled" / "axe").touch()
    (package / "package.json").write_text('{"name":"xcodebuildmcp","version":"2.7.0"}')
    call = AsyncMock(return_value=str(executable).encode())

    def find_npx(name: str) -> str:
        assert name == "npx"
        return "/usr/bin/npx"

    monkeypatch.setattr("lumon.auto_test.ios_computer.shutil.which", find_npx)
    monkeypatch.setattr("lumon.auto_test.ios_computer.command", call)

    computer = asyncio.run(prepare_ios_computer_use("fixture-device"))
    assert computer.axe == package / "bundled" / "axe"
    assert call.await_args is not None
    assert "--package=xcodebuildmcp@2.7.0" in call.await_args.args[0]
    server = computer.server_config()
    assert server["env"] == {
        "XCODEBUILDMCP_SIMULATOR_ID": "fixture-device",
        "XCODEBUILDMCP_ENABLED_WORKFLOWS": "ui-automation",
        "XCODEBUILDMCP_SENTRY_DISABLED": "true",
    }
    assert "session_set_defaults" not in cast(list[str], server["enabled_tools"])


def test_ios_account_setup_sends_values_only_through_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    received = tmp_path / "input"
    arguments = tmp_path / "arguments"
    axe = tmp_path / "fake-axe"
    axe.write_text(
        f"#!{sys.executable}\n"
        "import sys\n"
        "from pathlib import Path\n"
        f"Path({str(received)!r}).write_bytes(sys.stdin.buffer.read())\n"
        f"Path({str(arguments)!r}).write_text(repr(sys.argv))\n"
    )
    axe.chmod(0o700)
    commands: list[tuple[str, ...]] = []
    root = {
        "pid": 123,
        "frame": {"x": 0, "y": 0, "width": 400, "height": 800},
        "children": [
            {"AXUniqueId": "username", "frame": {"x": 0, "y": 0, "width": 100, "height": 40}}
        ],
    }

    async def fake_command(argv: tuple[str, ...], **options: object) -> bytes:
        commands.append(argv)
        return json.dumps([root]).encode() if "describe-ui" in argv else b""

    monkeypatch.setattr("lumon.auto_test.ios_computer.command", fake_command)
    screen = IosScreen(IosComputerUse(tmp_path / "mcp", axe, "fixture-device"), 123, tmp_path)
    step = TargetSetup(action="fill", selector="username", environment_variable="LUMON_QA_USERNAME")
    fake_account = "fixture-account"
    asyncio.run(screen.setup((step,), credentials={"LUMON_QA_USERNAME": fake_account}))
    assert received.read_text() == fake_account
    assert fake_account not in arguments.read_text()
    assert all(fake_account not in arg for argv in commands for arg in argv)
    assert "--stdin" in arguments.read_text()
    with pytest.raises(PreflightError, match="US keyboard"):
        asyncio.run(screen.setup((step,), credentials={"LUMON_QA_USERNAME": "测试"}))


def test_ios_test_app_starts_on_a_fresh_owned_simulator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _settings().ios
    assert target is not None
    computer = IosComputerUse(tmp_path / "mcp", tmp_path / "axe", "fixture-device")
    build = IosBuild(target, tmp_path / "Fixture.app", "fixture-device", computer)
    commands: list[tuple[str, ...]] = []

    async def fake_command(argv: tuple[str, ...], **options: object) -> bytes:
        commands.append(argv)
        return f"{target.bundle_id}: 123".encode() if "launch" in argv else b""

    monkeypatch.setattr("lumon.auto_test.runtime.command", fake_command)
    assert asyncio.run(_start_ios_app(build)) == 123
    assert [argv[2] for argv in commands] == [
        "shutdown",
        "erase",
        "bootstatus",
        "install",
        "launch",
    ]
    assert all("fixture-device" in argv for argv in commands)


def test_ios_step_uses_the_scoped_computer_use_skill(tmp_path: Path) -> None:
    computer = IosComputerUse(tmp_path / "xcodebuildmcp", tmp_path / "axe", "fixture-device")
    screen = IosScreen(computer, 123, tmp_path)
    screen.screenshot = AsyncMock(return_value=_PNG)
    recording = Recording(screen, tmp_path / "fixture.mp4", time.monotonic())
    runner = Mock(spec=CodexTestRunner)
    runner.turn = AsyncMock(return_value='{"status":"performed"}')

    asyncio.run(auto_test._operate(runner, recording, "Tap the button"))  # pyright: ignore[reportPrivateUsage]
    arguments = runner.turn.await_args
    assert arguments.args[1] is None
    server = arguments.kwargs["computer_use"]
    assert server["env"]["XCODEBUILDMCP_SIMULATOR_ID"] == "fixture-device"
    assert "touch" in server["enabled_tools"]
    assert "session_set_defaults" not in server["enabled_tools"]
    assert "computer-use skill" in arguments.kwargs["instructions"]


def test_dashboard_groups_jira_issues_before_limiting_history(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
) -> None:
    registry, workspace_id, _, _, _ = workspace
    store = auto_test.AutoTestService(registry).store(workspace_id)
    started = datetime(2026, 11, 25, tzinfo=UTC)
    original = RunReceipt(
        run_id=uuid4(),
        workspace_id=workspace_id,
        jira_site=_JIRA,
        issue_key=_KEY,
        issue_title="Save draft",
        started_at=started,
        finished_at=started + timedelta(seconds=20),
        status="blocked",
        phase="finished",
    )
    other_site = original.model_copy(update={"run_id": uuid4(), "jira_site": "other.atlassian.net"})
    store.save(original)
    store.save(other_site)
    latest = original
    for minute in range(1, 34):
        latest = original.model_copy(
            update={
                "run_id": uuid4(),
                "started_at": started + timedelta(minutes=minute),
                "finished_at": started + timedelta(minutes=minute, seconds=20),
                "status": "completed",
            }
        )
        store.save(latest)

    dashboard = DashboardService(registry=registry, state_root=registry.layout.root)
    path = f"/api/workspaces/{workspace_id}/auto-test/runs"
    with TestClient(create_app(dashboard)) as client:
        assert len(client.get(path).json()["runs"]) == 30
        history = client.get(path, params={"group_by_issue": True}).json()
        assert [(run["run_id"], run["attempt_count"]) for run in history["runs"]] == [
            (str(latest.run_id), 34),
            (str(other_site.run_id), 1),
        ]
        assert history["runs"][0]["status"] == "completed"
        assert history["attempts"] == []
        selected = client.get(
            path, params={"group_by_issue": True, "issue_run_id": str(original.run_id)}
        ).json()
        attempts = selected["attempts"]
        assert len(attempts) == 34
        assert attempts[0]["run_id"] == str(latest.run_id)
        assert attempts[-1]["run_id"] == str(original.run_id)
        assert attempts[-1]["status"] == "blocked" and attempts[-1]["finished_at"]
        assert all(run["jira_site"] == _JIRA for run in attempts)


def test_dashboard_settings_are_workspace_scoped_and_poll_is_off(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
) -> None:
    registry, workspace_id, _, _, _ = workspace
    dashboard = DashboardService(registry=registry, state_root=registry.layout.root)
    client = TestClient(create_app(dashboard))
    prefix = f"/api/workspaces/{workspace_id}/auto-test"
    initial = client.get(prefix + "/settings")
    assert initial.status_code == 200
    assert initial.json()["enabled"] is False
    assert initial.json()["schedule_expression"] == "*/5 * * * *"
    body = _settings(enabled=False).model_dump(mode="json")
    body["qa_origins"] = ["https://qa.example.test"]
    body["qa_environments"] = {"uat": ["https://uat.example.test"]}
    external = client.put(
        prefix + "/settings", headers={"Origin": "https://example.net"}, json=body
    )
    assert external.status_code == 403
    updated = client.put(prefix + "/settings", json=body)
    assert updated.status_code == 200 and updated.json()["trigger_jql"] == _QA_JQL
    for internal in ("web", "ios", "qa_origins", "qa_environments", "backends", "model"):
        assert internal not in updated.json()
    profile = dashboard.settings_store.path_for(workspace_id)
    profile.write_text(
        profile.read_text().replace("[auto_test]\n", '[auto_test]\nmodel = "old-model"\n')
    )
    assert client.get(prefix + "/settings").json() == updated.json()
    assert client.put(prefix + "/settings", json={"model": "example-model"}).status_code == 422
    jira = {
        "jira_site": "qa-example.atlassian.net",
        "jira_project": "QA",
        "trigger_jql": "project = QA",
    }
    jira_saved = client.put(prefix + "/settings", json=jira)
    assert jira_saved.status_code == 200
    assert jira_saved.json() == {**updated.json(), **jira}
    stored = auto_test.AutoTestService(registry).settings_store.load(workspace_id).auto_test
    assert stored.trigger_jql == "project = QA"
    assert "old-model" not in profile.read_text()
    assert stored.web == _settings().web and stored.ios == _settings().ios
    assert stored.qa_origins == ("https://qa.example.test",)
    assert stored.qa_environments == {"uat": ("https://uat.example.test",)}
    assert client.get(f"/api/workspaces/{uuid4()}/auto-test/settings").status_code == 404
    assert client.get(prefix + "/runs").json() == {"runs": [], "poll": None, "starting": False}
    assert asyncio.run(auto_test.AutoTestService(registry).poll(workspace_id)).status == "disabled"


def test_platform_profiles_round_trip_and_stale_edits(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    service = DashboardService(registry=registry, state_root=registry.layout.root)
    client = TestClient(create_app(service))
    runner_profile = service.settings_store.raw_snapshot(workspace_id)
    path = f"/api/workspaces/{workspace_id}/auto-test/settings"
    first = client.get(path).json()
    assert first["registered_repositories"] == ["app"]
    environments = [
        {"name": "DEV", "kind": "development", "startup_command": "yarn start"},
        {"name": "SIT", "kind": "test", "description": "Integration"},
    ]
    platforms = [
        {"name": "Portal", "platform": "web", "repository": "app", "environments": environments},
        {"name": "Mobile", "platform": "ios", "repository": "app", "environments": environments},
    ]
    headers = {"If-Match": f'"{first["platforms_version"]}"'}
    saved = client.put(path, json={"platforms": platforms}, headers=headers)
    assert saved.status_code == 200
    assert service.settings_store.raw_snapshot(workspace_id) == runner_profile
    assert client.get(path).json()["platforms"] == saved.json()["platforms"]
    assert client.put(path, json={"platforms": []}, headers=headers).is_error
    assert client.put(path, json={"platforms": [platforms[0], platforms[0]]}).status_code == 422
    assert client.put(
        path, json={"platforms": [{**platforms[0], "repository": "missing"}]}
    ).is_error
    before_schedule = client.put(path, json={"trigger_jql": "project = DEMO"}).json()
    assert before_schedule["platforms"] == saved.json()["platforms"]

    def fail_schedule(*_args: object) -> None:
        raise PreflightError("Scheduler unavailable.")

    monkeypatch.setattr("lumon.dashboard.auto_test_routes.AutoTestScheduler.apply", fail_schedule)
    failed = client.put(
        path,
        json={"schedule_expression": "*/10 * * * *", "platforms": []},
        headers={"If-Match": f'"{before_schedule["platforms_version"]}"'},
    )
    assert failed.is_error
    assert client.get(path).json() == before_schedule


def test_jira_status_settings_round_trip_and_reject_overlapping_targets(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
) -> None:
    registry, workspace_id, _, _, _ = workspace
    service = DashboardService(registry=registry, state_root=registry.layout.root)
    client = TestClient(create_app(service))
    path = f"/api/workspaces/{workspace_id}/auto-test/settings"
    defaults = client.get(path).json()
    assert (defaults["qa_status"], defaults["blocked_status"]) == ("IN QA", "Block")
    saved = client.put(path, json={"qa_status": " Verifying ", "blocked_status": "Waiting on QA"})
    assert saved.status_code == 200
    assert client.get(path).json() == saved.json()
    profile = service.settings_store.load(workspace_id)
    assert (profile.auto_test.qa_status, profile.auto_test.blocked_status) == (
        "Verifying",
        "Waiting on QA",
    )
    assert client.put(path, json={"blocked_status": "verifying"}).is_error
    assert client.put(path, json={"qa_status": ""}).status_code == 422
    assert client.put(path, json={"blocked_status": "Needs\nInput"}).status_code == 422
    assert client.get(path).json() == saved.json()


def test_login_profile_without_password_round_trips_and_supplies_qa_username(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    dashboard = DashboardService(registry=registry, state_root=registry.layout.root)
    client = TestClient(create_app(dashboard))
    path = f"/api/workspaces/{workspace_id}/auto-test/settings"
    username = "fixture.admin"
    platforms = [
        {
            "name": "Portal",
            "platform": "web",
            "repository": "app",
            "environments": [
                {
                    "name": "DEV",
                    "kind": "development",
                    "accounts": [{"username": username}],
                }
            ],
        }
    ]
    saved = client.put(path, json={"platforms": platforms})
    assert saved.status_code == 200
    reopened = client.get(path).json()
    assert reopened == saved.json()
    account = reopened["platforms"][0]["environments"][0]["accounts"][0]
    assert account["username"] == username
    assert account["note"] == ""
    assert account["credential_id"] is None and account["password"] is None

    settings = AutoTestSettings(
        platforms=dashboard.settings_store.load_test_platforms(workspace_id).platforms
    )
    screen = FixtureScreen()
    fill = AsyncMock()
    monkeypatch.setattr(screen, "setup_step", fill)
    username_step = TargetSetup(
        action="fill", selector="#user", environment_variable=account["username_variable"]
    )
    target = WebTarget(repository="app", output="dist", setup=(username_step,))
    steps, credentials = web_login_setup(settings, target, "QA-1-1-1")
    asyncio.run(screen.setup(steps, credentials=credentials))
    fill.assert_awaited_once_with(username_step, username)

    password_variable = account["password_variable"]
    monkeypatch.setenv(password_variable, "fixture-environment-value")
    password_step = TargetSetup(
        action="fill", selector="#password", environment_variable=password_variable
    )
    target = target.model_copy(update={"setup": (password_step,)})
    steps, credentials = web_login_setup(settings, target, "QA-1-1-1")
    with pytest.raises(PreflightError, match="A configured QA account value is unavailable"):
        asyncio.run(screen.setup(steps, credentials=credentials))
    fill.assert_awaited_once()


def test_saved_login_password_is_write_only_and_reused_for_qa_setup(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    dashboard = DashboardService(registry=registry, state_root=registry.layout.root)
    store = dashboard.settings_store
    client = TestClient(create_app(dashboard))
    path = f"/api/workspaces/{workspace_id}/auto-test/settings"
    password = "  fixture-passphrase %  "
    username = "fixture.admin"
    account = {"note": "Manage drafts", "username": "", "password": password}
    platforms = [
        {
            "name": "Portal",
            "platform": "web",
            "repository": "app",
            "environments": [
                {
                    "name": "DEV",
                    "kind": "development",
                    "accounts": [account],
                }
            ],
        }
    ]
    invalid = client.put(path, json={"platforms": platforms})
    assert invalid.status_code == 422 and password not in invalid.text

    account["username"] = username
    saved = client.put(path, json={"platforms": platforms})
    assert saved.status_code == 200 and password not in saved.text
    sidecar = store.path_for(workspace_id).with_name("auto-test-platforms.json")
    legacy = json.loads(sidecar.read_text())
    legacy_env = legacy["platforms"][0]["environments"][0]
    legacy_account = legacy_env["accounts"][0]
    legacy_account["name"] = legacy_account.pop("note")
    legacy_env["selected_account"] = legacy_account["name"]
    sidecar.write_text(json.dumps(legacy))

    public = client.get(path)
    assert public.json() == saved.json() and password not in public.text
    public_profiles = public.json()["platforms"]
    public_env = public_profiles[0]["environments"][0]
    public_account = public_env["accounts"][0]
    assert public_account["username"] == username and public_account["password"] is None
    assert public_account["note"] == "Manage drafts" and "name" not in public_account
    assert "selected_account" not in public_env and "source" not in public_account
    assert public_account["credential_id"]
    assert sidecar.stat().st_mode & 0o777 == 0o600
    assert store.raw_snapshot(workspace_id) is None

    old_version = public.json()["platforms_version"]
    public_profiles[0]["name"] = "Renamed portal"
    renamed = client.put(
        path, json={"platforms": public_profiles}, headers={"If-Match": f'"{old_version}"'}
    )
    assert renamed.status_code == 200 and password not in renamed.text
    settings = AutoTestSettings(platforms=store.load_test_platforms(workspace_id).platforms)
    planner_metadata = json.dumps(planner_platform_context(settings))
    assert username not in planner_metadata and password not in planner_metadata

    screen = FixtureScreen()
    fill = AsyncMock()
    monkeypatch.setattr(screen, "setup_step", fill)
    username_variable = public_account["username_variable"]
    password_variable = public_account["password_variable"]
    monkeypatch.setenv(password_variable, "fixture-fallback")
    steps = (
        TargetSetup(action="fill", selector="#user", environment_variable=username_variable),
        TargetSetup(action="fill", selector="#password", environment_variable=password_variable),
    )
    target = WebTarget(repository="app", output="dist", setup=steps)
    steps, credentials = web_login_setup(settings, target, "QA-1-1-1")
    asyncio.run(screen.setup(steps, credentials=credentials))
    assert [invocation.args[1] for invocation in fill.await_args_list] == [username, password]
    assert "selected_account" not in sidecar.read_text()

    renamed_version = renamed.json()["platforms_version"]
    public_account["password"] = "fixture-replacement"
    rotated = client.put(
        path, json={"platforms": public_profiles}, headers={"If-Match": f'"{renamed_version}"'}
    )
    assert rotated.status_code == 200 and rotated.json()["platforms_version"] != renamed_version
    assert public_account["password"] not in rotated.text
    assert password not in sidecar.read_text()


def test_web_cases_use_the_planner_account_choice_in_each_fresh_session(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    service = _service(registry, workspace_id, FakeJira())
    local = service.settings_store.load(workspace_id)
    steps = (
        TargetSetup(action="fill", selector="#user", environment_variable=QA_USERNAME_VARIABLE),
        TargetSetup(action="fill", selector="#password", environment_variable=QA_PASSWORD_VARIABLE),
    )
    target = WebTarget(repository="app", output="dist", environment="development", setup=steps)
    settings = local.auto_test.model_copy(update={"web": target})
    service.settings_store.save(replace(local, auto_test=settings))
    manager = SavedLoginProfile(
        username="fixture.manager", password=SecretStr("fixture-1"), note="Can approve drafts"
    )
    viewer = SavedLoginProfile(
        username="fixture.viewer", password=SecretStr("fixture-2"), note="Read-only access"
    )
    dev = PlatformEnvironment(name="DEV", kind="development", accounts=(manager, viewer))
    uat = PlatformEnvironment(name="UAT", kind="uat", accounts=(manager,))
    profile = PlatformProfile(
        name="Portal", platform="web", repository="app", environments=(dev, uat)
    )
    service.settings_store.save_test_platforms(
        workspace_id, AutoTestPlatformSettings(platforms=(profile,))
    )
    cases = tuple(
        _case(title).model_copy(update={"web_login_account": reference})
        for title, reference in (
            ("Approver case", "QA-1-1-1"),
            ("Viewer case", "QA-1-1-2"),
            ("Guest case", None),
            ("Account from another environment", "QA-1-2-1"),
            ("Required role unavailable", "unavailable"),
        )
    )
    reply = PlannedTest(plan=_plan(*cases), web=None, ios=None)
    turn = AsyncMock(return_value=reply.model_dump_json())
    monkeypatch.setattr(CodexTestRunner, "require_ready", AsyncMock())
    monkeypatch.setattr(CodexTestRunner, "turn", turn)
    monkeypatch.setattr(auto_test, "_operate", AsyncMock())

    async def build(self: Runtime, platform: Platform, *, choice: object = None) -> str:
        self.web = WebBuild(target, cast(Browser, Mock(spec=Browser)), "http://127.0.0.1", ())
        return "fixture build"

    logins: list[tuple[str, ...]] = []

    @asynccontextmanager
    async def recording(
        build: WebBuild,
        path: Path,
        setup: tuple[TargetSetup, ...],
        credentials: Mapping[str, str],
    ) -> AsyncGenerator[Recording]:
        screen = FixtureScreen()
        fill = AsyncMock()
        monkeypatch.setattr(screen, "setup_step", fill)
        await screen.setup(setup, credentials=credentials)
        logins.append(tuple(call.args[1] for call in fill.await_args_list))
        yield Recording(screen, path, time.monotonic())
        path.write_bytes(b"fixture recording" * 20)

    monkeypatch.setattr(Runtime, "build", build)
    monkeypatch.setattr("lumon.auto_test.runtime._web_recording", recording)
    receipt = asyncio.run(service.poll(workspace_id))
    assert receipt.run_id is not None
    run = service.store(workspace_id).load(receipt.run_id)
    assert [result.status for result in run.results] == [
        "passed",
        "passed",
        "passed",
        "blocked",
        "blocked",
    ]
    assert logins == [("fixture.manager", "fixture-1"), ("fixture.viewer", "fixture-2"), ()]
    assert turn.await_count == 1
    prompt = turn.await_args_list[0].args[0]
    assert "Can approve drafts" in prompt and "Read-only access" in prompt
    assert "fixture.manager" not in prompt and "fixture-1" not in prompt
    assert "fixture.viewer" not in prompt and "fixture-2" not in prompt


def test_ios_cases_use_the_planner_account_choice_in_each_fresh_session(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    service = _service(registry, workspace_id, FakeJira())
    local = service.settings_store.load(workspace_id)
    assert local.auto_test.ios is not None
    setup = (
        TargetSetup(action="fill", selector="username", environment_variable=QA_USERNAME_VARIABLE),
        TargetSetup(action="fill", selector="password", environment_variable=QA_PASSWORD_VARIABLE),
    )
    target = local.auto_test.ios.model_copy(
        update={"build": (("cp", "config.dev.js", "config.js"),), "setup": setup}
    )
    settings = local.auto_test.model_copy(update={"ios": target})
    service.settings_store.save(replace(local, auto_test=settings))
    manager = SavedLoginProfile(
        username="fixture.manager", password=SecretStr("fixture-1"), note="Can approve drafts"
    )
    viewer = SavedLoginProfile(
        username="fixture.viewer", password=SecretStr("fixture-2"), note="Read-only access"
    )
    dev = PlatformEnvironment(name="DEV", kind="development", accounts=(manager, viewer))
    uat = PlatformEnvironment(name="UAT", kind="uat", accounts=(manager,))
    profile = PlatformProfile(name="App", platform="ios", repository="app", environments=(dev, uat))
    service.settings_store.save_test_platforms(
        workspace_id, AutoTestPlatformSettings(platforms=(profile,))
    )
    cases = tuple(
        _case(title, "ios").model_copy(update={"ios_login_account": reference})
        for title, reference in (
            ("Approver case", "QA-1-1-1"),
            ("Viewer case", "QA-1-1-2"),
            ("Guest case", None),
            ("Account from another environment", "QA-1-2-1"),
        )
    )
    reply = PlannedTest(plan=_plan(*cases), web=None, ios=None)
    turn = AsyncMock(return_value=reply.model_dump_json())
    monkeypatch.setattr(CodexTestRunner, "require_ready", AsyncMock())
    monkeypatch.setattr(CodexTestRunner, "turn", turn)
    monkeypatch.setattr(auto_test, "_operate", AsyncMock())

    async def build(self: Runtime, platform: Platform, *, choice: object = None) -> str:
        self.ios = IosBuild(target, self.directory / target.app, "fixture-device", Mock())
        return "fixture build"

    logins: list[tuple[str, ...]] = []

    @asynccontextmanager
    async def recording(
        build: IosBuild,
        path: Path,
        steps: tuple[TargetSetup, ...],
        credentials: Mapping[str, str],
    ) -> AsyncGenerator[Recording]:
        screen = FixtureScreen()
        fill = AsyncMock()
        monkeypatch.setattr(screen, "setup_step", fill)
        await screen.setup(steps, credentials=credentials)
        logins.append(tuple(call.args[1] for call in fill.await_args_list))
        yield Recording(screen, path, time.monotonic())
        path.write_bytes(b"fixture recording" * 20)

    monkeypatch.setattr(Runtime, "build", build)
    monkeypatch.setattr("lumon.auto_test.runtime._ios_recording", recording)
    receipt = asyncio.run(service.poll(workspace_id))
    assert receipt.run_id is not None
    run = service.store(workspace_id).load(receipt.run_id)
    assert [result.status for result in run.results] == ["passed", "passed", "passed", "blocked"]
    assert logins == [("fixture.manager", "fixture-1"), ("fixture.viewer", "fixture-2"), ()]
    prompt = turn.await_args_list[0].args[0]
    assert "Can approve drafts" in prompt and "Read-only access" in prompt
    assert "fixture.manager" not in prompt and "fixture-1" not in prompt
    assert "fixture.viewer" not in prompt and "fixture-2" not in prompt


def test_ios_login_accounts_require_a_known_matching_environment() -> None:
    target = _settings().ios
    assert target is not None
    setup = (
        TargetSetup(action="fill", selector="username", environment_variable=QA_USERNAME_VARIABLE),
    )
    account = SavedLoginProfile(username="fixture.user", note="Tester")
    dev = PlatformEnvironment(name="DEV", kind="development", accounts=(account,))
    profile = PlatformProfile(name="App", platform="ios", repository="app", environments=(dev,))
    settings = _settings().model_copy(update={"platforms": (profile,)})
    target = target.model_copy(update={"setup": setup})

    with pytest.raises(PreflightError, match="confirm the iOS environment"):
        ios_login_setup(settings, target, "QA-1-1-1")
    assert ios_login_setup(settings, target, None) == ((), {})

    target = target.model_copy(update={"build": (("cp", "settings.dev.ts", "settings.ts"),)})
    assert ios_environment(target) == "development"
    steps, credentials = ios_login_setup(settings, target, "QA-1-1-1")
    assert steps == setup
    assert credentials[QA_USERNAME_VARIABLE] == "fixture.user"


def test_sequence_grammar_and_diagnostics() -> None:
    from lumon.auto_test.workflow import validate_workflow

    source = """@startuml
Alice -> Bob: Start
par branch
Alice ->>+ Bob: Work
else other
note over Alice, Bob
Safe note body
end note
note over "Service: API"
'quoted' body
end note
end
activate Bob
return done
autonumber resume
== Finish ==
@enduml"""
    assert validate_workflow(source) == source
    for statement, message in (
        ("else branch", "else"),
        ("end", "Unmatched"),
        ("end note", "Unmatched"),
        ("!include x", "preprocessing directives"),
        ("note over Alice\n!include x\nend note", "preprocessing directives"),
        ("note over Alice\ntext", "Unclosed note"),
        ("note over Alice\nend rnote", "Mismatched"),
        ("alt branch", "Unclosed sequence"),
        ("note over Alice\n<img src=x>\nend note", "Images and preprocessing"),
    ):
        with pytest.raises(InvalidInputError, match=message):
            validate_workflow(f"@startuml\nAlice -> Bob: Start\n{statement}\n@enduml")


def test_workflow_reset_checks_revision(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
) -> None:
    registry, workspace_id, _, _, _ = workspace
    client = TestClient(
        create_app(DashboardService(registry=registry, state_root=registry.layout.root))
    )
    path = f"/api/workspaces/{workspace_id}/auto-test/workflow"
    default = client.get(path).json()
    saved = client.put(
        path, json={"source": "@startuml\nA -> B: Test\n@enduml", "revision": default["revision"]}
    ).json()
    assert client.delete(path, params={"revision": default["revision"]}).is_error
    restored = client.delete(path, params={"revision": saved["revision"]})
    assert restored.status_code == 200
    assert restored.json() == default


def test_plan_rejects_unanchored_negative_checks() -> None:
    case = _case("Save draft")
    negative = case.checks[0].model_copy(update={"operator": "not_visible"})
    with pytest.raises(PreflightError, match="positive anchor"):
        validate_plan(
            _plan(case.model_copy(update={"checks": (negative,)})),
            JiraIssue(_KEY, "Save draft", _REQUIREMENT),
        )


def test_planner_corrects_unanchored_checks(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
) -> None:
    _, _, root, _, _ = workspace
    case = _case("Save draft")
    good = PlannedTest(plan=_plan(case), web=None, ios=None)
    negative = case.checks[0].model_copy(update={"operator": "not_visible"})
    bad = good.model_copy(update={"plan": _plan(case.model_copy(update={"checks": (negative,)}))})
    runner = Mock(spec=CodexTestRunner)
    runner.turn = AsyncMock(side_effect=[bad.model_dump_json(), good.model_dump_json()])
    planned = asyncio.run(
        CasePlanner(runner).generate(
            root, _settings(), JiraIssue(_KEY, "Save draft", _REQUIREMENT), Sources(root, "anchor")
        )
    )
    assert planned.plan == good.plan
    assert "positive anchor" in runner.turn.await_args_list[1].args[0]
    assert [call.kwargs["timeout"] for call in runner.turn.await_args_list] == [7200, 7200]


def test_planner_platform_context_omits_credentials_and_commands() -> None:
    from lumon.auto_test.config import LoginProfile, PlatformEnvironment, PlatformProfile

    env = PlatformEnvironment(
        name="Test",
        kind="test",
        description="QA",
        startup_command="do not run",
        accounts=(
            LoginProfile(
                note="Tester",
                username_variable="LUMON_QA_USERNAME",
                password_variable="LUMON_QA_PASSWORD",
            ),
        ),
    )
    profile = PlatformProfile(name="Web", platform="web", repository="app", environments=(env,))
    settings = AutoTestSettings(platforms=(profile,))
    context = planner_platform_context(settings)
    assert context[0]["environments"] == [
        {"name": "Test", "kind": "test", "login_accounts": [{"id": "QA-1-1-1", "note": "Tester"}]}
    ]
    assert "LUMON_QA_" not in str(context)
    assert "do not run" not in str(context)


def test_step_prompt_is_scoped_to_current_action(tmp_path: Path) -> None:
    case = _case("Save draft").model_copy(
        update={
            "test_data": "Synthetic user",
            "steps": (
                Step(platform="web", action="Open form"),
                Step(platform="web", action="Save"),
                Step(platform="web", action="Close"),
            ),
        }
    )
    runner = Mock(spec=CodexTestRunner)
    runner.turn = AsyncMock(return_value='{"status":"blocked"}')
    recording = Recording(FixtureScreen(), tmp_path / "video.webm", 0)
    with pytest.raises(PreflightError, match="step 2/3: Save"):
        asyncio.run(auto_test._operate(runner, recording, "Save", case, 2))  # pyright: ignore[reportPrivateUsage]
    prompt = runner.turn.await_args.args[0]
    assert "Synthetic user" in prompt and "Step 2 of 3 (web)" in prompt
    assert "Open form" in prompt and "do not perform yet" in prompt and "Close" in prompt


def test_new_source_suffixes_preserve_restrictions(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
) -> None:
    _, _, root, remote, _ = workspace
    suffixes = (
        "mjs",
        "cjs",
        "mts",
        "cts",
        "svelte",
        "css",
        "scss",
        "strings",
        "xcstrings",
        "storyboard",
        "xib",
    )
    for suffix in suffixes:
        (remote / f"fixture.{suffix}").write_text("safe source")
    (remote / "config.json").write_text("private")
    _git(remote, "add", ".")
    _git(remote, "commit", "-qm", "add source fixtures")

    async def run() -> None:
        sources = Sources(root, "suffixes")
        try:
            for suffix in suffixes:
                assert await sources.context("app", "read", f"fixture.{suffix}") == "safe source"
            assert "outside the allowed" in await sources.context("app", "read", "config.json")
        finally:
            await sources.close()

    asyncio.run(run())


def test_runtime_requires_configured_platform_repository(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
) -> None:
    from lumon.auto_test.config import PlatformEnvironment, PlatformProfile

    _, _, root, _, _ = workspace
    profile = PlatformProfile(
        name="Web",
        platform="web",
        repository="app",
        environments=(PlatformEnvironment(name="DEV", kind="development"),),
    )
    settings = AutoTestSettings(platforms=(profile,))
    choice = WebChoice(
        repository="other",
        environment="development",
        directory=".",
        script=None,
        output="missing",
        base_path="/",
        start_path="/",
    )

    async def run() -> None:
        sources = Sources(root, "platform-choice")
        try:
            async with AsyncExitStack() as stack:
                runtime = Runtime(settings, sources, root / "build", stack)
                with pytest.raises(PreflightError, match="not configured"):
                    await runtime.build("web", choice=choice)
                with pytest.raises(PreflightError, match="static Web target has no index"):
                    await runtime.build(
                        "web", choice=choice.model_copy(update={"repository": "app"})
                    )
                assert sources.revisions[0].repository == "app"
        finally:
            await sources.close()

    asyncio.run(run())
