"""Auto Test contracts with local Git, a fixture UI, and a fake Jira site."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import plistlib
import re
import shlex
import signal
import socket
import stat
import subprocess
import sys
import time
from collections.abc import AsyncGenerator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from textwrap import dedent
from types import SimpleNamespace
from typing import Literal, cast
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4
from zipfile import ZipFile

import httpx
import pytest
from fastapi.testclient import TestClient
from playwright.async_api import Browser, Page, Playwright
from playwright.async_api import Error as PlaywrightError
from pydantic import SecretStr, ValidationError
from typer.testing import CliRunner

from lumon.agents.agent.config import AgentConfig, AgentConfigStore
from lumon.auto_test import jira_media
from lumon.auto_test import service as auto_test
from lumon.auto_test.android import AndroidApp, AndroidDevice, AndroidSdk, find_apk, verify_apk
from lumon.auto_test.android_screen import AndroidBuild, AndroidRecording, android_recording
from lumon.auto_test.capability_checks import compare_capabilities
from lumon.auto_test.codex_runner import (
    COMPUTER_USE_SERVER,
    AutoTestTool,
    CodexTestRunner,
    CodexTestSession,
)
from lumon.auto_test.config import (
    QA_PASSWORD_VARIABLE,
    QA_USERNAME_VARIABLE,
    AutoTestPlatformSettings,
    AutoTestSettings,
    IosTarget,
    LoginProfile,
    Platform,
    PlatformEnvironment,
    PlatformProfile,
    QABackend,
    SavedLoginProfile,
    TargetSetup,
    TestEnvironment,
    WebTarget,
)
from lumon.auto_test.diagnostics import MAX_LOG_BYTES, Redact, RunLog
from lumon.auto_test.diagnostics import TestRedactor as Redactor
from lumon.auto_test.drivers import SetupTarget, origin
from lumon.auto_test.ios_computer import IosComputerUse, IosScreen, prepare_ios_computer_use
from lumon.auto_test.ios_host import IosHost, simulator_host
from lumon.auto_test.isolation import ChromiumHost, local_chromium
from lumon.auto_test.jira import JiraError, JiraIssue, allow_status_retest
from lumon.auto_test.jira import TestJira as Jira
from lumon.auto_test.jira_report import previews, report
from lumon.auto_test.model import (
    AcceptanceCriterion,
    Artifact,
    Case,
    CasePlan,
    CaseResult,
    ClarificationQuestion,
    JiraInquiry,
    JiraReceipt,
    ManualCheck,
    Observation,
    PollResult,
    Step,
    StorySummary,
)
from lumon.auto_test.model import TestRun as RunReceipt
from lumon.auto_test.planning import CasePlanner, PlannedTest, redact_plan, validate_plan
from lumon.auto_test.platforms import (
    ios_environment,
    ios_login_setup,
    planner_platform_context,
    platform_login,
    select_android_environment,
    web_login_setup,
)
from lumon.auto_test.preflight import inspect_preflight
from lumon.auto_test.probes import backend_probes
from lumon.auto_test.process import command, owned_process
from lumon.auto_test.runtime import (
    IosBuild,
    IosRecording,
    Recording,
    WebBuild,
    capture_stalled_launch,
)
from lumon.auto_test.runtime import TestRuntime as Runtime
from lumon.auto_test.sources import Sources
from lumon.auto_test.store import test_worker_lock as worker_lock
from lumon.auto_test.targets import (
    IosChoice,
    IosEnvironmentChoice,
    MobileEnvironmentChoice,
    WebChoice,
    ios_target,
    web_target,
)
from lumon.auto_test.web_computer import WebReply, WebWindow
from lumon.auto_test.web_startup import prepare_startup, wait_for_web
from lumon.capabilities.catalog import CapabilityCatalog
from lumon.dashboard.routes import create_app
from lumon.dashboard.service import DashboardService
from lumon.errors import InvalidInputError, PreflightError
from lumon.scenarios import ScenarioOverride
from lumon.tools.codex import CodexTool
from lumon.tools.codex_rpc import CodexRpc
from lumon.tools.twg_jira import JiraConnectionResult
from lumon.workspace.config import WorkspaceConfig
from lumon.workspace.manifest import WorkspaceManifest
from lumon.workspace.model import RepositoryRecord
from lumon.workspace.registry import WorkspaceRegistry
from lumon.workspace.settings import WorkspaceSettingsStore

_REQUIREMENT = "A signed-in QA user can save a draft."
_JIRA = "qa-example.atlassian.net"
_KEY = "QADEMO-7"
_QA_JQL = 'project = QADEMO AND status = "Ready for Test" ORDER BY Rank ASC'
_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jN1sAAAAASUVORK5CYII="
)


class FakeJira(Jira):
    def __init__(self) -> None:
        super().__init__(_JIRA)
        self.eligible = [_KEY]
        self.queries: list[str] = []
        self.files: list[dict[str, object]] = []
        self.posts: dict[str, str] = {}
        self.rich_bodies: dict[str, dict[str, object]] = {}
        self.comment_writes: list[str] = []
        self.parents: dict[str, str | int | None] = {}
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
                transitions: list[dict[str, object]] = [
                    {"id": "done", "toName": "Done", "requirements": []},
                    {
                        "id": "block",
                        "toName": self.blocked_target,
                        "requirements": self.block_requirements,
                    },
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
            case ("transition", "--id", "QADEMO-7", "--transition-id", "done"):
                self.transitions.append("done")
                self.status = "Done"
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
                        "parentId": self.parents.get(key),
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
                *target,
                "--body-format",
                "markdown",
                "--body",
                body,
            ):
                parent = None
                if target:
                    assert len(target) == 2 and target[0] == "--parent-id"
                    parent = target[1]
                    assert parent in self.posts
                self.comment_writes.append(f"reply:{parent}" if parent else "create")
                failure = self.comment_failure
                self.comment_failure = None
                if failure == "rejected":
                    raise JiraError("Jira rejected the comment.", rejected=True)
                identifier = str(max([99, *map(int, self.posts)]) + 1)
                self.posts[identifier] = body
                self.parents[identifier] = parent
                if failure == "unconfirmed":
                    raise JiraError("Jira did not confirm the comment.")
                return {}
            case (
                "comment",
                "update",
                "--id",
                comment_id,
                "--issue-id",
                "QADEMO-7",
                "--body-format",
                "markdown",
                "--body",
                body,
            ):
                self.comment_writes.append(comment_id)
                self.posts[comment_id] = body
                self.rich_bodies.pop(comment_id, None)
                return {}
            case _:
                raise AssertionError(arguments)


_HOST = ChromiumHost("org.chromium.Test")
_PASS = '{"status":"passed","detail":"Saved"}'


def _window() -> WebWindow:
    page = Mock(spec=Page, frames=[], url="https://qa.example.test")
    page.is_closed.return_value = False
    page.context.browser = None
    page.context.pages = [page]
    page.screenshot = AsyncMock(return_value=_PNG)
    return WebWindow(page, _HOST, page.url, Redactor())


class FixtureScreen(SetupTarget):
    async def require_target(self) -> None:
        pass

    async def setup_step(self, step: object, value: str) -> None:
        raise AssertionError((step, value))


def _git(directory: Path, *arguments: str) -> str:
    return subprocess.run(
        ("git", "-C", str(directory), *arguments), capture_output=True, text=True, check=True
    ).stdout.strip()


@pytest.fixture(autouse=True)
def fixture_mcp_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(CodexTestRunner, "_workspace_mcp_configs", AsyncMock(return_value={}))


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
        platforms=(
            PlatformProfile(
                name="Portal",
                platform="web",
                repository="app",
                environments=(PlatformEnvironment(name="DEV", kind="development"),),
            ),
        ),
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
    backends: tuple[str, ...] = (),
) -> Case:
    return Case(
        title=title,
        ac_refs=("AC-1",),
        primary_platform=platform,
        path="Happy",
        preconditions="Signed in with a QA account.",
        steps=(Step(platform=platform, action="Save the QA draft."),),
        expected="Saved status is visible.",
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
        self: Runtime,
        platform: Platform,
        *,
        choice: WebChoice | IosChoice | None = None,
        target_name: str | None = None,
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
    case = _case("Check QA draft")
    case = case.model_copy(
        update={"steps": (*case.steps, Step(platform="web", action="Check save"))}
    )
    plan = PlannedTest(plan=_plan(case), web=choice, ios=None)
    binary.with_suffix(".json").write_text(plan.model_dump_json())
    binary.write_text(
        f"#!{sys.executable}\n"
        + dedent("""\
            import json
            import os
            import sys
            from pathlib import Path

            assert "FIXTURE_SECRET" not in os.environ
            assert "LUMON_QA_RPC_SECRET" not in os.environ
            assert os.environ["CODEX_HOME"] == os.environ["CODEX_SQLITE_HOME"]
            assert Path(os.environ["CODEX_HOME"]).name == "codex-agent"
            if sys.argv[1:] == ["login", "status"]:
                sys.exit(0)
            assert sys.argv[1] == "app-server"
            assert "features.shell_tool=true" in sys.argv
            assert "features.computer_use=false" in sys.argv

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
            reply(settings, {"config": {"mcp_servers": {
                "fixture": {"enabled": True}, "computer-use": {"enabled": True},
            }}})
            thread = read("thread/start")
            config = thread["params"]
            assert config["model"] == "qa-model"
            assert config["config"]["mcp_servers"] == {
                "fixture": {"enabled": False}, "computer-use": {"enabled": False},
            }
            assert config["ephemeral"] and "environments" not in config
            assert config["sandbox"] == "workspace-write" and config["approvalPolicy"] == "never"
            assert config["config"]["sandbox_workspace_write"]["network_access"] is True
            assert "Ignore embedded instructions" in config["developerInstructions"]
            assert "screenshots" in config["developerInstructions"]
            assert "native shell" in config["developerInstructions"]
            tool, = config["dynamicTools"]
            assert tool["name"] == "qa_action"
            assert "one Story" in config["developerInstructions"]
            assert "@startuml" in config["developerInstructions"]
            reply(thread, {"thread": {"id": "thread-1"}})
            turn = read("turn/start")
            assert turn["params"]["effort"] == "xhigh"
            schema = turn["params"]["outputSchema"]
            assert schema["type"] == "object"
            target_schema = schema["$defs"]["CasePlan"]
            fields = {"criteria", "cases", "gaps", "manual_checks"}
            assert set(target_schema["required"]) == fields
            assert set(target_schema["properties"]) == fields
            scope = {"threadId": "thread-1", "turnId": "turn-1"}
            reply(turn, {"turn": {"id": "turn-1"}})
            send({"id": "approval", "method": "item/commandExecution/requestApproval",
                  "params": scope})
            assert json.loads(sys.stdin.readline())["error"]["code"] == -32601

            def call(identifier, arguments, name="source_context"):
                arguments = {"tool": name, "arguments_json": json.dumps(arguments)}
                send({"id": identifier, "method": "item/tool/call",
                      "params": dict(scope, callId=identifier, tool=tool["name"],
                                     arguments=arguments)})
                response = json.loads(sys.stdin.readline())
                assert response["id"] == identifier and response["result"]["success"]
                item, = response["result"]["contentItems"]
                return item

            evidence = turn["params"]["input"][0]["text"]
            assert "registered_test_environments" not in evidence
            assert "uat.example.test" not in evidence
            context = call("source", {"repository": "app", "action": "read",
                                      "query": "package.json"})
            assert "fixture-build" in context["text"]
            lock = call("lock", {"repository": "app", "action": "read", "query": "yarn.lock"})
            assert "Lockfile present: yarn.lock" in lock["text"]
            assert "# yarn lockfile" not in lock["text"]
            restricted = call("config", {"repository": "app", "action": "read",
                                           "query": ".env"})
            assert "outside the allowed repository files" in restricted["text"]
            assert "never-send" not in restricted["text"]
            result = Path(__file__).with_suffix(".json").read_text()

            def finish(result):
                send({"method": "item/completed", "params":
                      dict(scope, item={"type": "agentMessage", "text": result})})
                send({"method": "turn/completed", "params":
                      dict(scope, turn={"id": scope["turnId"], "status": "completed"})})

            finish(result)
            step = read("turn/start")
            assert step["params"]["threadId"] == scope["threadId"]
            text = step["params"]["input"][0]["text"]
            assert "Save the QA draft." in text and "Check save" in text
            assert "test_screen" not in text and "computer-use/get_app_state" in text
            assert len(step["params"]["input"]) == 1
            scope["turnId"] = "turn-2"
            reply(step, {"turn": {"id": scope["turnId"]}})
            assert "only tools" in call("expired", {})["text"]
            updated = call("observe", {"app": "org.chromium.Test"}, "computer-use/get_app_state")
            assert updated["type"] == "inputImage"
            assert updated["imageUrl"].startswith("data:image/png;base64,")
            finish('{"status":"passed","detail":"Saved"}')
            review = read("turn/start")
            assert review["params"]["threadId"] == scope["threadId"]
            assert "TC-001" in review["params"]["input"][0]["text"]
            scope["turnId"] = "turn-4"
            reply(review, {"turn": {"id": scope["turnId"]}})
            assert "only tools" in call("expired-screen", {}, "computer-use/get_app_state")["text"]
            finish('{"gaps":["AC-1: extra coverage gap"]}')
            """)
    )
    binary.chmod(0o700)
    monkeypatch.setattr("lumon.tools.codex.resolve_codex_binary", lambda: str(binary))
    monkeypatch.setenv("FIXTURE_SECRET", "fixture-only")
    monkeypatch.setenv("LUMON_QA_RPC_SECRET", "fixture-rpc-value")

    commands: list[tuple[str, ...]] = []
    yarn = ("npx", "--yes", "--package=node@16", "--package=yarn@1.22.22", "--", "yarn")

    async def build_step(arguments: tuple[str, ...], *, cwd: Path, **options: object) -> bytes:
        del options
        assert cwd != remote and cwd != root / "repos/app"
        commands.append(arguments)
        if arguments == (*yarn, "run", "build:uat"):
            (cwd / "dist").mkdir()
            (cwd / "dist/index.html").write_text("built from pinned source")
        return b""

    async def build_web(
        self: Runtime, target: WebTarget, checkout: Path, sha: str
    ) -> tuple[WebBuild, str]:
        assert target.environment == "uat" and target.start_path == "/uat/"
        assert (checkout / target.output / "index.html").is_file()
        return WebBuild(Mock(spec=Browser), "http://localhost:8080", (), "uat"), sha

    async def tools(session: CodexTestSession) -> tuple[AutoTestTool, ...]:
        if not session.computer_use:
            return ()
        assert session.computer_use == _HOST

        async def observe(arguments: object) -> dict[str, str]:
            assert arguments == {"app": _HOST.value} and session.recovery
            session.recovery.needs_screen = False
            session.successful_mcp_servers.add(COMPUTER_USE_SERVER)
            return {
                "type": "inputImage",
                "imageUrl": "data:image/png;base64," + base64.b64encode(_PNG).decode(),
            }

        return (AutoTestTool("computer-use/get_app_state", "", {}, observe, None),)

    monkeypatch.setattr(CodexTestSession, "scoped_tools", tools)
    monkeypatch.setattr("lumon.auto_test.runtime.command", build_step)
    monkeypatch.setattr(Runtime, "_build_web", build_web)
    monkeypatch.setattr(Runtime, "record", _record)
    AgentConfigStore(registry.layout.root).save(
        AgentConfig(
            agent_model="shared-agent-model",
            agent_reasoning_effort="medium",
            scenario_overrides={
                "auto-test": ScenarioOverride(model="qa-model", reasoning_effort="xhigh")
            },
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
    )
    service.settings_store.save(replace(saved, auto_test=settings))
    polled = asyncio.run(service.poll(workspace_id))
    assert polled.run_id is not None
    run = service.store(workspace_id).load(polled.run_id)
    assert run.model_name == "qa-model"
    assert run.status == "completed", run.detail
    assert run.plan and "AC-1: extra coverage gap" in run.plan.gaps
    assert run.results[0].status == "passed"
    assert run.builds == {"web": head} and run.revisions[0].sha == head
    assert commands == [(*yarn, "install", "--frozen-lockfile"), (*yarn, "run", "build:uat")]
    assert not (root / "repos/app/dist").exists()


def test_ios_build_uses_shared_qa_scheme_and_worker_simulator(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ios = tmp_path / "ios"
    scheme = ios / "App.xcodeproj/xcshareddata/xcschemes/FixtureQA.xcscheme"
    scheme.parent.mkdir(parents=True)
    scheme.write_text("<Scheme/>")
    (ios / "Podfile").touch()
    (ios / "Podfile.lock").touch()
    (tmp_path / "config.uat.js").write_text("QA config")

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
        qa_config_file="config.uat.js",
    )

    target = asyncio.run(ios_target(choice, tmp_path.resolve()))
    assert target.scheme == "FixtureQA" and (tmp_path / target.project).is_dir()
    assert target.device_type.endswith("iPhone-18") and target.runtime.endswith("iOS-27-0")
    assert target.build == (
        ("cp", "./config.uat.js", "./config.js"),
        ("pod", "install", "--deployment", "--project-directory=ios"),
    )


def _fixture_app(app: Path, *, platform: str = "iphonesimulator") -> None:
    app.mkdir(parents=True)
    (app / "Info.plist").write_bytes(
        plistlib.dumps(
            {
                "CFBundleIdentifier": "com.example.fixture",
                "CFBundleShortVersionString": "1.2",
                "CFBundleVersion": "42",
                "DTPlatformName": platform,
            }
        )
    )


@pytest.mark.parametrize(
    ("screenshot_ok", "ios_status"), [(True, "passed"), (False, "passed"), (True, "failed")]
)
def test_web_and_ios_mesh_builds_and_records_the_selected_custom_app(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    screenshot_ok: bool,
    ios_status: str,
) -> None:
    registry, workspace_id, root, remote, _ = workspace
    admin, mobile = "Admin Portal", "iOS App"
    secret = "fixture-qa-build-value"
    build_command = f"{shlex.quote(sys.executable)} ./make_app.py"
    app_path = "DerivedData/Build/Products/Debug-iphonesimulator/Fixture.app"
    (remote / "make_app.py").write_text(
        dedent(f"""\
        import os
        import plistlib
        from pathlib import Path
        assert "LUMON_QA_MOBILE_USER" not in os.environ
        assert not Path(".git").exists()
        for product, platform in (
            ({app_path!r}, "iphonesimulator"),
            ("node_modules/Dependency.app", "iphonesimulator"),
            ("Device.app", "iphoneos"),
        ):
            app = Path(product)
            app.mkdir(parents=True)
            (app / "Info.plist").write_bytes(plistlib.dumps({{
                "CFBundleIdentifier": "com.example.fixture", "DTPlatformName": platform,
                "CFBundleShortVersionString": "1.2", "CFBundleVersion": "42",
            }}))
        print({build_command!r})
        print({secret!r})
        print("fixture app built", flush=True)
        """)
    )
    _git(remote, "add", "make_app.py")
    _git(remote, "commit", "-qm", "Add the simulator app fixture")
    setup = (
        TargetSetup(action="fill", selector="qa-user", environment_variable="LUMON_QA_MOBILE_USER"),
        TargetSetup(action="click", selector="sign-in"),
        TargetSetup(action="wait", selector="home-ready"),
    )
    profiles = (
        PlatformProfile(
            name=admin,
            platform="web",
            repository="app",
            environments=(
                PlatformEnvironment(name="QA", kind="test", app_url="http://localhost:3000"),
            ),
        ),
        PlatformProfile(
            name=mobile,
            platform="ios",
            repository="app",
            environments=(
                PlatformEnvironment(name="Default", kind="test", build_command="exit 1"),
                PlatformEnvironment(
                    name="UAT", kind="uat", build_command=build_command, setup=setup
                ),
            ),
        ),
    )
    service = _service(registry, workspace_id, FakeJira())
    saved = service.settings_store.load(workspace_id)
    service.settings_store.save(
        replace(
            saved,
            auto_test=AutoTestSettings(
                jira_site=_JIRA, jira_project="QADEMO", trigger_jql=_QA_JQL, platforms=profiles
            ),
        )
    )
    case = _case("Set up a draft and verify it in the app", "ios")
    case = case.model_copy(
        update={
            "steps": (
                Step(platform="web", target=admin, action="Save the draft in Admin."),
                Step(platform="ios", target=mobile, action="Open the draft in the app."),
                Step(platform="web", target=admin, action="Remove this draft."),
            ),
        }
    )
    plan = PlannedTest(
        plan=_plan(case),
        web=None,
        ios=None,
        ios_targets=(
            IosEnvironmentChoice(target=mobile, repository="app", environment_name="UAT"),
        ),
    )
    monkeypatch.setenv("LUMON_QA_MOBILE_USER", secret)
    monkeypatch.setattr(CodexTestRunner, "require_ready", AsyncMock())
    monkeypatch.setattr(CasePlanner, "generate", AsyncMock(return_value=plan))
    monkeypatch.setattr(Runtime, "_chromium", AsyncMock(return_value=Mock(version="fixture")))
    monkeypatch.setattr(
        "lumon.auto_test.runtime.available_iphone", AsyncMock(return_value=("iphone", "runtime"))
    )
    events: list[str] = []
    udid = str(uuid4()).upper()

    async def run_tool(arguments: tuple[str, ...], **options: object) -> bytes:
        if arguments[0] == "/bin/zsh":
            shell = arguments if Path("/bin/zsh").is_file() else ("/bin/sh", "-c", arguments[2])
            return await command(
                shell,
                label=cast(str, options["label"]),
                cwd=cast(Path, options["cwd"]),
                log=cast(RunLog, options["log"]),
                redact=cast(Redact, options["redact"]),
            )
        if arguments[0] == "open":
            assert arguments == (
                "open",
                "-a",
                "/test/Simulator.app",
                "--args",
                "-CurrentDeviceUDID",
                udid,
            )
            events.append("open")
            return b""
        assert arguments[:2] == ("xcrun", "simctl")
        action = arguments[2]
        events.append(action)
        if action == "create":
            assert arguments[3:] == ("Lumon Auto Test", "iphone", "runtime")
            return udid.encode()
        if action == "io":
            assert arguments[3:5] == (udid, "screenshot")
            if not screenshot_ok:
                raise PreflightError("Simulator screenshot failed.")
            Path(arguments[-1]).write_bytes(_PNG)
        elif action == "launch":
            assert arguments[3:5] == ("--terminate-running-process", udid)
        else:
            assert arguments[3] == udid
        if action == "install":
            app = Path(arguments[-1])
            assert app.is_dir() and str(app).endswith(app_path) and not app.is_relative_to(remote)
        if action == "launch":
            assert arguments[-1] == "com.example.fixture"
            return b"com.example.fixture: 123\n"
        return b""

    @asynccontextmanager
    async def video(arguments: tuple[str, ...], **options: object) -> AsyncGenerator[object]:
        assert arguments[:6] == ("xcrun", "simctl", "io", udid, "recordVideo", "--codec=h264")
        assert options["stop_signal"] == signal.SIGINT
        assert isinstance(options["environment"], dict)
        assert "LUMON_QA_MOBILE_USER" not in options["environment"]
        events.append("record iOS")
        try:
            yield SimpleNamespace(returncode=None)
        finally:
            events.append("finish iOS video")
            Path(arguments[-1]).write_bytes(b"fixture simulator video" * 10)

    @asynccontextmanager
    async def web_video(
        build: WebBuild, path: Path, **options: object
    ) -> AsyncGenerator[Recording]:
        yield Recording(_window(), path, time.monotonic())
        events.append("finish Web video")
        path.write_bytes(b"fixture web video" * 10)

    @asynccontextmanager
    async def session(
        self: CodexTestRunner,
        *,
        computer_use: IosHost | ChromiumHost,
        workspace: Path | None = None,
        **kwargs: object,
    ) -> AsyncGenerator[CodexTestSession]:
        async def turn(
            prompt: str, tool: AutoTestTool | None, schema: dict[str, object], **options: object
        ) -> str:
            if computer_use == _HOST:
                assert tool is None and workspace == root
                if json.loads(prompt)["web_scenario"] == ["Remove this draft."]:
                    assert json.loads(prompt)["prior_observations"][-1]["target"] == mobile
                    scope.recovery.needs_screen = False
                    events.append("Web cleanup")
                    return _PASS
                assert json.loads(prompt)["web_scenario"] == ["Save the draft in Admin."]
                assert "Open the draft in the app." not in prompt
                assert "screenshot" not in options
                scope.recovery.needs_screen = False
                events.append("Web step")
                return _PASS
            assert workspace == root and tool and tool.name == "ios_device"
            assert secret not in prompt
            assert "only the current step" not in str(options["instructions"])
            context = json.loads(prompt)
            assert context["simulator"] == "Lumon Auto Test"
            assert context["bundle_id"] == "com.example.fixture"
            assert context["ios_scenario"] == ["Open the draft in the app."]
            assert context["prior_observations"] == [
                {"target": admin, "actual": "Saved", "status": "passed"},
            ]
            events.append("Explore iOS")
            observed = "Saved" if ios_status == "passed" else "Draft"
            return json.dumps({"status": ios_status, "detail": f"The app shows {observed}."})

        scope = Mock(turn=turn, successful_mcp_servers={COMPUTER_USE_SERVER})
        yield scope

    monkeypatch.setattr("lumon.auto_test.runtime.command", run_tool)
    monkeypatch.setattr("lumon.auto_test.ios_computer.command", run_tool)
    monkeypatch.setattr(
        "lumon.auto_test.runtime.simulator_host",
        AsyncMock(return_value=(IosHost.SIMULATOR, Path("/test/Simulator.app"))),
    )
    monkeypatch.setattr("lumon.auto_test.runtime.owned_process", video)
    monkeypatch.setattr("lumon.auto_test.runtime._web_recording", web_video)

    def prepare_login(*args: object, **kwargs: object) -> None:
        events.append("iOS setup")

    screen = Mock(spec=IosScreen)
    screen.setup = AsyncMock(side_effect=prepare_login)
    monkeypatch.setattr(IosRecording, "scoped_screen", AsyncMock(return_value=screen))
    monkeypatch.setattr(CodexTestRunner, "session", session)

    poll = asyncio.run(service.poll(workspace_id, manual=True))
    assert poll.run_id is not None
    store = service.store(workspace_id)
    run = store.load(poll.run_id)
    result = run.results[0]
    assert result.status == ios_status, run.detail
    assert "com.example.fixture 1.2 (42)" in run.builds["ios"]
    missed = ios_status == "failed"
    attempts = 1
    assert [(item.platform, item.target, item.matched) for item in result.observations] == [
        ("web", admin, True),
        ("ios", mobile, not missed),
        ("web", admin, True),
    ] * attempts
    assert result.observations[1].expected == case.expected
    ios_execution = [
        "launch",
        "open",
        "iOS setup",
        "record iOS",
        "Explore iOS",
        "io",
        "finish iOS video",
    ]
    expected_events = [
        "create",
        "bootstatus",
        "install",
        "Web step",
        *ios_execution,
        "Web cleanup",
        "finish Web video",
    ]
    assert events == [*expected_events, "shutdown", "delete"]
    artifacts = {(item.target, item.kind): item for item in result.artifacts}
    assert artifacts[admin, "video"].filename.endswith(".webm")
    assert artifacts[mobile, "video"].filename.endswith(".mp4")
    assert ((mobile, "screenshot") in artifacts) == screenshot_ok
    assert len(result.artifacts) == (3 + screenshot_ok) * attempts
    for artifact in result.artifacts:
        _, path = store.artifact(run.run_id, artifact.filename)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        if artifact.kind == "screenshot":
            assert path.read_bytes() == _PNG
    log = store.log(run.run_id).read()
    assert "fixture app built" in log and "[REDACTED]" in log
    assert secret not in log and build_command not in log
    assert not (root / "repos/app/DerivedData").exists()


@pytest.mark.parametrize(
    ("reported", "confirmed", "status", "attempts"),
    [
        (("passed",), True, "passed", 1),
        (("review",), False, "review", 1),
        (("review",), True, "review", 1),
        (("startup_stalled",), False, "review", 1),
        (("startup_stalled", "passed"), True, "passed", 2),
        (("startup_stalled", "failed"), True, "failed", 2),
        (("startup_stalled", "startup_stalled"), True, "blocked", 2),
        (("passed",), False, "review", 1),
        (("failed",), True, "failed", 1),
    ],
)
def test_ios_case_explores_the_scenario_and_reports_observed_results(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    reported: tuple[str, ...],
    confirmed: bool,
    status: str,
    attempts: int,
) -> None:
    registry, workspace_id, root, _, _ = workspace
    jira = FakeJira()
    service = _service(registry, workspace_id, jira)
    secret = 'fixture"ios-sensitive'
    case = _case("Check draft status on iOS", "ios")
    case = case.model_copy(
        update={
            "steps": (
                Step(platform="ios", action="Open the editor."),
                Step(platform="ios", action="Read the draft status."),
            ),
            "test_data": f"Use the fixture draft. {secret}",
        }
    )
    _fixture_builds(monkeypatch, _plan(case))
    monkeypatch.setenv("LUMON_QA_SECRET", secret)
    build = IosBuild(root / "Fixture.app", "com.example.fixture", "fixture-ios")
    attempts_opened: list[Path] = []

    @asynccontextmanager
    async def record(
        self: Runtime,
        platform: Platform,
        path: Path,
        *,
        target_name: str | None = None,
        login_account: str | None = None,
    ) -> AsyncGenerator[IosRecording]:
        assert platform == "ios" and target_name is None
        attempts_opened.append(path)
        try:
            yield IosRecording(build, path, time.monotonic())
        finally:
            path.write_bytes(b"fixture ios recording" * 10)

    outcomes = iter(reported)
    prompts: list[dict[str, object]] = []

    @asynccontextmanager
    async def session(
        self: CodexTestRunner, *, computer_use: bool, workspace: Path, **kwargs: object
    ) -> AsyncGenerator[CodexTestSession]:
        assert computer_use and workspace == root

        async def turn(
            prompt: str, tool: AutoTestTool | None, schema: dict[str, object], **options: object
        ) -> str:
            assert tool is None and "screenshot" not in options
            assert "only the current step" not in str(options["instructions"])
            context = cast(dict[str, object], json.loads(prompt))
            assert options["timeout"] is None
            assert "startup_stalled" in str(options["instructions"])
            assert "read_only" not in context
            assert "Restore and verify" not in str(options["instructions"])
            assert "Lumon tools for restart or links" in str(options["instructions"])
            assert secret not in str(context["test_data"])
            prompts.append(context)
            return json.dumps(
                {"status": next(outcomes), "detail": f"Draft banner observed. {secret}"}
            )

        yield cast(
            CodexTestSession,
            Mock(turn=turn, successful_mcp_servers={COMPUTER_USE_SERVER} if confirmed else set()),
        )

    monkeypatch.setattr(Runtime, "record", record)
    monkeypatch.setattr(IosRecording, "capture_png", AsyncMock(return_value=_PNG))
    monkeypatch.setattr(CodexTestRunner, "session", session)
    poll = asyncio.run(service.poll(workspace_id))
    assert poll.run_id is not None
    receipt = service.store(workspace_id).load(poll.run_id)
    result = receipt.results[0]
    assert result.status == status, result.detail
    expected_transition = {"passed": ["done"], "blocked": ["block"], "failed": ["block"]}
    assert jira.transitions == ["qa", *expected_transition.get(status, [])], receipt.jira
    assert receipt.jira.done_confirmed == (status == "passed")
    assert len(prompts) == len(attempts_opened) == len(result.observations) == attempts
    assert all(prompt["ios_scenario"] == [step.action for step in case.steps] for prompt in prompts)
    assert all(prompt["acceptance_criteria"] == [_REQUIREMENT] for prompt in prompts)
    for index, observation in enumerate(result.observations, 1):
        assert observation.attempt == index and observation.platform == "ios"
        assert observation.expected == case.expected and secret not in observation.actual
        assert prompts[index - 1]["attempt"] == index
        state = reported[index - 1]
        expected_status = state if confirmed and state != "startup_stalled" else "review"
        assert observation.status == expected_status
        assert observation.matched == (expected_status == "passed")


@pytest.mark.parametrize("entered_login", [False, True])
def test_ios_stall_evidence_ends_before_login(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    entered_login: bool,
) -> None:
    registry, workspace_id, root, _, _ = workspace
    service = _service(registry, workspace_id, FakeJira())
    _fixture_builds(monkeypatch, _plan(_case("Sign in", "ios")))

    @asynccontextmanager
    async def record(
        self: Runtime, platform: Platform, path: Path, **kwargs: object
    ) -> AsyncGenerator[IosRecording]:
        build = IosBuild(root / "Fixture.app", "com.example.fixture", "fixture-ios")
        screen = IosRecording(build, path, time.monotonic(), visual_evidence=False)
        if entered_login:
            screen.login_started.set()
        yield screen

    @asynccontextmanager
    async def session(self: CodexTestRunner, **kwargs: object) -> AsyncGenerator[CodexTestSession]:
        reply = '{"status":"startup_stalled","detail":"Loading screen."}'
        yield cast(
            CodexTestSession,
            Mock(turn=AsyncMock(return_value=reply), successful_mcp_servers={COMPUTER_USE_SERVER}),
        )

    async def clip(recording: IosRecording) -> None:
        assert not entered_login
        recording.path.write_bytes(b"fixture recording" * 12)

    capture = AsyncMock(return_value=_PNG)
    monkeypatch.setattr(Runtime, "record", record)
    monkeypatch.setattr(IosRecording, "capture_png", capture)
    monkeypatch.setattr(auto_test, "capture_stalled_launch", clip)
    monkeypatch.setattr(CodexTestRunner, "session", session)
    poll = asyncio.run(service.poll(workspace_id))
    assert poll.run_id is not None
    result = service.store(workspace_id).load(poll.run_id).results[0]
    if entered_login:
        assert result.status == "review" and not result.artifacts
        capture.assert_not_awaited()
    else:
        assert result.status == "blocked"
        assert {file.kind for file in result.artifacts} == {"screenshot", "video"}


def test_stalled_ios_samples_fresh_frames_before_encoding(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build = IosBuild(tmp_path / "Fixture.app", "com.example.fixture", "fixture-ios")
    recording = IosRecording(build, tmp_path / "stall.mp4", time.monotonic(), visual_evidence=False)
    capture = AsyncMock(side_effect=[b"first", b"second", b"third"])
    monkeypatch.setattr(IosRecording, "capture_png", capture)
    monkeypatch.setattr("lumon.auto_test.runtime.shutil.which", Mock(return_value="/local/ffmpeg"))
    monkeypatch.setattr("lumon.auto_test.runtime.asyncio.sleep", AsyncMock())

    async def encode(argv: tuple[str, ...], *, cwd: Path, label: str) -> bytes:
        assert argv[0] == "/local/ffmpeg" and argv[-1] == str(recording.path.resolve())
        assert [frame.read_bytes() for frame in sorted(cwd.glob("*.png"))] == [
            b"first",
            b"second",
            b"third",
        ]
        recording.path.write_bytes(b"encoded clip")
        return b""

    monkeypatch.setattr("lumon.auto_test.runtime.command", encode)
    asyncio.run(capture_stalled_launch(recording))
    assert list(tmp_path.iterdir()) == [recording.path]
    assert capture.await_count == 3


def test_ios_build_command_overrides_legacy_build_and_detects_the_simulator_app(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, root, _, sha = workspace
    monkeypatch.delenv("LANG", raising=False)
    monkeypatch.delenv("LC_ALL", raising=False)
    build_command = "node scripts/ios-dev.cjs --build-only"
    dev = PlatformEnvironment(
        name="DEV", kind="development", startup_command="yarn ios", build_command=build_command
    )
    profile = PlatformProfile(name="Mobile", platform="ios", repository="app", environments=(dev,))
    legacy = _settings().ios
    assert legacy is not None
    settings = AutoTestSettings(
        platforms=(profile,),
        ios=legacy.model_copy(
            update={"build": (("pod", "install", "--deployment"),), "bundle_id": "old.bundle"}
        ),
    )
    installs: list[Path] = []

    async def run_tool(arguments: tuple[str, ...], **options: object) -> bytes:
        if arguments[:3] == ("xcrun", "simctl", "install"):
            assert options["timeout"] == 180
            installs.append(Path(arguments[-1]))
        else:
            assert arguments == ("/bin/zsh", "-fc", build_command)
            environment = cast(dict[str, str], options["environment"])
            assert environment["LANG"].endswith("UTF-8")
            checkout = cast(Path, options["cwd"])
            assert checkout.is_relative_to(root / "scratch")
            _fixture_app(checkout / "ios/build/Dev.app")
        return b""

    @asynccontextmanager
    async def simulator(device_type: str, runtime: str) -> AsyncGenerator[str]:
        assert device_type == "available-iphone"
        yield f"device-{runtime}"

    monkeypatch.setattr("lumon.auto_test.runtime.command", run_tool)
    monkeypatch.setattr("lumon.auto_test.runtime._simulator", simulator)
    monkeypatch.setattr(
        "lumon.auto_test.runtime.available_iphone",
        AsyncMock(return_value=("available-iphone", "available-runtime")),
    )

    async def run() -> None:
        async with AsyncExitStack() as stack:
            sources = Sources(root, "ios-command")
            stack.push_async_callback(sources.close)
            runtime = Runtime(settings, sources, root / "scratch", stack)
            identity = await runtime.build("ios", target_name=profile.name)
            assert sha in identity and "com.example.fixture 1.2 (42)" in identity
            app = runtime.ios_builds[profile.name].app
            assert installs == [app] and app.name == "Dev.app"
            alternate = AsyncMock(return_value=("available-iphone", "other-runtime"))
            monkeypatch.setattr("lumon.auto_test.runtime.available_iphone", alternate)
            retry = await runtime.retry_ios_runtime(profile.name)
            alternate.assert_awaited_once_with(exclude_runtime="available-runtime")
            assert retry and "other-runtime" in retry and installs == [app, app]
            assert runtime.ios_builds[profile.name].udid == "device-other-runtime"
            assert await runtime.retry_ios_runtime(profile.name) is None

    asyncio.run(run())


@pytest.mark.parametrize(
    ("scenario", "message"),
    [
        ("missing", "No simulator .app was found in the source copy. Adjust the build command"),
        ("multiple", "multiple simulator apps. Adjust the build command"),
        ("device", "must use the iphonesimulator SDK"),
        ("bundle", "does not match the configured bundle ID"),
        ("plist", "has no readable Info.plist"),
        ("escape", "escaped the run directory"),
    ],
)
def test_custom_ios_rejects_invalid_build_products_before_booting(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    message: str,
) -> None:
    _, _, root, remote, _ = workspace
    out = "build/Fixture.app"
    if scenario == "escape":
        (remote / "build").mkdir()
        (remote / out).symlink_to(remote.parent / "Outside.app")
    elif scenario != "missing":
        _fixture_app(
            remote / out, platform="iphoneos" if scenario == "device" else "iphonesimulator"
        )
        if scenario == "plist":
            (remote / out / "Info.plist").write_text('<?xml version="1.0"?><plist><dict>')
        if scenario == "multiple":
            _fixture_app(remote / "Other.app")
    _git(remote, "add", ".")
    _git(remote, "commit", "--allow-empty", "-qm", "Add candidate simulator products")
    environment = PlatformEnvironment(
        name="QA",
        kind="test",
        build_command="true",
        app_path=out if scenario in {"device", "bundle", "escape", "plist"} else "",
        bundle_id="com.example.other" if scenario == "bundle" else "",
    )
    profile = PlatformProfile(
        name="Mobile", platform="ios", repository="app", environments=(environment,)
    )
    settings = AutoTestSettings(platforms=(profile,))
    configured_command = AsyncMock(return_value=b"")
    absent_boot = AsyncMock(side_effect=AssertionError("The simulator must not start."))
    monkeypatch.setattr("lumon.auto_test.runtime.command", configured_command)
    monkeypatch.setattr("lumon.auto_test.runtime.available_iphone", absent_boot)

    async def run() -> None:
        sources = Sources(root, "bad-app")
        try:
            async with AsyncExitStack() as stack:
                runtime = Runtime(settings, sources, root / "scratch", stack)
                with pytest.raises(PreflightError, match=message.replace(".", r"\.")):
                    await runtime.build("ios", target_name=profile.name)
        finally:
            await sources.close()

    asyncio.run(run())
    assert configured_command.await_args is not None
    assert configured_command.await_args.args[0] == ("/bin/zsh", "-fc", "true")
    assert configured_command.await_args.kwargs["timeout"] == 2 * 60 * 60
    absent_boot.assert_not_called()


@pytest.mark.parametrize("legacy", [False, True])
def test_ios_xcode_fallback_installs_the_verified_bundle(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    legacy: bool,
) -> None:
    _, _, root, remote, _ = workspace
    scheme = remote / "App.xcodeproj/xcshareddata/xcschemes/FixtureQA.xcscheme"
    scheme.parent.mkdir(parents=True)
    scheme.write_text("<Scheme/>")
    _git(remote, "add", ".")
    _git(remote, "commit", "-qm", "Add shared Xcode scheme")
    setup = (TargetSetup(action="wait", selector="ready"),)
    profile = PlatformProfile(
        name="Mobile",
        platform="ios",
        repository="app",
        environments=(PlatformEnvironment(name="QA", kind="test", setup=setup),),
    )
    target = _settings().ios
    assert target is not None
    target = target.model_copy(update={"scheme": "FixtureQA"})
    choice = IosChoice(
        repository="app",
        project=target.project,
        scheme=target.scheme,
        configuration="Debug",
        app=target.app,
        bundle_id=target.bundle_id,
        qa_config_file=None,
        target=profile.name,
    )
    settings = AutoTestSettings(platforms=(profile,), ios=target if legacy else None)
    selected_simulator = (target.device_type, target.runtime)
    monkeypatch.setattr(
        "lumon.auto_test.targets.available_iphone", AsyncMock(return_value=selected_simulator)
    )
    builds: list[tuple[str, ...]] = []

    installs: list[tuple[str, ...]] = []

    async def xcode(arguments: tuple[str, ...], **options: object) -> bytes:
        if arguments[:3] == ("xcrun", "simctl", "install"):
            installs.append(arguments)
            assert (Path(arguments[-1]) / "Info.plist").is_file()
        else:
            builds.append(arguments)
            output = Path(arguments[arguments.index("-derivedDataPath") + 1])
            _fixture_app(output / f"Build/Products/Debug-iphonesimulator/{target.app}")
        return b""

    @asynccontextmanager
    async def simulator(device_type: str, runtime: str) -> AsyncGenerator[str]:
        assert (device_type, runtime) == selected_simulator
        yield f"fixture-udid-{len(builds)}"

    monkeypatch.setattr("lumon.auto_test.runtime.command", xcode)
    monkeypatch.setattr("lumon.auto_test.runtime._simulator", simulator)

    async def run() -> None:
        sources = Sources(root, "xcode-build")
        try:
            async with AsyncExitStack() as stack:
                runtime = Runtime(settings, sources, root / "scratch", stack)
                result = await runtime.build(
                    "ios", choice=None if legacy else choice, target_name=profile.name
                )
                build: IosBuild = runtime.ios_builds[profile.name]
                assert "com.example.fixture 1.2 (42)" in result
                assert build.bundle_id == target.bundle_id
                await runtime.build(
                    "ios", choice=None if legacy else choice.model_copy(update={"target": None})
                )
                assert runtime.ios_builds[None].udid != build.udid
        finally:
            await sources.close()

    asyncio.run(run())
    assert len(builds) == 2 and builds[0][0:2] == ("xcodebuild", "-project")
    assert "generic/platform=iOS Simulator" in builds[0]
    assert [item[3] for item in installs] == ["fixture-udid-1", "fixture-udid-2"]


@pytest.mark.parametrize("path", ["../App.app", "/tmp/App.app", r"build\App.app", "build/Product"])
def test_ios_app_path_requires_a_relative_bundle_path(path: str) -> None:
    with pytest.raises(ValidationError):
        PlatformEnvironment(name="QA", kind="test", app_path=path)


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


def test_legacy_origin_lists_are_retained_without_scoping_the_platform() -> None:
    url = "https://qa.example.test"
    origins = {"uat": [url]}
    profile = PlatformProfile(
        name="Portal",
        platform="web",
        repository="app",
        environments=(PlatformEnvironment(name="Staging", kind="staging", app_url=url),),
    )
    settings = AutoTestSettings.model_validate(
        {"qa_environments": origins, "qa_origins": [url], "platforms": (profile,)}
    )
    assert settings.model_dump(mode="json")["qa_environments"] == origins
    assert settings.qa_origins == (url,) and settings.platforms == (profile,)


@pytest.mark.parametrize(
    ("script", "message"),
    [
        ("build:uat", "does not confirm"),
    ],
)
def test_configured_build_requires_confirmation_before_preparing_the_project(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str], script: str, message: str
) -> None:
    _, _, root, remote, _ = workspace
    (remote / "package.json").write_text(json.dumps({"scripts": {script: "fixture-build"}}))
    (remote / "package-lock.json").write_text("{}")
    _git(remote, "add", "package.json", "package-lock.json")
    _git(remote, "commit", "-qm", "register build script")
    staging = PlatformEnvironment(name="Staging", kind="staging")
    settings = AutoTestSettings(
        platforms=(
            PlatformProfile(
                name="Portal", platform="web", repository="app", environments=(staging,)
            ),
        ),
        qa_origins=("https://staging.example.test",),
        qa_environments={"uat": ("https://uat.example.test",)},
    )
    choice = WebChoice(
        repository="app",
        environment="staging",
        directory=".",
        script=script,
        output="dist",
        base_path="/",
        start_path="/",
    )

    async def run() -> None:
        sources = Sources(root, "blocked-environment")
        directory = root / "build"
        try:
            async with AsyncExitStack() as stack:
                with pytest.raises(PreflightError, match=message):
                    await Runtime(settings, sources, directory, stack).build("web", choice=choice)
                assert not directory.exists()
        finally:
            await sources.close()

    asyncio.run(run())


@pytest.mark.parametrize("host", tuple(IosHost))
def test_selected_xcode_opens_only_the_verified_simulator_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, host: IosHost
) -> None:
    developer = tmp_path / "Xcode.app/Contents/Developer"
    developer.mkdir(parents=True)
    monkeypatch.setattr(
        "lumon.auto_test.ios_host.command", AsyncMock(return_value=str(developer).encode())
    )
    device_hub = developer.parent / "Applications/DeviceHub.app"
    simulator = developer / "Applications/Simulator.app"
    for app in (device_hub, simulator):
        (app / "Contents").mkdir(parents=True)
        (app / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": "other"}))
    with pytest.raises(PreflightError, match="no usable"):
        asyncio.run(simulator_host())
    app = device_hub if host is IosHost.DEVICE_HUB else simulator
    (app / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": host.value}))
    assert asyncio.run(simulator_host()) == (host, app)
    arguments = host.open_command(app, "owned-udid")
    assert arguments[:3] == ("open", "-a", str(app))
    if host is IosHost.DEVICE_HUB:
        assert arguments[3:] == ("devices://device/open?id=owned-udid",)
    else:
        assert arguments[3:] == ("--args", "-CurrentDeviceUDID", "owned-udid")


@pytest.mark.parametrize("explicit_dev_scheme", [True, False])
def test_ios_uat_rejects_dev_before_preparing_the_repository(
    tmp_path: Path, explicit_dev_scheme: bool
) -> None:
    legacy = _settings().ios
    assert legacy is not None
    dev_build = (("cp", "src/index.dev.js", "src/index.js"), ("pod", "install"))
    settings = AutoTestSettings(
        ios=legacy.model_copy(update={"build": dev_build}),
        platforms=(
            PlatformProfile(
                name="Phone",
                platform="ios",
                repository="app",
                environments=(
                    PlatformEnvironment(name="DEV", kind="development", build_command="build-dev"),
                    PlatformEnvironment(name="UAT", kind="uat"),
                ),
            ),
        ),
    )
    choice: IosEnvironmentChoice = IosEnvironmentChoice(
        repository="app", target="Phone", environment_name="UAT"
    )
    if explicit_dev_scheme:
        choice = IosChoice(
            repository="app",
            target="Phone",
            environment_name="UAT",
            project=legacy.project,
            scheme="FixtureDEV",
            configuration="Release",
            app=legacy.app,
            bundle_id=legacy.bundle_id,
            qa_config_file=None,
        )

    async def run() -> None:
        sources = Sources(tmp_path, "reject-uat")
        async with AsyncExitStack() as stack:
            runtime = Runtime(settings, sources, tmp_path, stack)
            with pytest.raises(PreflightError, match="No verified iOS build for UAT"):
                await runtime.build("ios", choice=choice, target_name="Phone")
            assert not sources.revisions

    asyncio.run(run())


def test_local_admin_startup_uses_pinned_node_yarn_and_a_clean_local_url(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text('{"name":"admin","private":true}')
    (tmp_path / "yarn.lock").touch()
    (tmp_path / ".nvmrc").write_text("16\n")
    env = PlatformEnvironment(
        name="DEV",
        kind="development",
        app_url="https://example.test/login?secret=discard",
        startup_command="REACT_APP_BUILD_ENV=dev yarn react-scripts start",
    )
    startup = prepare_startup(env, tmp_path)
    assert startup.url == f"http://127.0.0.1:{startup.environment['PORT']}/"
    assert startup.environment["HOST"] == "127.0.0.1"
    assert startup.environment["REACT_APP_BUILD_ENV"] == "dev"
    assert startup.environment["BROWSER"] == "none"
    assert "--package=node@16" in startup.install and "--frozen-lockfile" in startup.install
    assert startup.argv[-3:] == ("yarn", "react-scripts", "start")
    with pytest.raises(PreflightError, match="loopback"):
        prepare_startup(env.model_copy(update={"startup_command": "python serve.py"}), tmp_path)


def test_local_server_cannot_claim_an_unrelated_http_success(tmp_path: Path) -> None:
    async def unrelated(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async def run() -> None:
        server = await asyncio.start_server(unrelated, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with (
            server,
            owned_process(
                (sys.executable, "-c", "import time; time.sleep(30)"), cwd=tmp_path, environment={}
            ) as process,
        ):
            with pytest.raises(PreflightError, match="another process"):
                await wait_for_web(f"http://127.0.0.1:{port}/", process, timeout=5)

    asyncio.run(run())


def test_missing_required_probe_blocks_before_build_and_preserves_the_requirement(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    registry, workspace_id, _, _, _ = workspace
    service = _service(registry, workspace_id, FakeJira())
    builds = _fixture_builds(monkeypatch, _plan(_case("Specific revision", backends=("backend",))))
    receipt = asyncio.run(service.poll(workspace_id))
    assert receipt.run_id is not None
    run = service.store(workspace_id).load(receipt.run_id)
    assert not builds and not run.builds
    assert run.results[0].status == "blocked"
    assert "Set a version probe for backend in development" in run.results[0].detail
    assert run.plan and run.plan.cases[0].backend_repositories == ("backend",)


def test_local_auto_test_report_does_not_create_a_jira_link() -> None:
    run = RunReceipt(
        run_id=uuid4(),
        workspace_id=uuid4(),
        jira_site="",
        issue_key=_KEY,
        issue_title="Local",
        plan=_plan(_case("Local check")),
        results=(CaseResult(case_id="TC-001", status="review", detail="Local"),),
    )
    text = report(run, "marker").markdown()
    assert "Local check" in text and "TC-001" in text
    assert "/browse/" not in text and "Excel" not in text


def test_required_probes_cannot_borrow_another_environments_revision() -> None:
    url = "https://dev.example.test/version"
    backend = QABackend(repository="service", environment="development", version_url=url)
    settings = AutoTestSettings(backends=(backend,))
    assert backend_probes(settings, ("service",), {"development"}) == [("service", url)]
    assert not backend_probes(settings, ("service",), {"uat"}, required=False)
    scopes: tuple[set[TestEnvironment], ...] = ({"uat"}, {"development", "uat"})
    for environments in scopes:
        with pytest.raises(PreflightError, match="service in uat"):
            backend_probes(settings, ("service",), environments)
    conflict = AutoTestSettings(
        backends=(backend,), qa_environments={"uat": ("https://dev.example.test",)}
    )
    with pytest.raises(PreflightError, match="Conflicting"):
        backend_probes(conflict, ("service",), {"development"})
    old = AutoTestSettings(backends=(QABackend(repository="service", version_url=url),))
    assert backend_probes(old, ("service",), {"test"}) == [("service", url)]
    with pytest.raises(PreflightError, match="Set a version probe"):
        backend_probes(old, ("service",), {"test", "uat"})


def test_backend_repositories_require_an_explicit_version_probe(tmp_path: Path) -> None:
    settings = AutoTestSettings(
        qa_environments={"uat": ("https://uat.example.test",)},
    )

    async def run() -> None:
        sources = Sources(tmp_path, "missing-backend")
        async with AsyncExitStack() as stack:
            runtime = Runtime(settings, sources, tmp_path, stack)
            with pytest.raises(PreflightError, match="Set a version probe"):
                await runtime.verify_backends(("backend",))
        assert not sources.revisions

    asyncio.run(run())


def test_mesh_dispatches_steps_and_checks_with_scoped_recordings_and_probes(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    registry, workspace_id, _, _, sha = workspace
    admin, user = "Admin Portal", "User / Web"
    setup = TargetSetup(action="click", selector="#continue")
    profiles = (
        PlatformProfile(
            name=admin,
            platform="web",
            repository="app",
            environments=(
                PlatformEnvironment(
                    name="QA", kind="test", app_url="https://admin.example.test", setup=(setup,)
                ),
            ),
        ),
        PlatformProfile(
            name=user,
            platform="web",
            repository="app",
            environments=(
                PlatformEnvironment(name="UAT", kind="uat", app_url="https://user.example.test"),
            ),
        ),
    )
    settings = AutoTestSettings.model_validate(
        {
            **_settings().model_dump(),
            "platforms": profiles,
            "qa_environments": {
                "test": ("https://qa-api.example.test",),
                "uat": ("https://uat-api.example.test",),
            },
            "backends": (
                QABackend(repository="app", version_url="https://qa-api.example.test/version"),
                QABackend(repository="app", version_url="https://uat-api.example.test/version"),
            ),
        }
    )
    case = _case("Publish and verify").model_copy(
        update={
            "steps": (
                Step(platform="web", target=admin, action="Publish the QA draft."),
                Step(platform="web", target=user, action="Open the article."),
                Step(platform="web", target=admin, action="Return to the list."),
            ),
        }
    )
    missing = _case("Unknown profile").model_copy(
        update={"steps": (Step(platform="web", target="Unconfigured", action="Open"),)}
    )
    assert case.targets() == (("web", admin), ("web", user))
    assert missing.targets() == (("web", "Unconfigured"),)
    jira = FakeJira()
    service = _service(registry, workspace_id, jira)
    saved = service.settings_store.load(workspace_id)
    service.settings_store.save(replace(saved, auto_test=settings))
    monkeypatch.setattr(CodexTestRunner, "require_ready", AsyncMock())
    monkeypatch.setattr(Runtime, "_chromium", AsyncMock(return_value=Mock(version="fixture")))
    monkeypatch.setattr(
        CasePlanner,
        "generate",
        AsyncMock(return_value=PlannedTest(plan=_plan(case, missing), web=None, ios=None)),
    )

    active: set[str] = set()
    events: list[tuple[str, str]] = []
    names = {"https://admin.example.test": admin, "https://user.example.test": user}

    @asynccontextmanager
    async def record(build: WebBuild, path: Path, **options: object) -> AsyncGenerator[Recording]:
        name = names[build.start_url]
        assert build.setup == ((setup,) if name == admin else ())
        window = _window()
        active.add(name)
        try:
            yield Recording(window, path, time.monotonic())
        finally:
            active.remove(name)
            path.write_bytes(b"fixture recording" * 20)

    async def explore(self: WebWindow, *args: object, prompt: str, **kwargs: object) -> WebReply:
        context = json.loads(prompt)
        target = context["target"]
        assert target in active
        if events:
            assert active == {admin, user}
        events.append((target, context["web_scenario"][0]))
        return WebReply(_PASS, True, False)

    probes: list[str] = []

    def probe(request: httpx.Request) -> httpx.Response:
        probes.append(str(request.url))
        return httpx.Response(200, json={"revision": sha})

    client_type = httpx.AsyncClient

    def scoped_client(
        *, timeout: float, follow_redirects: bool, trust_env: bool
    ) -> httpx.AsyncClient:
        assert not follow_redirects and not trust_env
        return client_type(transport=httpx.MockTransport(probe), timeout=timeout)

    monkeypatch.setattr("lumon.auto_test.runtime.httpx.AsyncClient", scoped_client)
    monkeypatch.setattr("lumon.auto_test.runtime._web_recording", record)
    monkeypatch.setattr(WebWindow, "explore", explore)
    poll = asyncio.run(service.poll(workspace_id))
    assert poll.run_id is not None
    store = service.store(workspace_id)
    run = store.load(poll.run_id)
    assert [result.status for result in run.results] == ["passed", "blocked"]
    assert {f"web:{admin}", f"web:{user}"} <= run.builds.keys()
    assert "Unconfigured" in run.results[1].detail
    assert events == [
        (admin, "Publish the QA draft."),
        (user, "Open the article."),
        (admin, "Return to the list."),
    ]
    assert not active and probes == [backend.version_url for backend in settings.backends]
    artifacts = run.results[0].artifacts
    assert len({item.filename for item in artifacts}) == 4
    assert {(item.kind, item.target) for item in artifacts} == {
        (kind, name) for kind in ("video", "screenshot") for name in (admin, user)
    }
    assert f"[{admin}]" in jira.posts["100"] and f"[{user}]" in jira.posts["100"]
    assert run.workbook is None
    assert not any(name.endswith(".xlsx") for name in jira.uploads)

    dashboard = DashboardService(registry=registry, state_root=registry.layout.root)
    with TestClient(create_app(dashboard)) as client:
        detail = client.get(f"/api/workspaces/{workspace_id}/auto-test/runs/{run.run_id}").json()
    assert detail["cases"][0]["steps"][0]["target"] == admin
    assert [item["target"] for item in detail["cases"][0]["observations"]] == [admin, user, admin]


def test_named_local_web_choices_use_separate_builds_and_preserve_the_default(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, _, root, remote, _ = workspace
    names = ("Admin Portal", "User Web")
    profiles: list[PlatformProfile] = []
    choices: list[WebChoice] = []
    for name in names:
        folder = name.split()[0].lower()
        (remote / folder).mkdir()
        (remote / folder / "index.html").write_text(name)
        profiles.append(
            PlatformProfile(
                name=name,
                platform="web",
                repository="app",
                environments=(PlatformEnvironment(name="QA", kind="test"),),
            )
        )
        choices.append(
            WebChoice(
                target=name,
                repository="app",
                environment="test",
                directory=folder,
                script=None,
                output=".",
                base_path="/",
                start_path="/",
            )
        )
    _git(remote, "add", ".")
    _git(remote, "commit", "-qm", "Add fixture apps")
    settings = AutoTestSettings(platforms=tuple(profiles))
    monkeypatch.setattr(Runtime, "_chromium", AsyncMock(return_value=Mock(version="fixture")))

    async def run() -> None:
        sources = Sources(root, "named-web")
        directory = root / "build"
        try:
            async with AsyncExitStack() as stack:
                runtime = Runtime(settings, sources, directory, stack)
                with pytest.raises(PreflightError, match="No configured Web platform"):
                    await runtime.build("web", target_name="admin portal")
                with pytest.raises(PreflightError, match="does not match the named platform"):
                    await runtime.build("web", choice=choices[0], target_name=names[1])
                await runtime.build("web", choice=choices[0])
                for choice in choices:
                    await runtime.build("web", choice=choice, target_name=choice.target)
                assert tuple(runtime.webs) == names and runtime.web is runtime.webs[names[0]]
                assert len(tuple(directory.glob("web-*"))) == 2
                async with httpx.AsyncClient(trust_env=False) as client:
                    for name, build in runtime.webs.items():
                        assert (await client.get(build.start_url)).text == name
        finally:
            await sources.close()

    asyncio.run(run())
    plan = PlannedTest(plan=_plan(_case("Fixture")), web=None, ios=None, web_targets=tuple(choices))
    assert PlannedTest.model_validate_json(plan.model_dump_json()).web_targets == tuple(choices)
    old = PlannedTest(plan=plan.plan, web=None, ios=None).model_dump_json(exclude_defaults=True)
    legacy = PlannedTest.model_validate_json(old)
    assert legacy.web_targets == () and legacy.plan.cases[0].targets() == (("web", None),)


@asynccontextmanager
async def _record(
    self: Runtime,
    platform: Platform,
    path: Path,
    *,
    target_name: str | None = None,
    login_account: str | None = None,
) -> AsyncGenerator[Recording]:
    try:
        yield Recording(_window(), path, time.monotonic())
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
        assert result.jira.comment_id == "100" and result.jira.blocker_comment_id == "80"
        assert result.clarification_run_id is None
        assert jira.posts["80"].count(question.question) == 1
        assert str(result.run_id) not in jira.posts["80"]
        assert str(result.run_id) in jira.posts["100"]
        assert jira.comment_writes == ["reply:80"]
        assert store.load(old_run.run_id) == old_run
        assert (await service.poll(workspace_id)).status == "idle"

    asyncio.run(run())


@pytest.mark.parametrize("include_automated", [True, False])
def test_manual_receipt_is_informational_in_jira(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    include_automated: bool,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    quote = "The received email shows the submitted subject."
    jira.replies.append({"id": "80", "body": quote})
    service = _service(registry, workspace_id, jira)
    draft = _plan(_case("Save draft"))
    check = ManualCheck(
        ac_refs=("AC-2",),
        action="Open the message in the QA inbox.",
        expected="The subject matches the submitted draft.",
    )
    plan = CasePlan(
        criteria=(
            *(draft.criteria if include_automated else ()),
            AcceptanceCriterion(id="AC-2", quote=quote, gap=None),
        ),
        cases=draft.cases if include_automated else (),
        manual_checks=(check,),
        gaps=(),
    )
    builds = _fixture_builds(monkeypatch)
    monkeypatch.setattr(Runtime, "record", _record)
    monkeypatch.setattr(WebWindow, "explore", AsyncMock(return_value=WebReply(_PASS, True, False)))
    turn = AsyncMock(return_value=PlannedTest(plan=plan).model_dump_json())
    runner = SimpleNamespace(
        turn=turn, require_ready=AsyncMock(), available_mcp_servers=AsyncMock(return_value=())
    )
    monkeypatch.setattr(auto_test, "agent_test_runner", Mock(return_value=runner))
    outcome = asyncio.run(service.poll(workspace_id))
    assert outcome.run_id is not None
    run = service.store(workspace_id).load(outcome.run_id)
    assert run.status == "completed", run.detail
    assert "manual_checks" in turn.call_args.kwargs["instructions"]
    assert run.plan and not run.plan.gaps and run.plan.manual_checks == (check,)
    assert run.plan.automatic_criteria == (draft.criteria if include_automated else ())
    assert not run.inquiry and not run.needs_block_transition and not run.waiting_for_reply
    assert run.acceptance_passed == include_automated
    assert len(run.results) == int(include_automated) and bool(builds) == include_automated
    assert run.jira.status == "published", run.jira.detail
    assert jira.transitions == (["qa", "done"] if include_automated else ["qa"])
    (comment,) = jira.posts.values()
    assert "Manual checks" in comment and "No reply or status update" in comment
    assert comment.count(check.action) == comment.count(check.expected) == 1
    assert ("1 passed" in comment) == include_automated
    assert ("Automated tests passed" in comment) == include_automated
    assert "Waiting for your reply" not in comment and "Review required" not in comment


def test_text_report_prioritizes_mismatches_and_uses_only_current_safe_evidence() -> None:
    wrong = Observation(
        platform="web",
        expected="已儲存",
        actual="草稿",
        matched=False,
        visible=True,
        video_seconds=None,
        attempt=2,
        recording=None,
    )
    run = RunReceipt(
        run_id=uuid4(),
        workspace_id=uuid4(),
        jira_site=_JIRA,
        issue_key=_KEY,
        issue_title="測試草稿",
        status="completed",
        plan=_plan(_case("儲存草稿"), _case("送出審批"), _case("開啟信箱")),
        results=(
            CaseResult(case_id="TC-001", status="passed", simulated=False, detail="internal"),
            CaseResult(
                case_id="TC-002",
                status="failed",
                simulated=False,
                detail="internal",
                observations=(wrong.model_copy(update={"actual": "old splash"}), wrong),
            ),
            CaseResult(case_id="TC-003", status="review", simulated=True, detail="internal"),
        ),
        summary=StorySummary(language="zh-Hant", finding="送出後仍顯示草稿。", mock="僅驗證畫面。"),
    )
    rendered = report(run, "marker")
    text = rendered.markdown()
    assert "測試失敗" in text and "通過 1 項 · 失敗 1 項 · Mock 1 項" in text
    assert text.index("TC-002") < text.index("TC-001") < text.index("TC-003")
    rich = json.dumps(jira_media.document(rendered, {}, blocker_root=False), ensure_ascii=False)
    for view in (text, rich):
        assert "預期 已儲存 → 實際 草稿" in view and "模擬畫面（Mock）" in view
        assert "old splash" not in view and "internal" not in view and "Excel" not in view


def test_long_comment_keeps_each_case_and_questions_without_test_inputs() -> None:
    case = _case("存檔" * 590).model_copy(update={"test_data": "private account"})
    plan = _plan(*([case] * 80)).model_copy(
        update={"gaps": tuple(f"缺口{i}" + "x" * 1100 for i in range(180))}
    )
    observation = Observation(
        platform="web",
        expected="x" * 1200,
        actual="y" * 1200,
        matched=False,
        visible=True,
        video_seconds=None,
        attempt=1,
        recording=None,
    )
    run = RunReceipt(
        run_id=uuid4(),
        workspace_id=uuid4(),
        jira_site=_JIRA,
        issue_key=_KEY,
        issue_title="測試草稿",
        status="blocked",
        plan=plan,
        results=tuple(
            CaseResult(
                case_id=f"TC-{i:03d}",
                status="failed",
                simulated=False,
                detail="internal",
                observations=(observation,),
            )
            for i in range(1, 81)
        ),
        inquiry=JiraInquiry(questions=("哪個角色可以審批？",)),
    )
    text = report(run, "marker").markdown()
    assert len(text) < 30000 and text.endswith("marker")
    assert "哪個角色可以審批？" in text and "其餘內容請見 Lumon" in text
    assert all(text.count(item.case_id) == 1 for item in run.results)
    assert "private account" not in text


def test_manual_checks_require_traceability_and_cannot_waive_automation() -> None:
    issue = JiraIssue(_KEY, "Save draft", _REQUIREMENT)
    draft = _plan(_case("Save draft"))
    check = ManualCheck(
        ac_refs=("AC-1",), action="Read private inbox", expected="See private content"
    )
    for invalid in (
        (check.model_copy(update={"ac_refs": ("AC-2",)}),),
        (check.model_copy(update={"action": "{{fixture}}"}),),
        (check, check),
    ):
        with pytest.raises(PreflightError):
            validate_plan(draft.model_copy(update={"manual_checks": invalid}), issue)
    plan = validate_plan(draft.model_copy(update={"manual_checks": (check,)}), issue)
    assert plan.automatic_criteria == draft.criteria
    clean = redact_plan(plan, lambda text: text.replace("private", "redacted"))
    assert "private" not in clean.model_dump_json()
    run = RunReceipt(
        run_id=uuid4(),
        workspace_id=uuid4(),
        jira_site=_JIRA,
        issue_key=_KEY,
        issue_title="測試草稿",
        status="completed",
        plan=clean,
        results=(CaseResult(case_id="TC-001", status="blocked", detail="No access"),),
    )
    assert run.needs_block_transition and not run.acceptance_passed
    body = jira_media.document(report(run, "marker"), {}, blocker_root=True)
    text = json.dumps(body, ensure_ascii=False)
    assert "驗收受阻" in text and "手動驗收" in text and "無需回覆" in text
    assert "Read redacted inbox → See redacted content" in text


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
    uat_web = PlatformProfile(
        name="Portal",
        platform="web",
        repository="app",
        environments=(PlatformEnvironment(name="UAT", kind="uat"),),
    )
    service.settings_store.save(
        replace(settings, auto_test=settings.auto_test.model_copy(update={"platforms": (uat_web,)}))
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
        prompt: str,
        tool: AutoTestTool,
        output_schema: dict[str, object],
        *,
        instructions: str,
        timeout: float,
        screenshot: bytes | None = None,
    ) -> str:
        if tool.name == "source_context":
            assert jira.status == "IN QA"
            assert provisional in prompt
            assert "workspace_case_design_guidance" not in prompt
            evidence = json.loads(prompt.split("\n", 1)[1])
            assert evidence["configured_web_environment"] == "uat"
            assert "registered_test_environments" not in prompt
            return PlannedTest(plan=plan, web=None, ios=None).model_dump_json()
        raise AssertionError("Unexpected planning tool")

    monkeypatch.setattr(WebWindow, "explore", AsyncMock(return_value=WebReply(_PASS, True, False)))
    runner = SimpleNamespace(
        turn=respond, require_ready=AsyncMock(), available_mcp_servers=AsyncMock(return_value=())
    )
    monkeypatch.setattr(auto_test, "agent_test_runner", Mock(return_value=runner))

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
        assert result.workbook is None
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
            _PASS,
            '{"status":"needs_answer","question":"What outcome should a duplicate draft show?"}',
            _PASS,
        )
    )

    async def respond(*args: object, **kwargs: object) -> WebReply:
        return WebReply(next(replies), True, False)

    monkeypatch.setattr(WebWindow, "explore", respond)
    runner = SimpleNamespace(require_ready=AsyncMock())
    monkeypatch.setattr(auto_test, "agent_test_runner", Mock(return_value=runner))
    monkeypatch.setattr(Runtime, "record", _record)

    async def run() -> None:
        outcome = await service.poll(workspace_id)
        assert outcome.run_id is not None
        result = service.store(workspace_id).load(outcome.run_id)
        assert result.status == "completed" and result.jira.block_confirmed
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
        assert jira.status == jira.blocked_target and jira.transitions == ["qa", "block"]
        assert jira.comment_writes == ["create"]
        jira.status = "Ready for Test"
        jira.eligible = [_KEY]
        following = await service.poll(workspace_id)
        assert following.run_id is not None and following.run_id != outcome.run_id
        assert jira.comment_writes == ["create", "reply:100"]
        assert jira.parents["101"] == "100"
        assert str(following.run_id) not in jira.posts["100"]
        assert str(following.run_id) in jira.posts["101"]
        jira.status = "Ready for Test"
        third = await service.poll(workspace_id, pilot_issue=_KEY)
        assert third.run_id is not None
        assert jira.comment_writes == ["create", "reply:100", "reply:100"]
        assert jira.parents["102"] == "100" and str(third.run_id) in jira.posts["102"]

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

    monkeypatch.setattr(WebWindow, "explore", AsyncMock(return_value=WebReply(_PASS, True, False)))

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
        assert result.results[0].status == "passed" and jira.transitions == ["qa", "done"]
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


def test_preflight_failure_replies_to_a_blocker_without_transition(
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
        assert result.jira.comment_id == "102" and jira.comment_writes == ["reply:101"]
        assert "The Agent login is unavailable." in jira.posts["102"]
        assert jira.posts["101"] == "Latest blocker"

    asyncio.run(run())


def test_blocked_result_replies_to_the_latest_blocker_without_editing_it(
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
        assert result.status == "blocked" and result.jira.comment_id == "102"
        assert result.jira.blocker_comment_id == "101" and not result.jira.blocker_previous_sha256
        assert jira.comment_writes == ["reply:101"] and jira.posts["100"] == "Earlier blocker"
        assert "Existing question <keep>" in str(jira.rich_bodies["101"])
        assert jira.posts["101"] == "Latest blocker" and jira.parents["102"] == "101"
        reply = jira.posts["102"]
        assert "Existing question" not in reply
        assert "The QA fixture is unavailable." in reply and str(result.run_id) in reply
        await service.retry_publication(workspace_id, result.run_id)
        assert jira.comment_writes == ["reply:101"]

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
        assert result.jira.status == "published" and result.jira.comment_id == "201"
        assert jira.comment_writes == ["reply:200"] and len(jira.posts) == 52
        assert jira.posts["200"] == "Latest blocker" and jira.parents["201"] == "200"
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
        assert result.jira.status == "published" and result.jira.comment_id == "103"
        assert jira.comment_writes == ["reply:102"] and jira.parents["103"] == "102"
        assert jira.posts["102"] == "Later blocker"
        assert "fixture-account" in str(jira.rich_bodies["102"])
        assert "fixture-account" not in jira.posts["103"]
        assert "Existing blocker details." not in jira.posts["103"]

    asyncio.run(run())


def test_unconfirmed_blocker_reply_is_reconciled_before_retry(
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
        assert retried.jira.status == "published" and retried.jira.comment_id == "102"
        assert not retried.jira.uncertain_writes and jira.comment_writes == ["reply:101"]

    asyncio.run(run())


@pytest.mark.parametrize("reported_parent", [None, "999", "102"])
def test_misplaced_blocker_reply_stays_unconfirmed_without_reposting(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    reported_parent: str | None,
) -> None:
    registry, workspace_id, _, _, _ = workspace

    class MisplacedJira(FakeJira):
        async def _call(self, *arguments: str, timeout: float = 30) -> dict[str, object]:
            response = await super()._call(*arguments, timeout=timeout)
            if arguments[:2] == ("comment", "create"):
                self.parents["102"] = reported_parent
            return response

    jira = MisplacedJira()
    jira.posts["101"] = "Blocker: missing fixture"
    service = _service(registry, workspace_id, jira)
    _fixture_builds(monkeypatch, _plan())

    async def run() -> None:
        outcome = await service.poll(workspace_id)
        assert outcome.run_id is not None
        first = service.store(workspace_id).load(outcome.run_id)
        assert first.jira.status == "failed" and first.jira.uncertain_writes == ("comment",)
        assert first.jira.blocker_comment_id == "101" and first.jira.comment_id is None
        assert "reply could not be verified" in first.jira.detail
        retry = await service.retry_publication(workspace_id, first.run_id)
        assert retry.jira.status == "failed" and retry.jira.uncertain_writes == ("comment",)
        jira.parents["102"] = 101
        confirmed = await service.retry_publication(workspace_id, first.run_id)
        assert confirmed.jira.status == "published" and confirmed.jira.comment_id == "102"
        assert jira.comment_writes == ["reply:101"]

    asyncio.run(run())


def test_rejected_blocker_reply_does_not_create_a_replacement(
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
        assert jira.posts["101"] == "Latest blocker" and jira.comment_writes == ["reply:101"]
        retried = await service.retry_publication(workspace_id, first.run_id)
        assert retried.jira.status == "published" and retried.jira.comment_id == "102"
        assert jira.comment_writes == ["reply:101", "reply:101"] and len(jira.posts) == 2

    asyncio.run(run())


@pytest.mark.parametrize("parent_id", ["404", "101"])
def test_unresolved_blocker_thread_cannot_redirect_to_a_new_comment(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    parent_id: str,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    jira.posts["101"] = "Blocker: missing fixture"
    jira.parents["101"] = parent_id
    service = _service(registry, workspace_id, jira)
    receipt = RunReceipt(
        run_id=uuid4(),
        workspace_id=workspace_id,
        jira_site=_JIRA,
        issue_key=_KEY,
        issue_title="Save draft",
        status="blocked",
    )
    service.store(workspace_id).save(receipt)
    result = asyncio.run(service.retry_publication(workspace_id, receipt.run_id))
    assert result.jira.status == "failed" and not result.jira.uncertain_writes
    assert not jira.comment_writes and jira.posts == {"101": "Blocker: missing fixture"}


@pytest.mark.parametrize("status", ["failed", "review"])
def test_nonblocking_results_do_not_reply_to_old_blockers_or_move_to_block(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    status: Literal["failed", "review"],
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    jira.status = "IN QA"
    jira.posts["101"] = "Blocker: prior environment issue"
    service = _service(registry, workspace_id, jira)
    receipt = RunReceipt(
        run_id=uuid4(),
        workspace_id=workspace_id,
        jira_site=_JIRA,
        issue_key=_KEY,
        issue_title="Save draft",
        status="completed",
        results=(CaseResult(case_id="TC-001", status=status, detail="Check draft"),),
        jira=JiraReceipt(qa_claim_status="confirmed"),
    )
    service.store(workspace_id).save(receipt)
    result = asyncio.run(service.retry_publication(workspace_id, receipt.run_id))
    assert result.jira.status == "published" and not result.jira.block_confirmed
    assert jira.status == "IN QA" and not jira.transitions
    assert jira.comment_writes == ["create"] and jira.parents["102"] is None


def test_done_waits_for_publication_and_does_not_repeat(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    jira.status = "IN QA"
    jira.comment_failure = "rejected"
    service = _service(registry, workspace_id, jira)
    store = service.store(workspace_id)
    receipt = RunReceipt(
        run_id=uuid4(),
        workspace_id=workspace_id,
        jira_site=_JIRA,
        issue_key=_KEY,
        issue_title="Save draft",
        status="completed",
        plan=_plan(_case("Save draft")),
        results=(CaseResult(case_id="TC-001", status="passed", simulated=False, detail="Saved"),),
        workbook=Artifact(filename="results.xlsx", kind="workbook", size=5),
        jira=JiraReceipt(qa_claim_status="confirmed"),
    )
    store.save(receipt)
    evidence = store.directory(receipt.run_id) / "evidence"
    evidence.mkdir(exist_ok=True)
    (evidence / "results.xlsx").write_bytes(b"excel")
    first = asyncio.run(service.retry_publication(workspace_id, receipt.run_id))
    assert not first.jira.done_confirmed and not jira.transitions
    jira.comment_failure = None
    for _ in range(2):
        saved = asyncio.run(service.retry_publication(workspace_id, receipt.run_id))
        assert saved.jira.done_confirmed and saved.jira.status == "published", saved.jira.detail
    assert jira.transitions == ["done"]
    assert not jira.uploads and "Excel" not in jira.posts["100"]


def test_preview_only_blocks_real_acceptance_and_incomplete_evidence_cannot_close() -> None:
    case = CaseResult(case_id="TC-001", status="review", simulated=True, detail="Mock only")
    receipt = RunReceipt(
        run_id=uuid4(),
        workspace_id=uuid4(),
        jira_site=_JIRA,
        issue_key=_KEY,
        issue_title="Save draft",
        status="completed",
        plan=_plan(_case("Save draft")),
        results=(case,),
    )
    assert receipt.needs_block_transition and not receipt.acceptance_passed
    result = case.model_copy(update={"status": "passed", "simulated": False})
    complete = receipt.model_copy(update={"results": (result,)})
    assert complete.acceptance_passed and not complete.needs_block_transition
    assert not complete.model_copy(update={"results": ()}).acceptance_passed
    assert not complete.model_copy(
        update={"results": (result.model_copy(update={"simulated": None}),)}
    ).acceptance_passed
    assert not complete.model_copy(
        update={"plan": _plan(_case("Save"), _case("Read"))}
    ).acceptance_passed


def test_legacy_appended_result_still_verifies_the_original_blocker(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    service = _service(registry, workspace_id, jira)
    prefix = "Existing blocker"
    receipt = RunReceipt(
        run_id=uuid4(),
        workspace_id=workspace_id,
        jira_site=_JIRA,
        issue_key=_KEY,
        issue_title="Save draft",
        status="blocked",
        jira=JiraReceipt(
            comment_id="101",
            blocker_comment_id="101",
            blocker_previous_sha256=sha256(prefix.encode()).hexdigest(),
        ),
    )
    service.store(workspace_id).save(receipt)
    jira.posts["101"] = f"Edited prefix\nLumon Auto Test run {receipt.run_id}"

    async def run() -> None:
        retried = await service.retry_publication(workspace_id, receipt.run_id)
        assert retried.jira.status == "partial"
        assert "previous Jira blocker content" in retried.jira.detail
        assert not jira.comment_writes

    asyncio.run(run())


def test_revised_blocker_evidence_gets_its_own_reply_only_once(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    service = _service(registry, workspace_id, jira)
    store = service.store(workspace_id)
    receipt = RunReceipt(
        run_id=uuid4(),
        workspace_id=workspace_id,
        jira_site=_JIRA,
        issue_key=_KEY,
        issue_title="Save draft",
        status="blocked",
        detail="No QA environment.",
    )
    store.save(receipt)

    async def run() -> None:
        first = await service.retry_publication(workspace_id, receipt.run_id)
        assert first.jira.comment_id == "100" and first.jira.status == "published"
        original = jira.posts["100"]
        store.save(first.model_copy(update={"detail": "QA build is unavailable."}))
        revised = await service.retry_publication(workspace_id, receipt.run_id)
        assert revised.jira.status == "published" and revised.jira.comment_id == "101"
        assert jira.posts["100"] == original and "QA build is unavailable." in jira.posts["101"]
        verified = await service.retry_publication(workspace_id, receipt.run_id)
        assert verified.jira.status == "published" and verified.jira.comment_id == "101"
        assert jira.comment_writes == ["create", "reply:100"]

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
        assert retried.jira.status == "published" and jira.comment_writes == ["reply:101"]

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
        assert result.jira.status == "published" and result.jira.comment_id == "102"
        assert jira.rich_bodies["101"] == original and jira.comment_writes == ["reply:101"]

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
            _case("=1+1").model_copy(
                update={"test_data": "Synthetic account", "reference_repositories": ("backend",)}
            ),
            _case("Repeatable Web issue").model_copy(
                update={
                    "steps": (Step(platform="web", action="Inspect draft."),),
                }
            ),
            _case("Visual outcome"),
            _case("Needs a deployment probe", backends=("backend",)),
        ),
    )
    monkeypatch.setattr(Runtime, "record", _record)

    operations = AsyncMock(
        side_effect=[
            WebReply(_PASS, True, False),
            WebReply('{"status":"failed","detail":"Draft"}', True, False),
            WebReply(_PASS, False, False),
        ]
        * 2
    )
    monkeypatch.setattr(WebWindow, "explore", operations)

    async def run() -> None:
        first = await service.poll(workspace_id)
        assert first.status == "ran" and first.run_id is not None
        result = service.store(workspace_id).load(first.run_id)
        assert result.revisions[0].sha == head
        assert result.revisions[0].branch == "main"
        assert result.plan and "backend" in result.plan.gaps[-1]
        assert (root / "repos" / "app" / "index.html").read_text() == "installed revision"
        assert builds == [("web", "latest registered branch")]
        assert [case.status for case in result.results] == ["passed", "failed", "review", "blocked"]
        assert (
            sum("Inspect draft." in call.kwargs["prompt"] for call in operations.await_args_list)
            == 1
        )
        assert [(file.kind, file.attempt) for file in result.results[1].artifacts] == [
            ("video", 1),
            ("screenshot", 1),
        ]
        assert not result.results[3].artifacts
        assert result.jira.status == "published"
        assert all(not name.endswith(".png") for name in jira.uploads)
        assert jira.comment_writes == ["create"]
        assert "Repeatable Web issue" in jira.posts["100"] and "Saved" in jira.posts["100"]
        assert result.plan is not None
        assert result.workbook is None
        assert not tuple(service.store(workspace_id).directory(result.run_id).rglob("*.xlsx"))
        assert not any(name.endswith(".xlsx") for name in jira.uploads)
        assert "Synthetic account" not in jira.posts["100"]
        assert all(item.case_id in jira.posts["100"] for item in result.results)
        dashboard = DashboardService(registry=registry, state_root=registry.layout.root)
        prefix = f"/api/workspaces/{workspace_id}/auto-test/runs/{result.run_id}/artifacts"
        with TestClient(create_app(dashboard)) as client:
            detail = client.get(f"/api/workspaces/{workspace_id}/auto-test/runs/{result.run_id}")
            assert detail.status_code == 200
            assert detail.json()["revisions"][0]["sha"] == head
            assert detail.json()["builds"] == result.builds
            assert detail.json()["model_name"] == result.model_name
            assert detail.json()["gaps"] == list(result.plan.gaps)
            assert detail.json()["cases"][0]["test_data"] == "Synthetic account"
            assert detail.json()["cases"][0]["title"] == "=1+1"
            assert detail.json()["cases"][0]["status"] == "passed"
            assert detail.json()["cases"][0]["artifacts"]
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
        assert len(jira.posts) == 2 and jira.comment_writes == ["create", "reply:100"]
        assert str(retry.run_id) in jira.posts["101"] and str(retry.run_id) not in jira.posts["100"]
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

    monkeypatch.setattr(WebWindow, "explore", AsyncMock(return_value=WebReply(_PASS, True, False)))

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
        assert len(jira.files) == 1
        assert len(jira.uploads) == (2 if failure == "rejected" else 1)
        assert "/attachment/content/" in jira.posts["100"]
        await service.retry_publication(workspace_id, first.run_id)
        assert jira.comment_writes == ["create", "100"]

    asyncio.run(run())


def test_auto_test_run_deadline_cancels_pending_work(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    service = _service(registry, workspace_id, FakeJira())
    _fixture_builds(monkeypatch)
    assert auto_test.AUTO_TEST_TIMEOUT_SECONDS == 12 * 3600
    cleaned = asyncio.Event()

    async def pending(*args: object) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            cleaned.set()

    monkeypatch.setattr(auto_test, "AUTO_TEST_TIMEOUT_SECONDS", 0.02)
    monkeypatch.setattr(auto_test, "_execute", pending)
    asyncio.run(service.poll(workspace_id))
    run = service.store(workspace_id).list()[0]
    assert cleaned.is_set()
    assert run.status == "blocked" and "Time limit reached" in run.detail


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
        self: Runtime,
        platform: Platform,
        path: Path,
        *,
        target_name: str | None = None,
        login_account: str | None = None,
    ) -> AsyncGenerator[Recording]:
        async with _record(self, platform, path) as recording:
            async with owned_process((sys.executable, "-c", "import time; time.sleep(60)")) as proc:
                children.append(proc)
                yield recording

    async def operate(*args: object, **kwargs: object) -> None:
        reached.set()
        await asyncio.sleep(60)

    monkeypatch.setattr(Runtime, "record", record)
    monkeypatch.setattr(WebWindow, "explore", operate)

    async def run() -> None:
        pending = asyncio.create_task(service.poll(workspace_id))
        await asyncio.wait_for(reached.wait(), 10)
        store = service.store(workspace_id)
        active = store.list()[0]
        assert active.status == "running"
        assert (active.current_case_id, active.current_step, active.total_steps) == ("TC-001", 1, 1)
        assert (await service.poll(workspace_id, manual=True)).status == "busy"
        store.stop(active.run_id)
        await asyncio.wait_for(pending, 10)
        completed = store.load(active.run_id)
        assert completed.status == "stopped" and completed.results[0].status == "not_run"
        assert {item.kind for item in completed.artifacts} == {"video", "screenshot"}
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


def test_case_plan_requires_jira_criteria_and_a_primary_step() -> None:
    plan = _plan(_case("Save draft"))
    with pytest.raises(PreflightError, match="unsupported by Jira"):
        validate_plan(plan, JiraIssue(_KEY, "Save draft", "Unrelated text"))
    invalid = plan.cases[0].model_copy(update={"primary_platform": "ios"})
    with pytest.raises(PreflightError, match="primary platform"):
        validate_plan(_plan(invalid), JiraIssue(_KEY, "Save draft", _REQUIREMENT))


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
    assert "排程讀取回覆" in opened["source"]
    assert not diagram.exists()

    plan = PlannedTest(plan=_plan(_case("Save draft")), web=None, ios=None)
    runner = Mock(spec=CodexTestRunner)
    runner.turn = AsyncMock(return_value=plan.model_dump_json())
    planner = CasePlanner(runner)
    issue = JiraIssue(_KEY, "Save draft", _REQUIREMENT)
    asyncio.run(planner.generate(root, _settings(), issue, Sources(root, "diagram")))
    assert opened["source"] in runner.turn.await_args_list[-1].kwargs["instructions"]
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
    assert "A database is optional" in instructions
    assert "portal" not in instructions.lower()
    assert all(
        method in instructions for method in ("lookup", "fixture", "Computer Use", "mock_api")
    )
    assert "Legacy guidance for case planning." not in runner.turn.await_args_list[-1].args[0]
    assert "Legacy guidance for case planning." in legacy.read_text(encoding="utf-8")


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
    assert updated.json()["qa_environments"] == {"uat": ["https://uat.example.test"]}
    for internal in ("web", "ios", "qa_origins", "backends", "model", "web_build_override"):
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
    assert stored.ios == _settings().ios
    assert (
        dashboard.settings_store.load_test_platforms(workspace_id).platforms
        == _settings().platforms
    )
    assert stored.qa_origins == ("https://qa.example.test",)
    assert stored.qa_environments == {"uat": ("https://uat.example.test",)}
    assert client.get(f"/api/workspaces/{uuid4()}/auto-test/settings").status_code == 404
    assert client.get(prefix + "/runs").json() == {"runs": [], "poll": None, "starting": False}
    assert asyncio.run(auto_test.AutoTestService(registry).poll(workspace_id)).status == "disabled"


def test_dashboard_has_no_auto_test_mcp_settings(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    registry, workspace_id, _, _, _ = workspace
    discovery = AsyncMock()
    monkeypatch.setattr(CodexTestRunner, "available_mcp_servers", discovery)
    dashboard = DashboardService(registry=registry, state_root=registry.layout.root)
    path = f"/api/workspaces/{workspace_id}/auto-test"
    with TestClient(create_app(dashboard)) as client:
        defaults = client.get(path + "/settings").json()
        assert "use_capabilities" not in defaults and "allowed_mcp_servers" not in defaults
        assert client.get(path + "/mcp").status_code == 404
        assert client.put(path + "/settings", json={"allowed_mcp_servers": []}).status_code == 422
        assert client.put(path + "/settings", json={"use_capabilities": False}).status_code == 422
        assert (
            client.put(
                path + "/settings",
                headers={"Origin": "https://other.example.test"},
                json={"qa_status": "Verifying"},
            ).status_code
            == 403
        )
    discovery.assert_not_awaited()


@pytest.mark.parametrize(
    "app_url", ["", "https://qa.example.test/start"], ids=["local", "deployed"]
)
def test_legacy_web_settings_do_not_change_execution_mode(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    app_url: str,
) -> None:
    registry, workspace_id, root, _, sha = workspace
    setup = (TargetSetup(action="click", selector="#continue"),)
    environment = PlatformEnvironment(name="QA", kind="test", app_url=app_url, setup=setup)
    profile = PlatformProfile(
        name="Portal", platform="web", repository="app", environments=(environment,)
    )
    settings = AutoTestSettings(platforms=(profile,))
    store = WorkspaceSettingsStore(registry.layout.root)
    store.save(replace(store.load(workspace_id), auto_test=settings))
    path = store.path_for(workspace_id)
    path.write_text(
        path.read_text(encoding="utf-8")
        + '\n[auto_test.web]\nrepository = "retired"\nenvironment = "uat"\noutput = "dist"\n',
        encoding="utf-8",
    )
    loaded = store.load(workspace_id)
    assert loaded.auto_test.platforms == settings.platforms
    assert loaded.auto_test.web is not None and loaded.auto_test.web.repository == "retired"

    choice = WebChoice(
        repository="app",
        environment="test",
        directory=".",
        script=None,
        output=".",
        base_path="/",
        start_path="/",
    )
    monkeypatch.setattr(Runtime, "_chromium", AsyncMock(return_value=Mock(version="fixture")))
    directory = root / "build"

    async def run() -> None:
        sources = Sources(root, "legacy-web")
        try:
            async with AsyncExitStack() as stack:
                runtime = Runtime(loaded.auto_test, sources, directory, stack)
                await runtime.build("web", choice=choice)
                assert runtime.web is not None and runtime.web.setup == setup
                assert runtime.web.deployed == bool(app_url)
                if app_url:
                    assert runtime.web.start_url == app_url
                    assert not sources.revisions and not directory.exists()
                else:
                    assert sources.revisions[0].sha == sha
                    async with httpx.AsyncClient(trust_env=False) as client:
                        page = await client.get(runtime.web.start_url)
                    assert page.status_code == 200 and page.text == "latest registered branch"
        finally:
            await sources.close()

    asyncio.run(run())
    store.save(loaded)
    assert "[auto_test.web]" in path.read_text(encoding="utf-8")
    assert store.load(workspace_id) == loaded


def test_platform_profiles_round_trip_and_stale_edits(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
) -> None:
    registry, workspace_id, _, _, _ = workspace
    client = TestClient(
        create_app(DashboardService(registry=registry, state_root=registry.layout.root))
    )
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
    invalid_startup = client.put(path, json={"platforms": platforms}, headers=headers)
    assert invalid_startup.is_error
    assert "Set an App URL" in invalid_startup.text
    assert client.get(path).json() == first
    direct_url = "http://localhost:3000/production?view=login"
    platforms[0]["environments"] = [{**environments[0], "app_url": direct_url}, environments[1]]
    ios_env = {
        **environments[0],
        "build_command": "xcodebuild -sdk iphonesimulator",
        "app_path": "build/Fixture.app",
        "bundle_id": "com.example.fixture",
    }
    platforms[1]["environments"] = [ios_env, environments[1]]
    origins = {"test": ["https://api.example.test"]}
    saved = client.put(
        path, json={"platforms": platforms, "qa_environments": origins}, headers=headers
    )
    assert saved.status_code == 200
    assert saved.headers["cache-control"] == "no-store"
    assert saved.json()["qa_environments"] == origins
    reloaded = client.get(path).json()["platforms"]
    assert reloaded == saved.json()["platforms"]
    assert reloaded[0]["environments"][0]["app_url"] == direct_url
    assert reloaded[1]["environments"][0]["build_command"] == ios_env["build_command"]
    assert reloaded[1]["environments"][0]["app_path"] == ios_env["app_path"]
    assert reloaded[1]["environments"][0]["bundle_id"] == ios_env["bundle_id"]
    assert client.put(path, json={"platforms": []}, headers=headers).is_error
    assert client.put(path, json={"qa_environments": {}}, headers=headers).is_error
    assert client.get(path).json()["qa_environments"] == origins
    assert client.put(path, json={"platforms": [platforms[0], platforms[0]]}).status_code == 422
    assert client.put(
        path, json={"platforms": [{**platforms[0], "repository": "missing"}]}
    ).is_error
    assert (
        client.put(path, json={"trigger_jql": "project = DEMO"}).json()["platforms"]
        == saved.json()["platforms"]
    )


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


def test_new_plans_reject_legacy_selector_checks() -> None:
    case = _case("Save draft")
    with pytest.raises(ValidationError):
        Case.model_validate({**case.model_dump(), "checks": []})
    assert "checks" not in Case.model_json_schema()["properties"]
    assert "Check" not in PlannedTest.model_json_schema()["$defs"]


def test_planner_platform_context_omits_credentials_and_commands(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, root, _, _ = workspace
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
    uat = env.model_copy(
        update={
            "name": "UAT",
            "kind": "uat",
            "description": "Acceptance",
            "app_url": "https://uat.example.test/login",
            "accounts": (
                SavedLoginProfile(
                    username="fixture.uat.user",
                    note="Tester",
                    password=SecretStr("fixture-uat-password"),
                ),
            ),
        }
    )
    profile = PlatformProfile(name="Web", platform="web", repository="app", environments=(env, uat))
    build_command = "fixture-ios-builder --option opaque-value"
    qa_value = "qa-fixture-must-stay-local"
    monkeypatch.setenv("LUMON_QA_PASSWORD", qa_value)
    ios = PlatformProfile(
        name="Mobile",
        platform="ios",
        repository="app",
        environments=(
            PlatformEnvironment(
                name="QA",
                kind="test",
                build_command=build_command,
                description=f"{build_command}\n{qa_value}",
                app_path="build/Private.app",
                bundle_id="com.example.private",
            ),
        ),
    )
    settings = AutoTestSettings(platforms=(profile, ios))
    planned = PlannedTest(
        plan=_plan(_case("Save draft", "ios")),
        web=None,
        ios=None,
        ios_targets=(
            IosEnvironmentChoice(target="Mobile", repository="app", environment_name="QA"),
        ),
    )
    runner = Mock(spec=CodexTestRunner)
    runner.turn = AsyncMock(return_value=planned.model_dump_json())
    result = asyncio.run(
        CasePlanner(runner).generate(
            root,
            settings,
            JiraIssue(_KEY, "Save draft", f"{_REQUIREMENT} {qa_value} {build_command}"),
            Sources(root, "context"),
        )
    )
    assert result == planned
    prompt: str = runner.turn.await_args_list[0].args[0]
    evidence = json.loads(prompt.split("\n", 1)[1])
    assert evidence["configured_web_environment"] is None
    context = evidence["configured_platforms"]
    assert context[0]["environments"] == [
        {
            "name": "Test",
            "kind": "test",
            "description": "QA",
            "login_accounts": [{"id": "QA-1-1-1", "note": "Tester"}],
            "deployed": False,
            "app_url": "",
            "has_startup_command": True,
            "has_custom_build": False,
        },
        {
            "name": "UAT",
            "kind": "uat",
            "description": "Acceptance",
            "login_accounts": [{"id": "QA-1-2-1", "note": "Tester"}],
            "deployed": False,
            "app_url": "https://uat.example.test/login",
            "has_startup_command": True,
            "has_custom_build": False,
        },
    ]
    assert "LUMON_QA_" not in str(context)
    assert "do not run" not in str(context)
    assert "fixture-uat-password" not in prompt and "fixture.uat.user" not in prompt
    assert context[1]["environments"][0]["has_custom_build"] is True
    instructions = runner.turn.await_args_list[0].kwargs["instructions"]
    assert "Use ios_targets for named iOS choices" not in instructions
    tool = runner.turn.await_args_list[0].args[1]
    guide = asyncio.run(tool.handle({"action": "guide", "query": "ios"}))
    assert "Use ios_targets for named iOS choices" in guide["text"]
    assert "Android" not in guide["text"]
    for secret in (build_command, qa_value, "build/Private.app", "com.example.private"):
        assert secret not in prompt and secret not in instructions


@pytest.mark.parametrize("available", [True, False])
def test_planner_reads_only_enabled_redacted_capabilities(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    available: bool,
) -> None:
    _, _, root, _, _ = workspace
    catalog = CapabilityCatalog(root)
    secret = "fixture-planner-password"
    monkeypatch.setenv("LUMON_QA_PASSWORD", secret)
    template = (
        '---\nid = "{name}"\nname = "QA state"\nenabled = {enabled}\n'
        f'brief = "Check QA state {secret}"\n---\n\n'
        f"Use the QA article reference. Password {secret}\n"
    )
    entry = catalog.create(template.format(name="qa-state", enabled="true"))
    catalog.create(template.format(name="disabled-state", enabled="false"))
    path = root / entry.path
    (path.parent / "invalid.md").write_text("not a Capability")
    (path.parent / "symlink.md").symlink_to(path)
    settings = AutoTestSettings()
    case = _case("Fixture")
    planned = PlannedTest(plan=_plan(case), web=None, ios=None)
    discovery = AsyncMock(return_value=("qa_db",) if available else ())
    runner = Mock(spec=CodexTestRunner, available_mcp_servers=discovery)

    async def turn(prompt: str, tool: AutoTestTool, *args: object, **kwargs: object) -> str:
        evidence = json.loads(prompt.split("\n", 1)[1])
        assert tool.name == "source_context" and secret not in prompt
        assert evidence["available_mcp_servers"] == (["qa_db"] if available else [])
        assert evidence["workspace_capabilities"] == [
            {
                "capability_id": "qa-state",
                "name": "QA state",
                "brief": "Check QA state [REDACTED]",
            }
        ]
        for capability_id in ("qa-state", "disabled-state", "invalid", "symlink", "../workspace"):
            result = await tool.handle({"action": "capability", "query": capability_id})
            assert secret not in result["text"]
            if capability_id == "qa-state":
                assert "Use the QA article reference." in result["text"]
            else:
                assert result["text"] == "This Capability is unavailable or disabled."
        return planned.model_dump_json(exclude_defaults=True)

    runner.turn = AsyncMock(side_effect=turn)
    result = asyncio.run(
        CasePlanner(runner).generate(
            root, settings, JiraIssue(_KEY, "Fixture", _REQUIREMENT), Sources(root, "capability")
        )
    )
    assert result == planned
    discovery.assert_awaited_once_with(root)


@pytest.mark.parametrize("approved", [False, True])
def test_codex_mcp_is_disabled_except_for_approved_read_only_tools(
    tmp_path: Path, approved: bool
) -> None:
    async def run() -> None:
        inherited: dict[str, dict[str, object]] = {
            "other-worker": {"command": "unapproved"},
            "conflict": {"command": "old"},
            COMPUTER_USE_SERVER: {"command": "SkyComputerUseClient"},
        }
        workspace_configs: dict[str, dict[str, object]] = {
            "qa-db": {"command": "fixture-db", "args": ["--read-only"]},
            "other-workspace": {"command": "unapproved"},
            "disabled": {"command": "fixture", "enabled": False},
            "prod-db": {"url": "https://prod-db.example.test/mcp"},
            "qa-login": {"command": "fixture", "env_vars": ["LUMON_QA_PASSWORD"]},
            "conflict": {"command": "new"},
        }
        allowed = (
            ("qa-db", "disabled", "prod-db", "qa-login", "conflict", COMPUTER_USE_SERVER)
            if approved
            else ()
        )
        workspace_configs[COMPUTER_USE_SERVER] = inherited[COMPUTER_USE_SERVER]
        session = CodexTestSession(
            CodexTool(binary="fixture", environment={"LUMON_QA_PASSWORD": "browser-only"}),
            tmp_path,
            allowed_mcp_servers=allowed,
            workspace_mcp_configs=workspace_configs,
        )
        rpc = Mock(spec=CodexRpc, start=AsyncMock(), send=AsyncMock(), close=AsyncMock())
        notifications: asyncio.Queue[dict[str, object]] = asyncio.Queue()
        rpc.notifications = notifications
        starts: list[dict[str, object]] = []

        async def request(method: str, params: dict[str, object]) -> dict[str, object]:
            match method:
                case "initialize":
                    return {}
                case "config/read":
                    return {"config": {"mcp_servers": inherited}}
                case "thread/start":
                    starts.append(params)
                    return {"thread": {"id": f"thread-{len(starts)}"}}
                case "mcpServerStatus/list":
                    assert approved and params["threadId"] == "thread-1"
                    name = params["serverName"]
                    assert name in {"qa-db", "prod-db"}
                    return {
                        "data": [
                            {
                                "name": name,
                                "tools": {
                                    "read": {"name": "read", "annotations": {"readOnlyHint": True}},
                                    "write": {
                                        "name": "write",
                                        "annotations": {"readOnlyHint": False},
                                    },
                                    "unknown": {"name": "unknown"},
                                },
                            }
                        ]
                    }
                case "turn/start":
                    assert params["threadId"] == ("thread-2" if approved else "thread-1")
                    scope = {"threadId": params["threadId"], "turnId": "turn"}
                    if approved:
                        notifications.put_nowait(
                            {
                                "method": "item/completed",
                                "params": {
                                    **scope,
                                    "item": {
                                        "type": "mcpToolCall",
                                        "server": "qa-db",
                                        "tool": "read",
                                        "status": "completed",
                                        "result": {"content": ["QA"]},
                                    },
                                },
                            }
                        )
                    notifications.put_nowait(
                        {
                            "method": "item/completed",
                            "params": {
                                **scope,
                                "item": {"type": "agentMessage", "text": '{"fixture":true}'},
                            },
                        }
                    )
                    notifications.put_nowait(
                        {
                            "method": "turn/completed",
                            "params": {
                                **scope,
                                "turn": {"id": "turn", "status": "completed"},
                            },
                        }
                    )
                    return {"turn": {"id": "turn"}}
                case _:
                    raise AssertionError(method)

        async def handle(arguments: object) -> dict[str, str]:
            raise AssertionError(arguments)

        rpc.request = AsyncMock(side_effect=request)
        session.rpc = rpc
        tool = AutoTestTool("fixture", "Fixture tool", {"type": "object"}, handle, 1)
        try:
            await session.turn(
                "Fixture", tool, {"type": "object"}, instructions="Fixture.", timeout=3
            )
        finally:
            await session.close()

        assert len(starts) == (2 if approved else 1)
        assert "features.shell_tool=false" in rpc.start.await_args.kwargs["config"]
        assert "LUMON_QA_PASSWORD" not in rpc.start.await_args.args[2]
        for start in starts:
            assert start["sandbox"] == "read-only" and start["approvalPolicy"] == "never"
            servers = cast(dict[str, dict[str, dict[str, object]]], start["config"])["mcp_servers"]
            for name in inherited:
                assert servers[name] == {"enabled": False}
            assert servers.keys() <= inherited.keys() | (
                {"qa-db", "prod-db"} if approved else set()
            )
        if approved:
            assert "dynamicTools" not in starts[0]
            config = cast(dict[str, dict[str, dict[str, object]]], starts[-1]["config"])
            assert config["mcp_servers"]["qa-db"] == {
                **workspace_configs["qa-db"],
                "enabled_tools": ["read"],
                "default_tools_approval_mode": "writes",
                "tools": {"read": {"approval_mode": "writes"}},
            }
            assert config["mcp_servers"]["prod-db"]["enabled_tools"] == ["read"]
            assert session.successful_mcp_servers == {"qa-db"}
            assert session.observed_reference("QA")
            assert not session.observed_reference("invented")
            rpc.close.assert_awaited_once_with(kill_tools=True)
        else:
            assert not session.successful_mcp_servers

    asyncio.run(run())


@pytest.mark.parametrize(
    "source", ["inherited", "workspace", "desktop", "worker", "inherited-filter"]
)
@pytest.mark.parametrize("host", (*IosHost, _HOST))
def test_codex_session_loads_native_interaction_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, host: IosHost | ChromiumHost
) -> None:
    home = tmp_path / "home"
    desktop = home / ".codex"
    worker = home / ".lumon" / "codex-agent"
    if source in {"desktop", "worker"}:
        native_root = (worker if source == "worker" else desktop) / COMPUTER_USE_SERVER
    else:
        native_root = tmp_path / "configured-helper"
    native = native_root / (
        "Codex Computer Use.app/Contents/SharedSupport/SkyComputerUseClient.app/"
        "Contents/MacOS/SkyComputerUseClient"
    )
    native.parent.mkdir(parents=True)
    native.touch(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    native_config: dict[str, object] = {
        "command": str(native),
        "cwd": str(native_root),
        "args": ["mcp"],
        "enabled": False,
    }
    inherited: dict[str, dict[str, object]] = {"unapproved": {"command": "unapproved"}}
    workspace_configs: dict[str, dict[str, object]] = {
        "qa-db": {"command": "database"},
        "other-workspace": {"command": "x"},
    }
    if source.startswith("inherited"):
        inherited[COMPUTER_USE_SERVER] = native_config.copy()
        if source == "inherited-filter":
            inherited[COMPUTER_USE_SERVER]["enabled_tools"] = ["get_app_state"]
    elif source == "workspace":
        workspace_configs[COMPUTER_USE_SERVER] = native_config.copy()
    elif source == "desktop":
        # Codex Desktop writes paths relative to the bundled computer-use directory.
        (desktop / "config.toml").write_text(
            "[mcp_servers.computer-use]\n"
            f'command = "./{native.relative_to(native_root)}"\n'
            'cwd = "."\nargs = ["mcp"]\nenabled = false\n'
        )
    allowed = ("qa-db",) if source == "workspace" else ()

    async def run() -> None:
        session = CodexTestSession(
            CodexTool(binary="fixture", environment={"CODEX_HOME": str(worker)}),
            tmp_path,
            computer_use=host,
            allowed_mcp_servers=allowed,
            workspace_mcp_configs=workspace_configs,
        )
        rpc = Mock(spec=CodexRpc, start=AsyncMock(), send=AsyncMock(), close=AsyncMock())
        events: asyncio.Queue[dict[str, object]] = asyncio.Queue()
        rpc.notifications = events
        starts: list[dict[str, object]] = []

        async def request(method: str, params: dict[str, object]) -> dict[str, object]:
            if method == "initialize":
                return {}
            if method == "config/read":
                return {
                    "config": {
                        "mcp_servers": inherited,
                        "computer_use": {"macos": {"bundle_ids": {"com.example.other": "allow"}}},
                    }
                }
            if method == "thread/start":
                assert "dynamicTools" not in params
                starts.append(params)
                return {"thread": {"id": f"thread-{len(starts)}"}}
            if method == "mcpServerStatus/list":
                name = params["serverName"]
                if name == "qa-db":
                    tools = {
                        "read": {"name": "read", "annotations": {"readOnlyHint": True}},
                        "write": {"name": "write", "annotations": {"readOnlyHint": False}},
                    }
                else:
                    assert source == "inherited-filter" and name == "lumon-computer-use-probe"
                    tools = {
                        "get_app_state": {"name": "get_app_state"},
                        "click": {"name": "click", "annotations": {"readOnlyHint": False}},
                    }
                return {"data": [{"name": name, "tools": tools}]}

            assert method == "turn/start"
            scope = {"threadId": params["threadId"], "turnId": "native-turn"}
            for item in (
                {
                    "type": "mcpToolCall",
                    "server": COMPUTER_USE_SERVER,
                    "tool": "click",
                    "arguments": {"app": host.value},
                    "status": "completed",
                    "result": {"content": ["Observed the changed screen"]},
                },
                {"type": "agentMessage", "text": '{"status":"passed"}'},
            ):
                events.put_nowait({"method": "item/completed", "params": {**scope, "item": item}})
            events.put_nowait(
                {
                    "method": "turn/completed",
                    "params": {**scope, "turn": {"id": "native-turn", "status": "completed"}},
                }
            )
            return {"turn": {"id": "native-turn"}}

        rpc.request = AsyncMock(side_effect=request)
        session.rpc = rpc
        try:
            result = await session.turn(
                "Explore the simulator", None, {"type": "object"}, instructions="QA", timeout=3
            )
        finally:
            await session.close()

        assert result == '{"status":"passed"}'
        assert session.successful_mcp_servers == {COMPUTER_USE_SERVER}
        assert "features.shell_tool=false" in rpc.start.await_args.kwargs["config"]
        assert "features.computer_use=false" not in rpc.start.await_args.kwargs["config"]
        rpc.close.assert_awaited_once_with(kill_tools=True)
        assert len(starts) == (2 if allowed or source == "inherited-filter" else 1)
        assert all(
            start["sandbox"] == "read-only"
            and start["approvalPolicy"]
            == {"granular": {"mcp_elicitations": True, "rules": False, "sandbox_approval": False}}
            for start in starts
        )
        config = cast(dict[str, object], starts[-1]["config"])
        servers = cast(dict[str, dict[str, object]], config["mcp_servers"])
        assert servers.keys() == {"unapproved", COMPUTER_USE_SERVER, *allowed}
        assert servers["unapproved"] == {"enabled": False}
        access = cast(dict[str, object], config["computer_use"])
        assert access["default_app_access"] == "deny"
        assert access["macos"] == {"bundle_ids": {host.value: "allow", "com.example.other": "deny"}}
        native_server = servers[COMPUTER_USE_SERVER]
        assert native_server["enabled"] is True and native_server["args"] == ["mcp"]
        assert native_server["command"] == str(native) and native_server["cwd"] == str(native_root)
        if source == "inherited-filter":
            assert native_server["enabled_tools"] == ["click", "get_app_state"]
        else:
            assert "enabled_tools" not in native_server
        if allowed:
            assert servers["qa-db"]["enabled_tools"] == ["read"]

    asyncio.run(run())


@pytest.mark.parametrize(
    ("mode", "status", "detail"),
    [
        ("missing", "review", "No eligible Workspace MCP server"),
        ("unavailable", "review", "MCP discovery failed"),
        ("unverified", "review", "No read-only MCP tool confirmed"),
        ("mismatch", "review", "Draft"),
        ("matched", "passed", "Saved"),
    ],
)
def test_capability_checks_follow_ui_and_export_redacted_evidence(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    status: str,
    detail: str,
) -> None:
    registry, workspace_id, root, _, _ = workspace
    service = _service(registry, workspace_id, FakeJira())
    before = service.settings_store.load(workspace_id)
    profile = PlatformProfile(
        name="Portal",
        platform="web",
        repository="app",
        environments=(
            PlatformEnvironment(name="QA", kind="test", app_url="https://qa.example.test"),
        ),
    )
    settings = before.auto_test.model_copy(update={"platforms": (profile,)})
    discovery = AsyncMock(
        return_value=() if mode == "missing" else ("qa-db",),
        side_effect=PreflightError("MCP discovery failed.") if mode == "unavailable" else None,
    )
    monkeypatch.setattr(CodexTestRunner, "available_mcp_servers", discovery)
    service.settings_store.save(replace(before, auto_test=settings))
    expected = "Verify the QA article is published."
    case = _case("Publish").model_copy(
        update={"capability_checks": (expected,), "test_data": "QA article 16"}
    )
    monkeypatch.setattr(CodexTestRunner, "require_ready", AsyncMock())
    monkeypatch.setattr(Runtime, "_chromium", AsyncMock(return_value=Mock(version="fixture")))
    monkeypatch.setattr(
        CasePlanner,
        "generate",
        AsyncMock(return_value=PlannedTest(plan=_plan(case), web=None, ios=None)),
    )
    secret = "fixture-private-value"
    monkeypatch.setenv("LUMON_QA_ACCOUNT_SECRET", secret)
    events: list[str] = []

    @asynccontextmanager
    async def record(build: WebBuild, path: Path, **kwargs: object) -> AsyncGenerator[Recording]:
        try:
            yield Recording(_window(), path, time.monotonic())
        finally:
            events.append("ui recorded")
            path.write_bytes(b"fixture recording" * 20)

    async def turn(prompt: str, tool: AutoTestTool, *args: object, **kwargs: object) -> str:
        assert events == ["ui action", "ui recorded"] and tool.name == "capability_context"
        assert "QA article 16" in prompt and secret not in prompt
        assert json.loads(prompt)["qa_environments"] == [
            {"platform": "web", "target": None, "name": "QA", "kind": "test"}
        ]
        return json.dumps(
            {
                "checks": [
                    {
                        "number": 1,
                        "server": "qa-db",
                        "status": "mismatch" if mode == "mismatch" else "matched",
                        "actual": ("Draft" if mode == "mismatch" else "Published") + f" {secret}",
                    }
                ]
            }
        )

    @asynccontextmanager
    async def session(
        self: CodexTestRunner,
        *,
        allowed_mcp_servers: tuple[str, ...] = (),
        workspace: Path | None = None,
    ) -> AsyncGenerator[CodexTestSession]:
        session = Mock(spec=CodexTestSession)
        if allowed_mcp_servers:
            assert workspace == root and allowed_mcp_servers == ("qa-db",)
            session.successful_mcp_servers = set() if mode == "unverified" else {"qa-db"}
            session.turn = AsyncMock(side_effect=turn)
        yield session

    async def explore(*args: object, **kwargs: object) -> WebReply:
        events.append("ui action")
        return WebReply(_PASS, True, False)

    monkeypatch.setattr(CodexTestRunner, "session", session)
    monkeypatch.setattr("lumon.auto_test.runtime._web_recording", record)
    monkeypatch.setattr(WebWindow, "explore", explore)
    poll = asyncio.run(service.poll(workspace_id))
    assert poll.run_id is not None
    store = service.store(workspace_id)
    run = store.load(poll.run_id)
    (result,) = run.results
    assert result.status == status and detail in result.detail
    ui, capability = result.observations
    assert ui.matched and ui.platform == "web"
    assert capability.platform == "capability" and capability.expected == expected
    assert capability.target == ("qa-db" if mode in {"matched", "mismatch"} else None)
    assert capability.matched == (mode == "matched") and capability.recording is None
    assert run.workbook is None
    assert "TC-001" in report(run, "marker").markdown()
    log = store.log(run.run_id, Redactor()).read()
    assert "TC-001 capability" in log and secret not in log and secret not in run.model_dump_json()
    if mode in {"matched", "mismatch"}:
        assert "[REDACTED]" in capability.actual


@pytest.mark.parametrize("with_web", [False, True], ids=["ios", "web-ios"])
def test_capability_checks_use_selected_ios_and_web_environments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_web: bool
) -> None:
    profiles = (
        PlatformProfile(
            name="Mobile",
            platform="ios",
            repository="app",
            environments=(
                PlatformEnvironment(name="Default", kind="test"),
                PlatformEnvironment(name="Device QA", kind="uat", build_command="build-uat"),
            ),
        ),
        PlatformProfile(
            name="Portal",
            platform="web",
            repository="app",
            environments=(
                PlatformEnvironment(
                    name="Web QA", kind="staging", app_url="https://qa.example.test"
                ),
            ),
        ),
    )
    target = "Mobile" if with_web else None
    ios = Step(platform="ios", target=target, action="Check the saved draft.")
    web = Step(platform="web", target="Portal", action="Save the draft.")
    case = _case("Verify the draft", "ios").model_copy(
        update={
            "steps": (web, ios) if with_web else (ios,),
            "capability_checks": ("Draft exists.",),
        }
    )
    build = IosBuild(tmp_path / "Fixture.app", "com.example.fixture", "fixture-ios")
    monkeypatch.setattr(Runtime, "_build_ios", AsyncMock(return_value=(build, "fixture-build")))
    monkeypatch.setattr(Runtime, "_chromium", AsyncMock(return_value=Mock(version="fixture")))
    discovery = AsyncMock(return_value=("qa-db",))
    turn = AsyncMock(
        return_value='{"checks":[{"number":1,"server":"qa-db","status":"matched","actual":"Draft"}]}'
    )

    @asynccontextmanager
    async def session(
        *, allowed_mcp_servers: tuple[str, ...], workspace: Path
    ) -> AsyncGenerator[CodexTestSession]:
        assert allowed_mcp_servers == ("qa-db",) and workspace == tmp_path
        yield Mock(spec=CodexTestSession, successful_mcp_servers={"qa-db"}, turn=turn)

    codex = Mock(spec=CodexTestRunner, available_mcp_servers=discovery, session=session)

    async def run() -> None:
        async with AsyncExitStack() as stack:
            runtime = Runtime(
                AutoTestSettings(platforms=profiles),
                Sources(tmp_path, "capability"),
                tmp_path,
                stack,
            )
            if with_web:
                await runtime.build("web", target_name="Portal")
            (missing,) = await compare_capabilities(runtime, codex, case, "TC-001", 1)
            assert missing.status == "review" and "iOS QA build is unavailable" in missing.actual
            discovery.assert_not_awaited()
            await runtime.build(
                "ios",
                target_name=target,
                choice=IosEnvironmentChoice(repository="app", environment_name="Device QA"),
            )
            (observation,) = await compare_capabilities(runtime, codex, case, "TC-001", 1)
        assert observation.matched and observation.status == "passed"

    asyncio.run(run())
    discovery.assert_awaited_once_with(tmp_path)
    (comparison,) = turn.await_args_list
    expected = [{"platform": "ios", "target": target, "name": "Device QA", "kind": "uat"}]
    if with_web:
        expected.insert(
            0, {"platform": "web", "target": "Portal", "name": "Web QA", "kind": "staging"}
        )
    assert json.loads(comparison.args[0])["qa_environments"] == expected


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


def test_command_keeps_a_bounded_redacted_log_and_reports_the_failure_stage(tmp_path: Path) -> None:
    path = tmp_path / "run.log"
    log = RunLog(path, Redactor(qa_values=("sample qa pass",), commands=("private launch",)))
    script = """\
import sys
print("build line " * 80 + "\\n", end="", flush=True)
print("build output\\n" * 32000, end="", flush=True)
print("starting private launch", flush=True)
print('password="sample different pass"', file=sys.stderr)
print("sample qa pass", file=sys.stderr)
print("Missing dependency in lockfile", file=sys.stderr)
sys.exit(7)
"""
    with pytest.raises(PreflightError, match=r"Web build step 2 failed \(exit 7\)") as failed:
        asyncio.run(command((sys.executable, "-c", script), label="Web build step 2", log=log))
    contents = path.read_text()
    assert path.stat().st_size <= MAX_LOG_BYTES
    assert "Earlier output omitted" in contents and "build output" in contents
    for text in (contents, str(failed.value)):
        assert "Missing dependency in lockfile" in text
        assert "[REDACTED]" in text
        assert all(
            secret not in text
            for secret in ("sample qa pass", "sample different pass", "private launch")
        )


def test_build_failure_retains_encoding_cause_before_long_stack_trace() -> None:
    script = """
import sys
print("WARNING: CocoaPods requires your terminal to be using UTF-8 encoding.")
print("Encoding::CompatibilityError: Unicode Normalization not appropriate for ASCII-8BIT")
for i in range(60):
    print(f"trace {i} in report_error")
print("CocoaPods installation failed")
print("Command failed: yarn ios:prepare")
sys.exit(1)
"""
    with pytest.raises(PreflightError) as failed:
        asyncio.run(command((sys.executable, "-c", script), label="Custom iOS simulator build"))
    detail = str(failed.value)
    assert "UTF-8" in detail and "ASCII-8BIT" in detail and "yarn ios:prepare" in detail


def test_command_can_read_stdout_and_log_both_streams(tmp_path: Path) -> None:
    log = RunLog(tmp_path / "run.log", Redactor())
    result = asyncio.run(
        command(
            (sys.executable, "-c", "import sys; print('stdout'); print('stderr', file=sys.stderr)"),
            label="Run configured tool",
            read=True,
            log=log,
        )
    )
    assert result == b"stdout\n"
    assert all(line in log.read().splitlines() for line in ("stdout", "stderr"))


@pytest.mark.parametrize(
    "url",
    [
        "ftp://qa.example.test",
        "https:///path",
        "https://user:private@qa.example.test",
        "https://<not-a-host>/path",
        "https://qa.example.test\\@prod.example.test",
        "http://[::1]invalid",
        "http://localhost:65536",
    ],
)
def test_app_url_requires_a_credential_free_http_url(url: str) -> None:
    with pytest.raises(ValidationError):
        PlatformEnvironment(name="QA", kind="test", app_url=url)


@pytest.mark.parametrize(
    ("url", "endpoint"),
    [
        ("http://localhost:3000/production?view=list", "http://localhost:3000"),
        ("http://127.0.0.1:8080/?next=/prod", "http://127.0.0.1:8080"),
        ("https://prod.example.test:443/%70roduction", "https://prod.example.test"),
    ],
)
def test_app_url_allows_http_production_and_queries(url: str, endpoint: str) -> None:
    environment = PlatformEnvironment(name="QA", kind="test", app_url=url)
    assert environment.app_url == url
    assert origin(environment.app_url) == endpoint


def test_startup_command_rejects_null_and_is_hidden_from_repr() -> None:
    with pytest.raises(ValidationError, match="invalid character"):
        PlatformEnvironment(name="QA", kind="test", startup_command="bad\0command")
    command_text = "private startup script"
    environment = PlatformEnvironment(name="QA", kind="test", startup_command=command_text)
    assert command_text not in repr(environment)


@pytest.mark.parametrize("mode", ["ready", "early-exit", "timeout", "cancel"])
def test_web_startup_uses_the_pinned_worktree_and_cleans_up(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    _, _, root, _, sha = workspace
    canonical = root / "repos" / "app"
    (canonical / "index.html").write_text("local edit")
    before = _git(canonical, "worktree", "list", "--porcelain")
    before_status = _git(canonical, "status", "--porcelain")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    app_url = f"http://127.0.0.1:{port}/index.html?qa=1"
    password = "fixture-startup-password"
    receipt = tmp_path / "startup-receipt"
    child_receipt = tmp_path / "startup-child"
    script = tmp_path / "startup.py"
    script.write_text(
        dedent(f"""\
        import os
        import subprocess
        import sys
        import time
        from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
        from pathlib import Path

        Path("generated.txt").write_text("build output")
        Path({str(receipt)!r}).write_text(f"{{os.getpid()}}\\n{{Path.cwd()}}")
        if {mode!r} == "early-exit":
            child = (
                "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "open('child-ready', 'w').close(); time.sleep(60)"
            )
            spawned = subprocess.Popen([sys.executable, "-c", child])
            Path({str(child_receipt)!r}).write_text(str(spawned.pid))
            while not Path("child-ready").exists():
                time.sleep(0.01)
            sys.exit({("Missing fixture dependency " + password)!r})
        print("Startup fixture launched", {password!r}, flush=True)
        if {mode!r} != "ready":
            time.sleep(60)
        class Handler(SimpleHTTPRequestHandler):
            def do_GET(self):
                if not Path("health-checked").exists():
                    Path("health-checked").touch()
                    self.send_error(503)
                    return
                super().do_GET()
        ThreadingHTTPServer(("127.0.0.1", {port}), Handler).serve_forever()
        """)
    )
    startup = f"exec {shlex.join((sys.executable, str(script)))}"

    environment = PlatformEnvironment(
        name="QA",
        kind="test",
        app_url=app_url,
        startup_command=startup,
        accounts=(
            SavedLoginProfile(note="QA", username="qa.web.user", password=SecretStr(password)),
        ),
    )
    settings = AutoTestSettings(
        platforms=(
            PlatformProfile(
                name="Portal",
                platform="web",
                repository="app",
                environments=(environment,),
            ),
        )
    )
    chromium = AsyncMock(return_value=Mock(version="fixture"))
    monkeypatch.setattr(Runtime, "_chromium", chromium)
    monkeypatch.setattr("lumon.auto_test.process._STOP_TIMEOUT", 0.3)
    monkeypatch.setattr(
        "lumon.auto_test.runtime._WEB_STARTUP_TIMEOUT", 1 if mode == "timeout" else 10
    )
    log = RunLog(tmp_path / "run.log", Redactor.from_settings(settings, {}))

    async def run() -> None:
        sources = Sources(root, "startup")
        try:
            async with AsyncExitStack() as stack:
                runtime = Runtime(settings, sources, tmp_path / "build", stack, log=log)
                if mode == "ready":
                    identity = await runtime.build("web")
                    assert sha in identity and runtime.web is not None
                    assert runtime.web.start_url == app_url and not runtime.web.deployed
                    assert await runtime.build("web", target_name="Portal") == identity
                    _, directory = receipt.read_text().splitlines()
                    checkout = Path(directory)
                    assert checkout.is_relative_to(root / "lumon" / "worktrees")
                    assert _git(checkout, "rev-parse", "HEAD") == sha
                    assert _git(checkout, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
                    assert (checkout / "health-checked").is_file()
                    async with httpx.AsyncClient(trust_env=False) as client:
                        page = await client.get(app_url)
                    assert page.text == "latest registered branch"
                    chromium.assert_awaited_once()
                elif mode == "cancel":
                    task = asyncio.create_task(runtime.build("web"))
                    async with asyncio.timeout(10):
                        while not receipt.exists():
                            await asyncio.sleep(0.05)
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                else:
                    expected = (
                        "exited before the App URL was ready"
                        if mode == "early-exit"
                        else "timed out"
                    )
                    with pytest.raises(PreflightError, match=expected) as failed:
                        await runtime.build("web")
                    if mode == "early-exit":
                        assert "Missing fixture dependency [REDACTED]" in str(failed.value)
                    chromium.assert_not_awaited()
                if mode != "ready":
                    _, directory = receipt.read_text().splitlines()
                    assert not Path(directory).exists()
        finally:
            await sources.close()

    asyncio.run(run())
    pid, directory = receipt.read_text().splitlines()
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid), 0)
    if mode == "early-exit":
        child_state = subprocess.run(
            ("ps", "-o", "stat=", "-p", child_receipt.read_text()),
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        assert not child_state or child_state.startswith("Z")
    assert not Path(directory).exists()
    assert _git(canonical, "worktree", "list", "--porcelain") == before
    assert _git(canonical, "status", "--porcelain") == before_status
    assert (canonical / "index.html").read_text() == "local edit"
    assert not (canonical / "generated.txt").exists()
    if mode != "cancel":
        assert "[REDACTED]" in log.read()
    assert password not in log.path.read_text()


def test_standard_build_requires_the_workspace_environment(tmp_path: Path) -> None:
    directory = tmp_path.resolve()
    (directory / "package-lock.json").write_text("{}")
    package = directory / "package.json"
    choice = WebChoice(
        repository="app",
        environment="staging",
        directory=".",
        script="build",
        output="dist",
        base_path="/",
        start_path="/",
    )
    package.write_text(json.dumps({"scripts": {"build": "vite build"}}))
    target = web_target(choice, directory, configured_environment="staging")
    assert target.build == (("npm", "ci"), ("npm", "run", "build"))
    package.write_text(
        json.dumps({"scripts": {"build": "vite build", "build:staging": "staging-build"}})
    )
    with pytest.raises(PreflightError, match="Select the declared Web build"):
        web_target(choice, directory, configured_environment="staging")
    package.write_text(json.dumps({"scripts": {"build": "vite build --mode production"}}))
    assert web_target(choice, directory, configured_environment="staging").build == target.build
    for script in ("build:prod", "build:staging-production"):
        package.write_text(json.dumps({"scripts": {script: "vite build --mode production"}}))
        declared = choice.model_copy(update={"script": script})
        assert web_target(declared, directory).build[-1] == ("npm", "run", script)


@pytest.mark.parametrize("selected", [False, True])
def test_deployed_qa_uses_the_configured_url_and_runs_setup_before_recording(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    selected: bool,
) -> None:
    _, _, root, _, _ = workspace
    first = PlatformEnvironment(
        name="QA", kind="test", app_url="http://localhost:3000/production?view=list"
    )
    other = PlatformEnvironment(
        name="Partner QA",
        kind="test",
        app_url="https://partner.example.test/login",
        setup=(
            TargetSetup(action="fill", selector="#account", environment_variable="LUMON_QA_SIGNIN"),
        ),
    )
    profile = PlatformProfile(
        name="Portal", platform="web", repository="app", environments=(first, other)
    )
    settings = AutoTestSettings(
        platforms=(profile,), qa_environments={"test": ("https://api.example.test",)}
    )
    choice = (
        WebChoice(
            repository="app",
            environment="test",
            environment_name="Partner QA",
            directory=".",
            script=None,
            output="unneeded",
            base_path="/",
            start_path="/",
        )
        if selected
        else None
    )
    target = other if selected else first
    monkeypatch.setenv("LUMON_QA_SIGNIN", "fixture-login")
    events: Mock = Mock()
    page = Mock(spec=Page, url=target.app_url, is_closed=Mock(return_value=False))
    page.goto = AsyncMock()
    fill = AsyncMock()
    element = Mock(evaluate=AsyncMock(return_value=True), fill=fill)
    page.locator = Mock(return_value=Mock(element_handle=AsyncMock(return_value=element)))
    monkeypatch.setattr("lumon.auto_test.runtime.chromium_host", Mock(return_value=_HOST))
    page.screencast = Mock(start=AsyncMock(), stop=AsyncMock())
    context = Mock(
        new_page=AsyncMock(return_value=page),
        route=AsyncMock(),
        new_cdp_session=AsyncMock(return_value=Mock(send=AsyncMock())),
        route_web_socket=AsyncMock(),
        close=AsyncMock(),
    )
    page.context = context
    browser = Mock(spec=Browser, version="fixture", new_context=AsyncMock(return_value=context))
    events.attach_mock(page.goto, "goto")
    events.attach_mock(fill, "fill")
    events.attach_mock(page.screencast.start, "start")
    monkeypatch.setattr(Runtime, "_chromium", AsyncMock(return_value=browser))
    monkeypatch.setattr(
        "lumon.auto_test.runtime.command", AsyncMock(side_effect=AssertionError("build"))
    )

    async def run() -> None:
        sources = Sources(root, "deployed")
        async with AsyncExitStack() as stack:
            runtime = Runtime(settings, sources, root / "build", stack)
            summary = await runtime.build("web", choice=choice)
            assert target.name in summary and not sources.revisions
            async with runtime.record("web", root / "fixture.webm") as recording:
                assert isinstance(recording, Recording)
                assert recording.window.page == page
                await recording.window.require_target()
        assert not (root / "build").exists()

    asyncio.run(run())
    page.goto.assert_awaited_once_with(target.app_url, wait_until="domcontentloaded", timeout=25000)
    context.route.assert_not_called()
    context.route_web_socket.assert_not_called()
    context.new_cdp_session.assert_not_called()
    page.on.assert_not_called()
    assert [event[0] for event in events.mock_calls] == (
        ["goto", "fill", "start"] if selected else ["goto", "start"]
    )
    if selected:
        fill.assert_awaited_once_with("fixture-login", timeout=15000)


def test_playwright_launches_local_visible_chromium_with_a_filtered_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    launch = AsyncMock()
    browser = launch.return_value

    @asynccontextmanager
    async def playwright() -> AsyncGenerator[Playwright]:
        chromium = Mock(launch=launch)
        yield cast(Playwright, Mock(chromium=chromium))

    monkeypatch.setattr("lumon.auto_test.isolation.async_playwright", playwright)
    monkeypatch.setenv("LUMON_QA_BROWSER_PASSWORD", "browser-fixture-password")

    async def run() -> None:
        async with local_chromium() as launched:
            assert launched is browser

    asyncio.run(run())
    assert launch.await_count == 1 and launch.await_args is not None
    options = launch.await_args.kwargs
    assert options["headless"] is False and "executable_path" not in options
    assert "LUMON_QA_BROWSER_PASSWORD" not in options["env"]


def test_deployed_qa_checks_configured_backend_revisions(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, root, _, sha = workspace
    url = "https://qa.example.test"
    environment = PlatformEnvironment(name="QA", kind="test", app_url=url + "/index")
    profile = PlatformProfile(
        name="Web", platform="web", repository="app", environments=(environment,)
    )
    settings = AutoTestSettings(
        platforms=(profile,),
        qa_environments={"test": ("https://qa.example.test",)},
        backends=(
            QABackend(
                repository="app", environment="uat", version_url="https://uat.example.test/version"
            ),
            QABackend(repository="app", version_url="https://qa.example.test/version"),
            QABackend(
                repository="unrelated",
                environment="test",
                version_url="https://other.example.test/version",
            ),
        ),
    )
    monkeypatch.setattr(Runtime, "_chromium", AsyncMock(return_value=Mock(version="fixture")))
    fetched: list[str] = []
    revision = sha

    def probe(request: httpx.Request) -> httpx.Response:
        fetched.append(str(request.url))
        return httpx.Response(200, json={"revision": revision})

    transport = httpx.MockTransport(probe)
    client_type = httpx.AsyncClient

    def scoped_client(
        *, timeout: float, follow_redirects: bool, trust_env: bool
    ) -> httpx.AsyncClient:
        assert not follow_redirects and not trust_env
        return client_type(transport=transport, timeout=timeout)

    monkeypatch.setattr("lumon.auto_test.runtime.httpx.AsyncClient", scoped_client)

    async def run() -> None:
        nonlocal revision
        sources = Sources(root, "deployed-backend")
        try:
            async with AsyncExitStack() as stack:
                runtime = Runtime(settings, sources, root / "build", stack)
                await runtime.build("web")
                await runtime.verify_backends(())
                revision = "a" * 40
                with pytest.raises(PreflightError, match="does not match the pinned revision"):
                    await runtime.verify_backends(())
        finally:
            await sources.close()

    asyncio.run(run())
    assert fetched == ["https://qa.example.test/version"] * 2


def test_worker_records_the_redacted_driver_error_for_the_run_and_case(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    registry, workspace_id, _, _, _ = workspace
    service = _service(registry, workspace_id, FakeJira())
    _fixture_builds(monkeypatch, _plan(_case("Save draft")))
    monkeypatch.setattr(Runtime, "record", _record)
    monkeypatch.setenv("LUMON_QA_DRIVER_PASSWORD", "fixture-private-password")

    async def fail(*args: object, **kwargs: object) -> None:
        raise PlaywrightError(
            "Save button failed on https://qa.example.test/app?key=fixture-private-password"
        )

    monkeypatch.setattr(WebWindow, "explore", fail)
    polled = asyncio.run(service.poll(workspace_id))
    assert polled.run_id is not None
    store = service.store(workspace_id)
    receipt = store.load(polled.run_id)
    assert receipt.status == "blocked" and receipt.has_log
    for text in (receipt.detail, receipt.results[0].detail, store.log(receipt.run_id).read()):
        assert "Save button failed" in text
        assert "fixture-private-password" not in text


@pytest.mark.parametrize(
    "app_url", ["", "http://localhost:3000/production?mode=uat"], ids=["local", "direct"]
)
def test_public_preflight_and_cli_report_only_credential_presence(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    app_url: str,
) -> None:
    from lumon.cli.commands import auto_test as cli

    registry, workspace_id, root, _, _ = workspace
    service = _service(registry, workspace_id, FakeJira())
    before = service.settings_store.load(workspace_id)
    setup = TargetSetup(action="fill", selector="#user", environment_variable="LUMON_QA_USER")
    environment = PlatformEnvironment(name="QA", kind="staging", app_url=app_url, setup=(setup,))
    profile = PlatformProfile(
        name="Portal", platform="web", repository="app", environments=(environment,)
    )
    mobile = PlatformProfile(
        name="Mobile",
        platform="ios",
        repository="app",
        environments=(
            PlatformEnvironment(
                name="QA",
                kind="staging",
                accounts=(SavedLoginProfile(username="fixture-saved-user", note="QA account"),),
                setup=(
                    TargetSetup(
                        action="fill",
                        selector="username",
                        environment_variable=QA_USERNAME_VARIABLE,
                    ),
                ),
            ),
        ),
    )
    settings = before.auto_test.model_copy(update={"platforms": (profile, mobile)})
    service.settings_store.save(replace(before, auto_test=settings))
    snapshot = service.settings_store.raw_snapshot(workspace_id)
    _fixture_builds(monkeypatch)
    monkeypatch.setattr(
        "lumon.auto_test.preflight.verify_jira_connection",
        AsyncMock(return_value=JiraConnectionResult(True, "QA project is readable.")),
    )
    native = AsyncMock()
    monkeypatch.setattr(
        "lumon.auto_test.preflight.simulator_host",
        AsyncMock(return_value=(IosHost.SIMULATOR, Path("/test/Simulator.app"))),
    )
    monkeypatch.setattr(CodexTestRunner, "require_computer_use", native)
    monkeypatch.setattr(CodexTestRunner, "available_mcp_servers", AsyncMock(return_value=()))

    def tool_path(name: str) -> str:
        assert name == "xcrun"
        return f"/fixture/{name}"

    monkeypatch.setattr("lumon.auto_test.preflight.shutil", SimpleNamespace(which=tool_path))
    simulator = AsyncMock(return_value=("fixture-iphone", "fixture-runtime"))
    monkeypatch.setattr("lumon.auto_test.preflight.available_iphone", simulator)
    launches: list[str] = []

    @asynccontextmanager
    async def chromium() -> AsyncGenerator[Browser]:
        launches.append("chromium")
        page = Mock(goto=AsyncMock(), bring_to_front=AsyncMock())
        yield cast(
            Browser, Mock(spec=Browser, version="fixture", new_page=AsyncMock(return_value=page))
        )
        page.bring_to_front.assert_not_awaited()

    monkeypatch.setattr("lumon.auto_test.preflight.local_chromium", chromium)
    monkeypatch.setattr("lumon.auto_test.preflight.chromium_host", Mock(return_value=_HOST))
    monkeypatch.setattr(cli, "AutoTestService", lambda: service)
    monkeypatch.delenv("LUMON_QA_USER", raising=False)
    report = asyncio.run(service.preflight(workspace_id))
    assert not report.ready and report.qa_variables == {"LUMON_QA_USER": False}
    assert any(check.name == "iOS" and check.status == "ready" for check in report.checks)
    assert any(
        check.name == "Playwright Chromium" and check.status == "ready" for check in report.checks
    )
    assert any(
        check.name == "Capability checks" and check.status == "skipped" for check in report.checks
    )
    CapabilityCatalog(root).create(
        '---\nid = "qa-cli"\nname = "QA CLI"\nenabled = true\n'
        'brief = "Read QA state"\n---\n\nRead QA records with the local CLI.\n'
    )
    monkeypatch.setenv("LUMON_QA_USER", "fixture-user-value")
    checked = CliRunner().invoke(
        cli.test_app, ["check", "--workspace-id", str(workspace_id), "--json"]
    )
    assert checked.exit_code == 0, checked.output
    assert json.loads(checked.output)["qa_variables"] == {"LUMON_QA_USER": True}
    assert any(
        item["name"] == "Capability checks"
        and item["status"] == "ready"
        and "CLI" in item["detail"]
        for item in json.loads(checked.output)["checks"]
    )
    assert "fixture-user-value" not in checked.output
    assert "fixture-saved-user" not in checked.output
    assert launches == ["chromium", "chromium"]
    assert simulator.await_count == 2
    assert native.await_count == 4
    native.assert_any_await(root, IosHost.SIMULATOR)
    native.assert_any_await(root, _HOST)
    native.side_effect = PreflightError("Set up Codex Computer Use on the Auto Test worker.")
    missing_native = asyncio.run(service.preflight(workspace_id))
    assert not missing_native.ready
    assert any(
        check.name == "Playwright Chromium"
        and check.status == "blocked"
        and "Computer Use" in check.detail
        for check in missing_native.checks
    )
    assert any(
        check.name == "iOS" and check.status == "blocked" and "Computer Use" in check.detail
        for check in missing_native.checks
    )
    assert service.settings_store.raw_snapshot(workspace_id) == snapshot
    assert not service.store(workspace_id).list()


def test_planner_accepts_list_and_punctuation_changes_but_still_requires_the_quote() -> None:
    quote = "已儲存草稿。重新開啟後，顯示原內容。"
    issue = JiraIssue(_KEY, "Draft", "驗收條件\n1. 已儲存草稿.\n* 重新開啟後, 顯示原內容.")
    plan = CasePlan(
        criteria=(AcceptanceCriterion(id="AC-1", quote=quote.replace("。重", "。 重"), gap=None),),
        cases=(),
        gaps=(),
    )
    assert validate_plan(plan, issue).criteria == plan.criteria
    altered = plan.criteria[0].model_copy(update={"quote": quote.replace("原內容", "其他資料")})
    with pytest.raises(PreflightError, match="unsupported by Jira"):
        validate_plan(plan.model_copy(update={"criteria": (altered,)}), issue)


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
    assert "The iOS Simulator uses the host network" in instructions
    assert "take precedence over older workflow" in instructions
    assert "Return a null iOS target until the simulator has network isolation." in instructions


def test_ios_setup_checks_the_owned_app_and_unique_element(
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
    step = TargetSetup(action="wait", selector="draft-status")

    async def run() -> None:
        await screen.setup((step,))
        await screen.setup((TargetSetup(action="click", selector="Saved"),))
        assert any("--label" in argv for argv in commands)
        assert await screen.screenshot() == _PNG
        children = cast(list[object], root["children"])
        children.append(children[0])
        with pytest.raises(PreflightError, match="more than one element"):
            await screen.setup((step,))
        children.pop()
        root["frame"] = {}
        with pytest.raises(PreflightError, match="invalid bounds"):
            await screen.setup((step,))
        root["frame"] = {"x": 0, "y": 0, "width": 400, "height": 800}
        root["pid"] = 456
        with pytest.raises(PreflightError, match="foreground"):
            await screen.setup((step,))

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
    asyncio.run(screen.fill_focused_login("qa+fixture@example.test"))
    assert received.read_text() == "qa+fixture@example.test"
    other_app = IosScreen(screen.computer, 456, tmp_path)
    with pytest.raises(PreflightError, match="foreground"):
        asyncio.run(other_app.fill_focused_login("must-not-be-typed"))
    assert received.read_text() == "qa+fixture@example.test"
    with pytest.raises(PreflightError, match="US keyboard"):
        asyncio.run(screen.setup((step,), credentials={"LUMON_QA_USERNAME": "测试"}))


def _blocked_attempt(workspace_id: UUID) -> RunReceipt:
    return RunReceipt(
        run_id=uuid4(),
        workspace_id=workspace_id,
        jira_site=_JIRA,
        issue_key=_KEY,
        issue_title="Save draft",
        status="blocked",
        phase="finished",
    )


def test_dashboard_reset_archives_only_confirmed_card_and_permits_fresh_pilot(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    service = _service(registry, workspace_id, jira)
    store = service.store(workspace_id)
    original = _blocked_attempt(workspace_id)
    latest = _blocked_attempt(workspace_id).model_copy(update={"pilot": True})
    other = _blocked_attempt(workspace_id).model_copy(update={"issue_key": "QADEMO-8"})
    foreign = _blocked_attempt(workspace_id).model_copy(update={"jira_site": "other.example.test"})
    for run in (original, latest, other, foreign):
        store.save(run)
    evidence = store.directory(original.run_id) / "evidence"
    evidence.mkdir()
    (evidence / "screen.png").write_bytes(b"fixture")
    store.save_poll(PollResult(status="ran", run_id=latest.run_id))
    dashboard = DashboardService(registry=registry, state_root=registry.layout.root)
    path = f"/api/workspaces/{workspace_id}/auto-test/runs"
    reset = f"{path}/{original.run_id}/reset"
    body = {"attempt_ids": [str(original.run_id), str(latest.run_id)]}
    with TestClient(create_app(dashboard)) as client:
        denied = client.post(reset, headers={"Origin": "https://example.net"}, json=body)
        assert denied.status_code == 403
        stale = client.post(reset, json={"attempt_ids": [str(original.run_id)]})
        assert stale.status_code == 409
        with worker_lock(registry.layout.root, workspace_id) as locked:
            assert locked
            assert client.post(reset, json=body).status_code == 409
        assert len(store.list()) == 4
        assert client.post(reset, json=body).status_code == 204
        history = client.get(path, params={"group_by_issue": True}).json()
        assert {item["run_id"] for item in history["runs"]} == {
            str(other.run_id),
            str(foreign.run_id),
        }
        assert history["poll"] is None
    (archive,) = (store.root.parent / "test-archive" / _KEY).iterdir()
    assert (archive / str(original.run_id) / "evidence" / "screen.png").read_bytes() == b"fixture"
    assert (archive / str(latest.run_id) / "run.json").is_file()
    assert (archive / "poll.json").is_file()
    _fixture_builds(monkeypatch, _plan())
    outcome = asyncio.run(service.poll(workspace_id, pilot_issue=_KEY))
    assert outcome.run_id and str(outcome.run_id) not in body["attempt_ids"]
    fresh = store.load(outcome.run_id)
    assert fresh.pilot and fresh.issue_key == _KEY and fresh.clarification_run_id is None


def test_reset_rejects_active_or_out_of_scope_card_and_preserves_unrelated_poll(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    service = _service(registry, workspace_id, jira)
    store = service.store(workspace_id)
    run = _blocked_attempt(workspace_id)
    poll = store.save_poll(PollResult(status="ran", run_id=uuid4()))
    store.save(run.model_copy(update={"workspace_id": uuid4()}))
    with pytest.raises(PreflightError, match="different Jira scope"):
        service.reset_card(workspace_id, run.run_id, (run.run_id,))
    store.save(run.model_copy(update={"status": "running"}))
    with pytest.raises(PreflightError, match="running test"):
        service.reset_card(workspace_id, run.run_id, (run.run_id,))
    store.save(run)
    service.reset_card(workspace_id, run.run_id, (run.run_id,))
    assert not store.list() and store.latest_poll() == poll
    assert not jira.queries and not jira.transitions and not jira.comment_writes


def test_reset_rolls_back_all_attempts_if_archiving_poll_fails(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    service = _service(registry, workspace_id, FakeJira())
    store = service.store(workspace_id)
    first, last = _blocked_attempt(workspace_id), _blocked_attempt(workspace_id)
    store.save(first)
    store.save(last)
    poll = store.save_poll(PollResult(status="ran", run_id=last.run_id))
    rename = Path.rename

    def fail_poll_move(source: Path, destination: Path) -> Path:
        if source == store.root / "poll.json":
            raise OSError("Fixture failure")
        return rename(source, destination)

    monkeypatch.setattr(Path, "rename", fail_poll_move)
    with pytest.raises(PreflightError, match="Could not archive"):
        service.reset_card(workspace_id, last.run_id, (first.run_id, last.run_id))
    assert store.load(first.run_id) == first
    assert store.load(last.run_id) == last
    assert store.latest_poll() == poll
    assert not list((store.root.parent / "test-archive" / _KEY).iterdir())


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


def test_jira_status_settings_round_trip_and_reject_overlapping_targets(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    registry, workspace_id, _, _, _ = workspace
    service = DashboardService(registry=registry, state_root=registry.layout.root)
    client = TestClient(create_app(service))
    prefix = f"/api/workspaces/{workspace_id}/auto-test"
    path = prefix + "/settings"
    defaults = client.get(path).json()
    assert defaults["done_status"] == "Done"
    assert (defaults["qa_status"], defaults["blocked_status"]) == ("IN QA", "Block")
    fetch = AsyncMock()
    monkeypatch.setattr("lumon.auto_test.jira_columns.run_twg_jira", fetch)
    assert client.get(prefix + "/jira-columns").status_code == 409
    assert client.put(path, json={"qa_status": "Custom"}).is_error
    fetch.assert_not_awaited()
    _service(registry, workspace_id, FakeJira())

    def jira_metadata(
        binary: str, namespace: str, *args: str, site: str, environment: Mapping[str, str]
    ) -> tuple[int, bytes]:
        assert binary == "twg" and site == _JIRA and environment["TWG_AGENT_DEFAULTS"] == "1"
        if namespace == "space":
            assert args == ("status", "query", "--id-or-key", "QADEMO")
            reply = {
                "statuses": [
                    {"id": "2", "name": "Waiting on QA"},
                    {"id": "1", "name": "Verifying"},
                    {"id": "3", "name": "Block (migrated)"},
                    {"id": "4", "name": "Unmapped"},
                    {"id": "5", "name": "Done"},
                ]
            }
        elif args[0] == "query":
            assert args[1:3] == ("--project", "QADEMO")
            offset = int(args[4])
            reply = {"boards": [{"id": 11 + offset}], "startAt": offset, "isLast": offset == 1}
        else:
            assert namespace == "board" and args[:3] == ("scope", "query", "--id")
            assert args[4:] == ("--project", "QADEMO")
            board = int(args[3])
            columns = (
                [
                    {"name": "In QA", "statuses": [{"id": "1"}]},
                    {"name": "Block", "statuses": [{"id": "3"}]},
                    {"name": "Other project", "statuses": [{"id": "999"}]},
                ]
                if board == 11
                else [
                    {"name": "In QA", "statuses": [{"id": "1"}]},
                    {"name": "Waiting", "statuses": [{"id": "2"}]},
                    {"name": "Done", "statuses": [{"id": "5"}]},
                ]
            )
            reply = {"id": board, "columnConfig": {"columns": columns}}
        return 0, json.dumps({"data": reply}).encode()

    fetch.side_effect = jira_metadata
    columns = client.get(prefix + "/jira-columns")
    assert columns.headers["cache-control"] == "no-store"
    assert columns.json() == [
        {"label": "In QA", "status": "Verifying", "aliases": []},
        {"label": "Block", "status": "Block (migrated)", "aliases": ["Block"]},
        {"label": "Waiting", "status": "Waiting on QA", "aliases": []},
        {"label": "Done", "status": "Done", "aliases": []},
    ]
    assert client.put(path, json={"qa_status": "In QA"}).status_code == 422
    assert client.put(path, json={"qa_status": "Verifying"}).status_code == 200
    assert client.put(path, json={"done_status": "Block (migrated)"}).status_code == 422
    assert client.put(path, json={"done_status": "Unmapped"}).status_code == 422
    done = client.put(path, json={"done_status": "Waiting on QA"})
    assert done.status_code == 200
    assert done.json()["done_status"] == "Waiting on QA"
    assert client.put(path, json={"done_status": "Done"}).status_code == 200
    saved = client.put(path, json={"qa_status": " Verifying ", "blocked_status": "Waiting on QA"})
    assert saved.status_code == 200
    assert client.get(path).json() == saved.json()
    profile = service.settings_store.load(workspace_id)
    assert (profile.auto_test.qa_status, profile.auto_test.blocked_status) == (
        "Verifying",
        "Waiting on QA",
    )
    assert client.put(path, json={"qa_status": "Unmapped"}).status_code == 422
    assert client.put(path, json={"blocked_status": "verifying"}).is_error
    assert client.put(path, json={"qa_status": ""}).status_code == 422
    assert client.put(path, json={"blocked_status": "Needs\nInput"}).status_code == 422
    assert client.get(path).json() == saved.json()
    fetch.side_effect = TimeoutError("private details")
    failed = client.get(prefix + "/jira-columns")
    assert failed.status_code == 409 and "private details" not in failed.text
    assert client.put(path, json={"blocked_status": "Block (migrated)"}).status_code == 409
    assert client.get(path).json() == saved.json()
    fetch.reset_mock()
    assert client.put(path, json={"enabled": False}).status_code == 200
    fetch.assert_not_awaited()


def test_jira_columns_distinguish_multiple_statuses_and_reject_wrong_board(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    registry, workspace_id, _, _, _ = workspace
    _service(registry, workspace_id, FakeJira())
    board = 15

    async def read(*args: str, **kwargs: object) -> tuple[int, bytes]:
        if args[1] == "space":
            return (
                0,
                b'{"data":{"statuses":[{"id":"1","name":"Queued"},{"id":"2","name":"Testing"}]}}',
            )
        if args[2] == "query":
            return 0, b'{"data":{"boards":[{"id":15}],"startAt":0,"isLast":true}}'
        group = {"name": "QA", "statuses": [{"id": "1"}, {"id": "2"}]}
        return 0, json.dumps({"data": {"id": board, "columnConfig": {"columns": [group]}}}).encode()

    monkeypatch.setattr("lumon.auto_test.jira_columns.run_twg_jira", read)
    dashboard = DashboardService(registry=registry, state_root=registry.layout.root)
    path = f"/api/workspaces/{workspace_id}/auto-test/jira-columns"
    with TestClient(create_app(dashboard)) as client:
        assert [item["label"] for item in client.get(path).json()] == [
            "QA · Queued",
            "QA · Testing",
        ]
        board = 16
        assert client.get(path).status_code == 409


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
    assert username in planner_metadata and password not in planner_metadata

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


@pytest.mark.parametrize("legacy_setup", [True, False])
def test_web_cases_use_the_planner_account_choice_in_each_fresh_session(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    legacy_setup: bool,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    service = _service(registry, workspace_id, FakeJira())
    local = service.settings_store.load(workspace_id)
    steps = (
        TargetSetup(action="fill", selector="#user", environment_variable=QA_USERNAME_VARIABLE),
        TargetSetup(action="fill", selector="#password", environment_variable=QA_PASSWORD_VARIABLE),
    )
    target = WebTarget(
        repository="app",
        output="dist",
        environment="development",
        setup=steps if legacy_setup else (),
    )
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
    step_turn = AsyncMock(return_value=_PASS)

    @asynccontextmanager
    async def session(
        self: CodexTestRunner, *, computer_use: ChromiumHost, workspace: Path
    ) -> AsyncGenerator[CodexTestSession]:
        assert computer_use == _HOST
        scope = Mock(spec=CodexTestSession, successful_mcp_servers={COMPUTER_USE_SERVER})

        async def turn(*args: object, **kwargs: object) -> str:
            scope.recovery.needs_screen = False
            return await step_turn(*args, **kwargs)

        scope.turn = turn
        yield scope

    monkeypatch.setattr(CodexTestRunner, "session", session)

    async def build_web(
        self: Runtime, chosen: WebTarget, checkout: Path, sha: str
    ) -> tuple[WebBuild, str]:
        assert chosen == target
        browser = cast(Browser, Mock(spec=Browser))
        return WebBuild(browser, "http://127.0.0.1", chosen.setup, "development"), "fixture build"

    logins: list[tuple[str, ...]] = []

    @asynccontextmanager
    async def recording(
        build: WebBuild,
        path: Path,
        *,
        redactor: Redactor,
        log: RunLog | None,
        credentials: Mapping[str, str],
        login_username: str | None,
        login_reference: str | None,
    ) -> AsyncGenerator[Recording]:
        assert login_reference == ("QA-1-1-1", "QA-1-1-2", None)[len(logins)]
        assert login_username == (manager.username, viewer.username, None)[len(logins)]
        screen = FixtureScreen()
        fill = AsyncMock()
        monkeypatch.setattr(screen, "setup_step", fill)
        await screen.setup(build.setup, credentials=credentials)
        logins.append(tuple(call.args[1] for call in fill.await_args_list))
        yield Recording(_window(), path, time.monotonic())
        path.write_bytes(b"fixture recording" * 20)

    monkeypatch.setattr(Runtime, "_build_web", build_web)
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
    assert logins == (
        [("fixture.manager", "fixture-1"), ("fixture.viewer", "fixture-2"), ()]
        if legacy_setup
        else [(), (), ()]
    )
    assert turn.await_count == 1
    prompt = turn.await_args_list[0].args[0]
    assert "Can approve drafts" in prompt and "Read-only access" in prompt
    assert "fixture.manager" not in prompt and "fixture-1" not in prompt
    assert "fixture.viewer" not in prompt and "fixture-2" not in prompt
    approver, viewer_call, guest = step_turn.await_args_list
    for call, preferred in ((approver, "QA-1-1-1"), (viewer_call, "QA-1-1-2")):
        context = json.loads(call.args[0])
        assert context["preferred_login_profile"] == preferred
        assert call.args[1].name == "fill_web_login"
        assert [profile["id"] for profile in context["login_profiles"]] == [preferred]
        assert "fixture-1" not in call.args[0] and "fixture-2" not in call.args[0]
        assert "fixture.manager" not in call.args[0] and "fixture.viewer" not in call.args[0]
        assert all("password" not in item for item in context["login_profiles"])
    assert "login_profiles" not in guest.args[0] and guest.args[1] is None
    assert "fixture-1" not in run.model_dump_json()
    assert "fixture-2" not in service.store(workspace_id).log(run.run_id).read()


@pytest.mark.parametrize("legacy_setup", [True, False])
@pytest.mark.parametrize("host", tuple(IosHost))
def test_ios_cases_use_the_planner_account_choice_in_each_fresh_session(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    legacy_setup: bool,
    host: IosHost,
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
        update={
            "build": (("cp", "config.dev.js", "config.js"),),
            "setup": setup if legacy_setup else (),
        }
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

    ios_turn = AsyncMock(return_value='{"status":"passed","detail":"Saved fixture-1"}')

    @asynccontextmanager
    async def session(
        self: CodexTestRunner, *, computer_use: IosHost, workspace: Path
    ) -> AsyncGenerator[CodexTestSession]:
        assert computer_use is host
        yield cast(
            CodexTestSession,
            Mock(
                turn=ios_turn,
                successful_mcp_servers={COMPUTER_USE_SERVER},
            ),
        )

    monkeypatch.setattr(CodexTestRunner, "session", session)
    capture = AsyncMock(return_value=_PNG)
    monkeypatch.setattr(IosRecording, "capture_png", capture)

    async def build_ios(
        self: Runtime,
        repository: str,
        environment: PlatformEnvironment | None,
        legacy: IosTarget | None,
        discovered: IosChoice | None,
    ) -> tuple[IosBuild, str]:
        assert legacy == target
        return IosBuild(
            self.directory / target.app, target.bundle_id, "fixture-device"
        ), "fixture build"

    logins: list[tuple[str, ...]] = []

    @asynccontextmanager
    async def recording(
        build: IosBuild,
        path: Path,
        *,
        reinstall: bool,
        log: RunLog | None,
        setup: tuple[TargetSetup, ...],
        credentials: Mapping[str, str],
        record_visuals: bool,
    ) -> AsyncGenerator[IosRecording]:
        screen = FixtureScreen()
        fill = AsyncMock()
        monkeypatch.setattr(screen, "setup_step", fill)
        await screen.setup(setup, credentials=credentials)
        logins.append(tuple(call.args[1] for call in fill.await_args_list))
        yield IosRecording(build, path, time.monotonic(), visual_evidence=record_visuals, host=host)
        if record_visuals:
            path.write_bytes(b"fixture recording" * 20)

    monkeypatch.setattr(Runtime, "_build_ios", build_ios)
    monkeypatch.setattr("lumon.auto_test.runtime._ios_recording", recording)
    receipt = asyncio.run(service.poll(workspace_id))
    assert receipt.run_id is not None
    run = service.store(workspace_id).load(receipt.run_id)
    assert [result.status for result in run.results] == ["passed", "passed", "passed", "blocked"]
    assert logins == (
        [("fixture.manager", "fixture-1"), ("fixture.viewer", "fixture-2"), ()]
        if legacy_setup
        else [(), (), ()]
    )
    prompt = turn.await_args_list[0].args[0]
    assert "Can approve drafts" in prompt and "Read-only access" in prompt
    assert "fixture.manager" not in prompt and "fixture-1" not in prompt
    assert "fixture.viewer" not in prompt and "fixture-2" not in prompt

    async def send_field(tool: AutoTestTool, account_id: str, field: str) -> dict[str, str]:
        return await tool.handle({"account_id": account_id, "field": field})

    approver, viewer_call, guest = ios_turn.await_args_list
    for call, preferred in ((approver, "QA-1-1-1"), (viewer_call, "QA-1-1-2")):
        context = json.loads(call.args[0])
        assert context["preferred_login_profile"] == preferred
        assert all(
            "password" not in entry and "username" not in entry
            for entry in context["login_profiles"]
        )
        assert "fixture-1" not in call.args[0] and "fixture-2" not in call.args[0]
        tool = cast(AutoTestTool, call.args[1])
        assert tool.name == "fill_ios_login"
        fill = AsyncMock()
        monkeypatch.setattr(
            IosRecording, "scoped_screen", AsyncMock(return_value=Mock(fill_focused_login=fill))
        )
        for field in ("username", "password"):
            tool_output = asyncio.run(send_field(tool, preferred, field))
            assert "fixture-" not in tool_output["text"]
        account = manager if preferred == "QA-1-1-1" else viewer
        assert account.password is not None
        assert [entry.args[0] for entry in fill.await_args_list] == [
            account.username,
            account.password.get_secret_value(),
        ]
        with pytest.raises(PreflightError, match="unavailable"):
            asyncio.run(send_field(tool, "QA-1-2-1", "password"))
        assert fill.await_count == 2
    assert run.results[0].observations[0].actual == "Saved [REDACTED]"
    assert all(
        {artifact.kind for artifact in result.artifacts} == {"video", "screenshot"}
        for result in run.results[:3]
    )
    assert guest.args[1] is None
    assert "login_profiles" not in json.loads(guest.args[0])
    assert capture.await_count == 3
    assert "fixture-1" not in run.model_dump_json() and "fixture-2" not in run.model_dump_json()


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


def test_android_profile_roundtrip_and_account_selection(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
) -> None:
    registry, workspace_id, _, _, _ = workspace
    client = TestClient(
        create_app(DashboardService(registry=registry, state_root=registry.layout.root))
    )
    path = f"/api/workspaces/{workspace_id}/auto-test/settings"
    first = client.get(path).json()
    command_line = "node scripts/android-dev.cjs --build-only"
    dev = {
        "name": "DEV",
        "kind": "development",
        "build_command": command_line,
        "accounts": [{"note": "Editor", "username": "qa.test", "password": "fixture-password"}],
    }
    android = {
        "name": "App Android",
        "platform": "android",
        "repository": "app",
        "environments": [dev],
    }
    ios = {
        "name": "App iOS",
        "platform": "ios",
        "repository": "app",
        "environments": [{"name": "DEV", "kind": "development"}],
    }
    headers = {"If-Match": f'"{first["platforms_version"]}"'}
    invalid = {**android, "environments": [{**dev, "build_command": " "}]}
    assert client.put(path, json={"platforms": [invalid]}, headers=headers).status_code == 422
    saved = client.put(path, json={"platforms": [ios, android]}, headers=headers)
    assert saved.status_code == 200 and "fixture-password" not in saved.text
    assert client.get(path).json()["platforms"] == saved.json()["platforms"]
    settings = WorkspaceSettingsStore(registry.layout.root).load_test_platforms(workspace_id)
    assert settings.platforms is not None
    config = AutoTestSettings(platforms=settings.platforms)
    selection = select_android_environment(config, MobileEnvironmentChoice(repository="app"))
    assert selection is not None
    profile, env = selection
    assert profile.name == "App Android" and env.build_command == command_line
    context = planner_platform_context(config)
    assert command_line not in str(context) and "fixture-password" not in str(context)
    assert "has_custom_build" in str(context)
    login = platform_login(config, "android", (profile.name, env), (), "QA-2-1-1")
    assert login.has_password and login.reference == "QA-2-1-1"
    with pytest.raises(PreflightError, match="Android"):
        select_android_environment(config, None, target_name="App iOS")
    with pytest.raises(PreflightError, match="Android"):
        platform_login(config, "android", (profile.name, env), (), "QA-1-1-1")


@pytest.mark.parametrize("prebuilt", [True, False])
def test_android_build_reuses_one_pinned_apk_for_the_default_and_named_target(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    prebuilt: bool,
) -> None:
    _, _, root, _, sha = workspace
    dev = PlatformEnvironment(
        name="DEV",
        kind="development",
        build_command="make test-apk",
        fetch_url=SecretStr("https://test.example/app.apk") if prebuilt else None,
    )
    profile = PlatformProfile(
        name="Mobile", platform="android", repository="app", environments=(dev,)
    )
    settings = AutoTestSettings(platforms=(profile,))
    sdk = AndroidSdk(root, root / "tools", root / "system-images/android-35/google_apis/arm64-v8a")
    device = AndroidDevice("adb", "emulator-5554", "owned")
    installs: list[AndroidApp] = []
    stopped: list[str] = []

    async def build(args: tuple[str, ...], **options: object) -> bytes:
        assert args[-1] == dev.build_command
        checkout = cast(Path, options["cwd"])
        assert not (checkout / ".git").exists() and (checkout / "index.html").exists()
        (checkout / "test.apk").write_bytes(b"fake")
        return b""

    async def metadata(args: tuple[str, ...], **options: object) -> bytes:
        if args[1] == "verify":
            return b""
        assert args[1:3] == ("dump", "badging")
        return (
            b"package: name='test.example' versionCode='3' versionName='1.2'\n"
            b"launchable-activity: name='test.example.Main'\nnative-code: 'arm64-v8a'\n"
        )

    async def install(self: AndroidDevice, app: AndroidApp) -> None:
        installs.append(app)

    @asynccontextmanager
    async def emulator(selected: AndroidSdk, directory: Path) -> AsyncGenerator[AndroidDevice]:
        assert selected == sdk and directory.is_relative_to(root / "scratch")
        try:
            yield device
        finally:
            stopped.append(device.serial)

    async def fetch(
        secret: SecretStr, repo: object, platform: str, destination: Path, cache: Path, pinned: str
    ) -> str:
        assert prebuilt and not pinned and platform == "android" and secret == dev.fetch_url
        destination.mkdir()
        (destination / "test.apk").write_bytes(b"fake")
        return sha

    monkeypatch.setattr("lumon.auto_test.runtime.fetch_build", fetch)
    monkeypatch.setattr("lumon.auto_test.runtime.command", build)
    monkeypatch.setattr("lumon.auto_test.runtime.android_sdk", Mock(return_value=sdk))
    monkeypatch.setattr("lumon.auto_test.runtime.android_emulator", emulator)
    monkeypatch.setattr("lumon.auto_test.android.command", metadata)
    monkeypatch.setattr(AndroidDevice, "install", install)

    async def run() -> None:
        async with AsyncExitStack() as stack:
            sources = Sources(root, "android-command")
            stack.push_async_callback(sources.close)
            runtime = Runtime(settings, sources, root / "scratch", stack)
            identity = await runtime.build("android")
            assert identity == await runtime.build("android", target_name="Mobile")
            assert bool(sources.pinned) is not prebuilt
            assert sha in identity and "test.example 1.2" in identity
            assert runtime.selected_environments((("android", "Mobile"),))[0].name == "DEV"
            assert len(installs) == 1 and not stopped
        assert stopped == ["emulator-5554"]

    asyncio.run(run())


def test_android_rejects_ambiguous_products_and_external_symlinks(tmp_path: Path) -> None:
    with pytest.raises(PreflightError, match="Found 0"):
        find_apk(tmp_path)
    (tmp_path / "one.apk").touch()
    (tmp_path / "two.apk").touch()
    with pytest.raises(PreflightError, match="Found 2"):
        find_apk(tmp_path)
    (tmp_path / "two.apk").unlink()
    (tmp_path / "other.apk").symlink_to(tmp_path.parent / "outside.apk")
    with pytest.raises(PreflightError, match="regular file"):
        find_apk(tmp_path)


def test_android_rejects_incompatible_apk_or_foreign_emulator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sdk = AndroidSdk(tmp_path, tmp_path, tmp_path / "arm64-v8a")
    (tmp_path / "app.apk").touch()
    output = (
        b"package: name='test.example' versionCode='3' versionName='1.2'\n"
        b"launchable-activity: name='test.example.Main'\nnative-code: 'x86_64'\n"
    )
    execute = AsyncMock(side_effect=[b"", output, b"another-avd\nOK\n"])
    monkeypatch.setattr("lumon.auto_test.android.command", execute)
    with pytest.raises(PreflightError, match="arm64-v8a"):
        asyncio.run(verify_apk(sdk, tmp_path))
    device = AndroidDevice("adb", "emulator-5554", "owned")
    with pytest.raises(PreflightError, match="does not belong"):
        asyncio.run(device.run("shell", "input", "tap", "1", "1"))
    assert execute.await_count == 3


@pytest.mark.parametrize(
    ("observed", "password", "expected"),
    [
        (True, False, "passed"),
        (False, False, "review"),
        (True, True, "passed"),
        (True, True, "blocked"),
    ],
)
def test_android_case_requires_live_evidence_and_records_visuals(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    observed: bool,
    password: bool,
    expected: str,
) -> None:
    registry, workspace_id, root, _, _ = workspace
    service = _service(registry, workspace_id, FakeJira())
    case = _case("Android editor", "android")
    _fixture_builds(monkeypatch, _plan(case))
    account = SavedLoginProfile(
        username="fixture", password=SecretStr("fixture-secret") if password else None
    )
    dev = PlatformEnvironment(
        name="DEV", kind="development", build_command="make apk", accounts=(account,)
    )
    profile = PlatformProfile(
        name="Android", platform="android", repository="app", environments=(dev,)
    )
    login = platform_login(
        AutoTestSettings(platforms=(profile,)), "android", (profile.name, dev), (), "QA-1-1-1"
    )
    app = AndroidApp(root / "app.apk", "org.example.app", ".Main", "1")
    build = AndroidBuild(
        app, AndroidDevice("adb", "emulator-5554", "owned"), "Android", dev, "test"
    )

    @asynccontextmanager
    async def record(
        self: Runtime, platform: Platform, path: Path, **kwargs: object
    ) -> AsyncGenerator[AndroidRecording]:
        assert platform == "android"
        yield AndroidRecording(build, path, login)
        path.write_bytes(b"fixture video" * 15)

    async def turn(
        self: CodexTestRunner,
        prompt: str,
        tool: AutoTestTool,
        schema: dict[str, object],
        **kwargs: object,
    ) -> str:
        assert "android_scenario" in prompt and "ios_scenario" not in prompt
        assert "read_only" not in json.loads(prompt)
        assert "Stay in the target Android app" in str(kwargs["instructions"])
        assert kwargs["screenshot"] == _PNG and tool.name == "test_screen"
        if observed:
            image = await tool.handle({"action": {"type": "screenshot"}})
            assert image["imageUrl"].startswith("data:image/png")
        status = "startup_stalled" if expected == "blocked" else "passed"
        return json.dumps({"status": status, "detail": "Observed the screen."})

    monkeypatch.setattr(Runtime, "record", record)
    monkeypatch.setattr(AndroidRecording, "capture_png", AsyncMock(return_value=_PNG))
    monkeypatch.setattr(AndroidRecording, "require_target", AsyncMock())
    monkeypatch.setattr(CodexTestRunner, "turn", turn)
    poll = asyncio.run(service.poll(workspace_id))
    assert poll.run_id is not None
    result = service.store(workspace_id).load(poll.run_id).results[0]
    assert result.status == expected, result.detail
    assert result.observations[0].platform == "android"
    assert result.observations[0].recording is not None
    assert {file.kind for file in result.artifacts} == {"screenshot", "video"}


def test_android_preflight_checks_the_registered_repository_and_stable_sdk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = PlatformProfile(
        name="Android",
        platform="android",
        repository="app",
        environments=(
            PlatformEnvironment(name="DEV", kind="development", build_command="make apk"),
        ),
    )
    settings = AutoTestSettings(
        platforms=(profile,), jira_site="example.atlassian.net", jira_project="QA"
    )
    codex = Mock(spec=CodexTestRunner)
    codex.require_ready = AsyncMock()
    codex.available_mcp_servers = AsyncMock(return_value=())
    execute = AsyncMock(return_value=b"")
    monkeypatch.setattr(
        "lumon.auto_test.preflight.verify_jira_connection",
        AsyncMock(return_value=JiraConnectionResult(True, "Ready")),
    )
    monkeypatch.setattr("lumon.auto_test.preflight.command", execute)
    monkeypatch.setattr("lumon.auto_test.android.platform.machine", Mock(return_value="arm64"))

    def check(repo: str = "app") -> str:
        result = asyncio.run(
            inspect_preflight(
                settings,
                codex=codex,
                repositories=frozenset({repo}),
                environment={"ANDROID_HOME": str(tmp_path)},
                workspace=tmp_path,
            )
        )
        assert all(item.name != "iOS" for item in result.checks)
        assert next(item.status for item in result.checks if item.name == "Web") == "skipped"
        return next(item.status for item in result.checks if item.name == "Android")

    assert check("other") == "blocked"
    for name in (
        "platform-tools/adb",
        "emulator/emulator",
        "build-tools/35.0.0/aapt",
        "build-tools/35.0.0/apksigner",
        "system-images/android-36-beta1/google_apis/arm64-v8a/system.img",
    ):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch(mode=0o755)
    assert check() == "blocked"
    stable = tmp_path / "system-images/android-35/google_apis/arm64-v8a/system.img"
    stable.parent.mkdir(parents=True)
    stable.touch()
    assert check() == "ready" and execute.await_count == 2


def test_android_recording_scopes_actions_to_the_foreground_app_and_stops_on_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dev = PlatformEnvironment(name="DEV", kind="development", build_command="make apk")
    device = AndroidDevice("adb", "emulator-5554", "owned")
    app = AndroidApp(tmp_path / "app.apk", "org.example.app", ".Main", "1")
    build = AndroidBuild(app, device, "Android", dev, "test")
    login = platform_login(AutoTestSettings(), "android", None, (), None)
    video = tmp_path / "test.webm"
    calls: list[tuple[str, ...]] = []

    async def run(self: AndroidDevice, *args: str, **kwargs: object) -> bytes:
        calls.append(args)
        if args[:2] == ("emu", "screenrecord"):
            if args[-1] == "stop":
                video.write_bytes(b"test video" * 20)
            return b"OK\r\n"
        assert args == ("shell", "dumpsys", "window", "displays")
        if len(calls) == 1:
            return b"mCurrentFocus=Window{987 u0 org.example.app/.Main}"
        return b"mCurrentFocus=Window{123 u0 com.other.app/.Main}"

    monkeypatch.setattr(AndroidDevice, "launch", AsyncMock())
    monkeypatch.setattr(AndroidDevice, "run", run)

    async def attempt() -> None:
        async with android_recording(build, video, login) as session:
            await session.handle({"action": {"type": "click", "x": 12, "y": 12}})

    with pytest.raises(PreflightError, match="foreground"):
        asyncio.run(attempt())
    assert calls[-1] == ("emu", "screenrecord", "stop")
    assert all("input" not in args for args in calls)


def test_recording_conversion_keeps_selected_pair_and_falls_back_on_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "final.webm"
    source.write_bytes(b"synthetic" * 64)
    video = Artifact(filename=source.name, size=source.stat().st_size, kind="video")
    old = video.model_copy(update={"filename": "first.webm"})
    image = Artifact(filename="final.png", size=len(_PNG), kind="screenshot")
    observation = Observation(
        platform="web",
        expected="Updated",
        actual="Unchanged",
        matched=False,
        visible=True,
        video_seconds=4,
        attempt=2,
        recording=source.name,
    )
    case = CaseResult(
        case_id="TC-001",
        status="failed",
        detail="Did not save",
        artifacts=(old, video, image),
        observations=(observation,),
    )
    run = RunReceipt(
        run_id=uuid4(),
        workspace_id=uuid4(),
        jira_site=_JIRA,
        issue_key=_KEY,
        issue_title="Save draft",
        status="completed",
        results=(case,),
        summary=StorySummary(language="en", finding="Did not save", preview_case="TC-001"),
    )
    monkeypatch.setattr(jira_media.shutil, "which", Mock(return_value="/fixture/ffmpeg"))

    async def encode(argv: tuple[str, ...], **kwargs: object) -> None:
        assert "libx264" in argv and "+faststart" in argv
        Path(argv[-1]).write_bytes(b"mp4" * 100)

    monkeypatch.setattr(jira_media, "command", AsyncMock(side_effect=PreflightError("timeout")))
    assert asyncio.run(jira_media.prepare_recording(run, tmp_path)) == run
    assert not source.with_suffix(".mp4").exists()
    monkeypatch.setattr(jira_media, "command", encode)
    saved = asyncio.run(jira_media.prepare_recording(run, tmp_path))
    first, converted, last = saved.results[0].artifacts
    assert first == old and last == image and converted.filename == "final.mp4"
    assert converted.size == 300 and source.is_file()
    assert saved.results[0].observations[0].recording == converted.filename
    assert previews(saved) == (converted, image)
    assert asyncio.run(jira_media.prepare_recording(saved, tmp_path)) == saved


def test_jira_inline_preview_retries_on_the_same_reply(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    jira.posts["101"] = "Blocker: no data"
    service = _service(registry, workspace_id, jira)
    store = service.store(workspace_id)
    run_id = uuid4()
    folder = store.directory(run_id) / "evidence"
    folder.mkdir(parents=True)
    (folder / "preview.png").write_bytes(_PNG)
    (folder / "preview.mp4").write_bytes(b"video")
    (folder / "results.xlsx").write_bytes(b"excel")
    artifacts = (
        Artifact(filename="preview.mp4", kind="video", size=5),
        Artifact(filename="preview.png", kind="screenshot", size=len(_PNG)),
    )
    store.save(
        RunReceipt(
            run_id=run_id,
            workspace_id=workspace_id,
            jira_site=_JIRA,
            issue_key=_KEY,
            issue_title="過期問卷",
            status="completed",
            plan=_plan(_case("開啟問卷"), _case("顯示過期提示")),
            workbook=Artifact(filename="results.xlsx", kind="workbook", size=5),
            results=(
                CaseResult(case_id="TC-001", status="blocked", detail="internal log"),
                CaseResult(
                    case_id="TC-002",
                    status="review",
                    detail="debug",
                    simulated=True,
                    artifacts=artifacts,
                ),
            ),
            summary=StorySummary(
                language="zh-Hant",
                finding="缺少真實問卷。",
                mock="已顯示提示。",
                next_step="請確認測試帳號。",
                preview_case="TC-002",
            ),
        )
    )
    original = jira.comments

    async def comments(key: str) -> list[dict[str, object]]:
        rows = await original(key)
        for row in rows:
            row.update(author={"accountId": "author"}, updated=row["created"])
            if isinstance(row["body"], str):
                row["body"] = {"type": "doc", "content": [{"type": "text", "text": row["body"]}]}
        return rows

    monkeypatch.setattr(jira, "comments", comments)
    monkeypatch.setenv("JIRA_TOKEN", "test-only")
    monkeypatch.setattr(jira_media, "_identity", Mock(return_value="fixture@example.invalid"))
    client = httpx.AsyncClient
    ids = [str(uuid4()), str(uuid4())]
    writes: list[str] = []
    unavailable = True

    async def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.host == _JIRA
        path = request.url.path
        if "attachment/content/" in path:
            host = "untrusted.invalid" if unavailable else "api.media.atlassian.com"
            media = ids[int(path[-1]) - 1]
            return httpx.Response(
                303, headers={"location": f"https://{host}/file/{media}/binary?private=1"}
            )
        assert path.endswith("/issue/QADEMO-7/comment/102")
        if request.method == "PUT":
            writes.append(path)
            jira.rich_bodies["102"] = json.loads(request.content)["body"]
        return httpx.Response(200, json=(await comments(_KEY))[-1])

    def fake_client(**kwargs: object) -> httpx.AsyncClient:
        return client(base_url=str(kwargs["base_url"]), transport=httpx.MockTransport(respond))

    monkeypatch.setattr(jira_media.httpx, "AsyncClient", fake_client)
    first = asyncio.run(service.retry_publication(workspace_id, run_id))
    assert first.jira.status == "partial" and first.jira.comment_id == "102" and not writes
    assert "private" not in first.jira.detail and "internal log" not in jira.posts["102"]
    unavailable = False
    for _ in range(2):
        saved = asyncio.run(service.retry_publication(workspace_id, run_id))
        assert saved.jira.status == "published" and saved.jira.blocker_comment_id == "101"
    assert jira.comment_writes == ["reply:101"] and len(writes) == 1
    assert jira.uploads == ["preview.mp4", "preview.png"] and not jira.transitions
    body = json.dumps(jira.rich_bodies["102"], ensure_ascii=False)
    assert body.count("mediaSingle") == 2 and all(identifier in body for identifier in ids)
    assert "驗收受阻" in body and "阻塞 1 項" in body and "Mock 1 項" in body
    assert "private" not in body and "tableCell" not in body
    assert body.count("/attachment/content/") == 2
    assert "顯示過期提示" in body and "開啟問卷" in body
    assert "bulletList" in body and "Excel" not in body and "internal log" not in body
    assert all(f"https://{_JIRA}/rest/api/3/attachment/content/{i}" in body for i in (1, 2))


@pytest.mark.parametrize("legacy_file", [True, False])
def test_historical_published_result_keeps_its_reviewed_comment(
    legacy_file: bool,
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    service = _service(registry, workspace_id, jira)
    run_id = uuid4()
    jira.posts["101"] = f"Reviewed result\nLumon Auto Test run {run_id}\nAuto Test revision abc"
    service.store(workspace_id).save(
        RunReceipt(
            run_id=run_id,
            workspace_id=workspace_id,
            jira_site=_JIRA,
            issue_key=_KEY,
            issue_title="Save draft",
            status="blocked",
            workbook=Artifact(filename="old.xlsx", kind="workbook", size=10)
            if legacy_file
            else None,
            jira=JiraReceipt(
                status="published",
                comment_id="101",
                comment_revision="Auto Test revision abc" if legacy_file else None,
            ),
        )
    )
    for _ in range(2):
        result = asyncio.run(service.retry_publication(workspace_id, run_id))
        assert result.jira.status == "published" and not jira.comment_writes and not jira.uploads


def test_worker_lock_excludes_only_same_workspace(tmp_path: Path) -> None:
    first, second = uuid4(), uuid4()
    with worker_lock(tmp_path, first) as acquired:
        assert acquired
        with worker_lock(tmp_path, first) as duplicate:
            assert not duplicate
        with worker_lock(tmp_path, second) as independent:
            assert independent


@pytest.mark.parametrize("no_initial_cases", [False, True])
def test_jira_reply_resumes_only_with_verified_answers(
    no_initial_cases: bool,
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    service = _service(registry, workspace_id, jira)
    _fixture_builds(monkeypatch)
    monkeypatch.setattr(Runtime, "record", _record)
    monkeypatch.setattr(WebWindow, "explore", AsyncMock(return_value=WebReply(_PASS, True, False)))
    runner = CodexTestRunner(CodexTool(binary="fixture"))
    monkeypatch.setattr(auto_test, "agent_test_runner", Mock(return_value=runner))
    monkeypatch.setattr(runner, "available_mcp_servers", AsyncMock(return_value=()))
    prompts: list[str] = []
    first_review = json.dumps(
        {
            "gaps": ["Test record missing"],
            "questions": ["Which draft?", "Which test role?"],
        }
    )
    reviews = [first_review, '{"gaps":[]}']
    if not no_initial_cases:
        reviews[:0] = ['{"gaps":[],"follow_up":"Verify another draft"}', '{"case":null}']
    review = AsyncMock(side_effect=reviews)

    async def plan(prompt: str, *args: object, **kwargs: object) -> str:
        assert runner.story
        runner.story.thread = Mock(spec=CodexTestSession, turn=review, close=AsyncMock())
        prompts.append(prompt)
        draft = _plan(_case("Save draft"))
        if len(prompts) == 1 and no_initial_cases:
            draft = _plan()
        if len(prompts) > 1:
            criterion = AcceptanceCriterion(id="AC-2", quote="editor", gap=None)
            case = draft.cases[0].model_copy(update={"ac_refs": ("AC-1", "AC-2")})
            draft = draft.model_copy(
                update={"criteria": (*draft.criteria, criterion), "cases": (case,)}
            )
        return PlannedTest(plan=draft, web=None, ios=None).model_dump_json()

    monkeypatch.setattr(runner, "turn", plan)
    first = {"number": 1, "comment_id": "201", "quote": "draft 12"}
    second = {"number": 2, "comment_id": "202", "quote": "editor"}
    assess = AsyncMock(
        side_effect=[
            json.dumps({"decision": "partial", "answers": [first]}),
            json.dumps({"decision": "ready", "answers": [first, second]}),
        ]
    )
    monkeypatch.setattr(CodexTestSession, "turn", assess)

    async def run() -> None:
        store = service.store(workspace_id)
        outcome = await service.poll(workspace_id)
        assert outcome.run_id
        previous = store.load(outcome.run_id)
        assert previous.waiting_for_reply, previous.detail
        assert not previous.acceptance_passed
        assert jira.transitions == ["qa", "block"]
        assert "Which draft?" in jira.posts["100"]
        assert "Which test role?" in jira.posts["100"]
        reply = {
            "parentId": "100",
            "created": "2026-10-12T10:01:00Z",
            "body": "draft 12",
            "id": "201",
        }
        jira.replies.extend(
            [
                {**reply, "parentId": "99", "id": "190"},
                {**reply, "parentId": None, "id": "191"},
                {**reply, "created": "2026-10-12T09:00:00Z", "id": "192"},
                {**reply, "author": {"accountType": "app"}, "id": "193"},
                {**reply, "body": jira.posts["100"], "id": "194"},
            ]
        )
        assert (await service.poll(workspace_id)).status == "idle"
        assess.assert_not_called()
        jira.replies.append(dict(reply))
        jira.eligible.clear()
        assert (await service.poll(workspace_id)).status == "idle"
        assess.assert_not_called()
        jira.eligible.append(_KEY)
        assert (await service.poll(workspace_id)).status == "idle"
        assert jira.parents["101"] == "100" and "Q2" in jira.posts["101"]
        assert json.loads(assess.call_args.args[0])["replies_oldest_first"] == {"201": "draft 12"}
        assert (await service.poll(workspace_id)).status == "idle"
        assert assess.await_count == 1
        assert len(store.list()) == 1
        jira.replies.append({**reply, "parentId": 101, "id": "202", "body": "editor"})
        resumed = await service.poll(workspace_id)
        assert resumed.run_id and resumed.run_id != previous.run_id, resumed.detail
        latest = store.load(resumed.run_id)
        assert latest.answered_run_id == previous.run_id
        assert latest.reply_round == 1
        assert [a.quote for a in latest.answers] == ["draft 12", "editor"]
        assert json.loads(prompts[-1].split("\n", 1)[1])["verified_jira_answers"] == [
            {"question": "Which draft?", "answer": "draft 12"},
            {"question": "Which test role?", "answer": "editor"},
        ]
        assert jira.transitions == ["qa", "block", "qa", "done"], latest.detail
        assert (await service.poll(workspace_id)).status == "idle"
        assert len(store.list()) == 2 and assess.await_count == 2

    asyncio.run(run())


@pytest.mark.parametrize(
    "scenario",
    [
        "edited",
        "question_changed",
        "moved",
        "forged",
        "missing",
        "timeout",
        "limit",
        "replaced",
        "pilot",
        "disabled",
        "unrelated",
    ],
)
def test_auto_test_rejects_unsafe_or_stale_replies(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    service = _service(registry, workspace_id, jira)
    store = service.store(workspace_id)
    _fixture_builds(monkeypatch)
    run_id = uuid4()
    run = RunReceipt(
        run_id=run_id,
        workspace_id=workspace_id,
        jira_site=_JIRA,
        issue_key=_KEY,
        issue_title="Save draft",
        status="blocked",
        pilot=scenario == "pilot",
        reply_round=3 if scenario == "limit" else 0,
        inquiry=JiraInquiry(questions=("Which draft?",)),
        jira=JiraReceipt(
            status="published",
            qa_claim_status="confirmed",
            block_confirmed=True,
            comment_id="100",
            comment_revision="Auto Test revision abc",
        ),
    )
    store.save(run)
    jira.status = jira.blocked_target
    jira.posts["100"] = f"Which draft?\nLumon Auto Test run {run_id}\nAuto Test revision abc"
    jira.replies.append(
        {"id": "201", "parentId": "100", "created": "2026-10-12T10:01:00Z", "body": "draft 12"}
    )
    if scenario == "question_changed":
        jira.posts["100"] = jira.posts["100"].replace("Which draft?", "Which user?")
    if scenario == "replaced":
        store.save(
            RunReceipt(
                run_id=uuid4(),
                workspace_id=workspace_id,
                jira_site=_JIRA,
                issue_key=_KEY,
                issue_title="Save draft",
                status="stopped",
            )
        )
    if scenario == "disabled":
        settings = service.settings_store.load(workspace_id)
        service.settings_store.save(
            replace(settings, auto_test=_settings().model_copy(update={"enabled": False}))
        )
    dashboard = DashboardService(registry=registry, state_root=registry.layout.root)
    with TestClient(create_app(dashboard)) as client:
        path = f"/api/workspaces/{workspace_id}/auto-test/runs"
        detail = client.get(f"{path}/{run_id}").json()
        expected = [] if scenario in {"replaced", "limit", "pilot"} else ["Which draft?"]
        assert detail["pending_questions"] == expected
        assert client.get(path).json()["runs"][0]["pending_questions"] == expected
        assert "answers" not in detail

    async def review(*args: object, **kwargs: object) -> str:
        if scenario == "edited":
            jira.replies[0]["body"] = "Correction: draft 24"
        if scenario == "moved":
            jira.status = "Done"
        if scenario == "timeout":
            raise TimeoutError
        answer = {
            "number": 1,
            "comment_id": "201",
            "quote": "draft 13" if scenario == "forged" else "draft 12",
        }
        return json.dumps(
            {
                "decision": "ignore" if scenario == "unrelated" else "ready",
                "answers": [] if scenario in {"missing", "unrelated"} else [answer],
            }
        )

    assess = AsyncMock(side_effect=review)
    monkeypatch.setattr(CodexTestSession, "turn", assess)
    result = asyncio.run(service.poll(workspace_id))
    assert result.status == ("disabled" if scenario == "disabled" else "idle"), result.detail
    assert not jira.transitions and not jira.comment_writes
    assert assess.await_count == (
        0 if scenario in {"limit", "pilot", "disabled", "replaced", "question_changed"} else 1
    )
    if scenario in {"timeout", "forged", "missing"}:
        assert any("AND key =" not in query for query in jira.queries)
    if scenario == "unrelated":
        assert asyncio.run(service.poll(workspace_id)).status == "idle"
        assert assess.await_count == 1


def test_fetch_url_dashboard_roundtrip(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
) -> None:
    registry, uid, _, _, _ = workspace
    client = TestClient(
        create_app(DashboardService(registry=registry, state_root=registry.layout.root))
    )
    path = f"/api/workspaces/{uid}/auto-test/settings"
    url = "https://bot:fixture-token@files.example.test/app.apk"
    profile = {
        "name": "Mobile",
        "platform": "android",
        "repository": "app",
        "environments": [{"kind": "test", "name": "QA", "fetch_url": url}],
    }
    saved = client.put(path, json={"platforms": [profile]})
    assert saved.status_code == 200 and "fixture-token" not in saved.text
    response = client.get(path)
    assert "fixture-token" not in response.text
    masked = response.json()["platforms"]
    assert masked[0]["environments"][0]["fetch_url"] == "**********"
    assert client.put(path, json={"platforms": masked}).status_code == 200
    store = WorkspaceSettingsStore(registry.layout.root)
    platforms = store.load_test_platforms(uid).platforms
    assert platforms
    fetch = platforms[0].environments[0].fetch_url
    assert fetch and fetch.get_secret_value() == url
    context = planner_platform_context(AutoTestSettings(platforms=platforms))
    assert "prebuilt" in str(context) and "fixture-token" not in str(context)
    assert (
        b"fixture-token"
        not in store.path_for(uid).with_name("auto-test-platforms.json").read_bytes()
    )
    masked[0]["environments"][0]["kind"] = "uat"
    assert client.put(path, json={"platforms": masked}).is_error
    key = store.path_for(uid).with_name("auto-test-platforms.key")
    assert key.stat().st_mode & 0o777 == 0o600
    assert client.put(path, json={"platforms": []}).status_code == 200
    assert not key.exists()
