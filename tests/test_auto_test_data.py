"""QA prerequisites, safe fallbacks, data binding and cleanup across attempts."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4
from zipfile import ZipFile

import pytest
from playwright.async_api import Browser, Page
from pydantic import SecretStr, ValidationError

from lumon.auto_test import preparation, service
from lumon.auto_test.capability_checks import compare_capabilities, lookup_reference
from lumon.auto_test.codex_runner import (
    AutoTestTool,
    CodexTestRunner,
    CodexTestSession,
    CommandEvidence,
)
from lumon.auto_test.config import (
    AutoTestSettings,
    LoginProfile,
    Platform,
    PlatformEnvironment,
    PlatformProfile,
    QABackend,
    SavedLoginProfile,
    WebTarget,
)
from lumon.auto_test.deployment import require_deployments
from lumon.auto_test.diagnostics import TestRedactor as Redactor
from lumon.auto_test.fixtures import CleanupError, available_fixtures, run_fixture
from lumon.auto_test.ios_preview import IosPreview
from lumon.auto_test.isolation import ChromiumHost
from lumon.auto_test.jira import JiraIssue, comment_body
from lumon.auto_test.model import (
    AcceptanceCriterion,
    Case,
    CasePlan,
    DataOption,
    DataPreparation,
    FixtureData,
    LookupData,
    MockData,
    Observation,
    ScreenData,
    Step,
)
from lumon.auto_test.model import TestRun as Receipt
from lumon.auto_test.planning import CasePlanner, PlannedTest, validate_follow_up, validate_plan
from lumon.auto_test.preparation import DataSession
from lumon.auto_test.runtime import SelectedEnvironment
from lumon.auto_test.runtime import TestRuntime as Runtime
from lumon.auto_test.sources import Sources
from lumon.auto_test.store import RunStore
from lumon.auto_test.story import story_session
from lumon.auto_test.web_computer import WebReply, WebWindow
from lumon.auto_test.workbook import export_workbook, read_workbook_preview
from lumon.capabilities.catalog import CapabilityCatalog
from lumon.errors import PreflightError
from lumon.tools.codex import CodexTool
from lumon.workspace.model import RepositoryRecord

_LOOKUP = LookupData(kind="lookup", server="qa-db")
_FIXTURE = FixtureData(kind="fixture", name="expired-survey")
_MOCK = MockData(
    kind="mock_api",
    target=None,
    path="/api/survey/{{fixture}}",
    status=200,
    reference="123",
    body='{"status":"Expired","marker":"mock-body-only"}',
)
_GOAL = "An expired QA survey for this role"


def _case(*options: DataOption) -> Case:
    return Case(
        title="Expired survey",
        ac_refs=("AC-1",),
        primary_platform="web",
        path="Sad",
        preconditions="Survey {{fixture}} exists",
        test_data="survey={{fixture}}",
        preparation=DataPreparation(requirement=_GOAL, options=options),
        steps=(Step(platform="web", action="Open survey/{{fixture}}"),),
        expected="Expired",
        backend_repositories=(),
    )


def _plan(*cases: Case) -> CasePlan:
    return CasePlan(
        criteria=(AcceptanceCriterion(id="AC-1", quote="Expired", gap=None),), gaps=(), cases=cases
    )


def _settings(url: str = "https://qa.example.test") -> AutoTestSettings:
    account = SavedLoginProfile(username="local.user", note="QA")
    return AutoTestSettings(
        platforms=(
            PlatformProfile(
                name="Portal",
                platform="web",
                repository="app",
                environments=(
                    PlatformEnvironment(
                        name="DEV", kind="development", app_url=url, accounts=(account,)
                    ),
                ),
            ),
        )
    )


def _install(tmp_path: Path, *, reply: str = "created", cleanup: str = "clean") -> Path:
    root = tmp_path / "test-data"
    folder = root / "development"
    folder.mkdir(parents=True, exist_ok=True)
    script = folder / "expired-survey"
    script.write_text(
        '#!/bin/sh\necho "$1 $2" >> events\n'
        f"""if [ "$1" = prepare ]; then
  echo '{{"kind":"{reply}","reference":"731"}}'
else
  echo '{{"kind":"{cleanup}"}}'
fi
"""
    )
    script.chmod(0o700)
    return root


def _events(root: Path) -> list[str]:
    return (root / "development/events").read_text().splitlines()


async def _execute(
    root: Path,
    settings: AutoTestSettings,
    runner: CodexTestRunner,
    *cases: Case,
    plan: CasePlan | None = None,
) -> Receipt:
    receipt = Receipt(
        run_id=uuid4(),
        workspace_id=uuid4(),
        jira_site="",
        issue_key="QA-1",
        issue_title="Local acceptance cases",
    )
    store = RunStore(root)
    progress = service.RunProgress(receipt, store, Redactor.from_settings(settings, {}))
    evidence = root / "evidence"
    evidence.mkdir(exist_ok=True)
    await service.execute_plan(
        progress,
        settings,
        runner,
        Sources(root, "local"),
        root / "scratch",
        evidence,
        PlannedTest(plan=plan or _plan(*cases), web=None, ios=None),
        fixture_root=root / "test-data",
    )
    return store.load(receipt.run_id)


def test_old_receipts_drop_only_retired_case_fields(tmp_path: Path) -> None:
    run = Receipt(
        run_id=uuid4(),
        workspace_id=uuid4(),
        jira_site="",
        issue_key="QA-1",
        issue_title="History",
        plan=_plan(_case(_LOOKUP), _case(_FIXTURE)),
    )
    assert "read_only" not in json.dumps(PlannedTest.model_json_schema())
    store = RunStore(tmp_path)
    store.save(run)
    path = store.directory(run.run_id) / "run.json"
    legacy = json.loads(path.read_text())
    cases = legacy["plan"]["cases"]
    cases[0]["checks"] = [
        {
            "platform": "web",
            "operator": "visible",
            "selector": "#old",
            "expected": "",
            "target": "Obsolete",
        }
    ]
    cases[0]["preparation"]["options"].append({"kind": "portal", "mode": "find"})
    assert "portal" not in json.dumps(PlannedTest.model_json_schema()).lower()
    with pytest.raises(ValidationError):
        DataPreparation.model_validate(cases[0]["preparation"])
    cases[1]["checks"] = []
    cases[0]["read_only"] = True
    cases[1]["read_only"] = False
    path.write_text(json.dumps(legacy))
    loaded = store.load(run.run_id)
    assert loaded == run
    assert loaded.plan and loaded.plan.cases[0].targets() == (("web", None),)
    assert "#old" not in loaded.model_dump_json() and "#old" in path.read_text()
    assert "read_only" not in loaded.model_dump_json()
    cases[0]["unexpected"] = True
    path.write_text(json.dumps(legacy))
    with pytest.raises(PreflightError, match="receipt"):
        store.load(run.run_id)


def test_unresolved_data_blocks_before_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    build = AsyncMock()
    monkeypatch.setattr(Runtime, "build", build)
    runner = Mock(spec=CodexTestRunner, available_mcp_servers=AsyncMock(return_value=()))
    run = asyncio.run(_execute(tmp_path, _settings(), runner, _case(_LOOKUP, _FIXTURE), _case()))
    build.assert_not_awaited()
    assert [r.status for r in run.results] == ["blocked", "blocked"]
    assert _GOAL in run.results[0].detail
    assert "lookup:" in run.results[0].detail and "fixture:" in run.results[0].detail
    assert "No approved preparation" in run.results[1].detail


def test_unbound_record_stays_out_of_receipts_and_publication(tmp_path: Path) -> None:
    runner = Mock(spec=CodexTestRunner, available_mcp_servers=AsyncMock(return_value=()))
    prep = DataPreparation(requirement="Find {{fixture}} for this survey", options=(_LOOKUP,))
    case = _case().model_copy(update={"preparation": prep, "expected": "Show {{fixture} expired"})
    plan = _plan(case).model_copy(update={"gaps": ("缺少 {{fixture}} 的狀態證據",)})
    run = asyncio.run(_execute(tmp_path, _settings(), runner, plan=plan))
    assert run.results[0].status == "blocked"
    assert run.plan and run.plan.cases[0].steps[0].action == "Open survey/…"
    assert run.plan.cases[0].test_data == "survey=…"
    assert run.plan.cases[0].expected == "Show the test record expired"
    assert "{{fixture" not in run.model_dump_json()
    assert "Test data unavailable." in run.detail and "lookup:" in run.detail
    assert "{{fixture" not in RunStore(tmp_path).log(run.run_id).path.read_text()
    assert case.steps[0].action == "Open survey/{{fixture}}"

    # Direct exports of a historic receipt must be clean even when its stored text is not.
    legacy = run.model_copy(update={"plan": plan, "detail": "No record for {{fixture}}"})
    assert "{{fixture" not in comment_body(legacy, "Acceptance")
    workbook = export_workbook(legacy, tmp_path)
    with ZipFile(tmp_path / workbook.filename) as book:
        cells = book.read("xl/sharedStrings.xml").decode()
    assert "{{fixture" not in cells
    assert "expired" in cells and "狀態證據" in cells


@pytest.mark.parametrize("confirmed", [True, False])
def test_lookup_requires_tool_reference_and_reuses_receipt(tmp_path: Path, confirmed: bool) -> None:
    runner = Mock(spec=CodexTestRunner, available_mcp_servers=AsyncMock(return_value=("qa-db",)))
    session = Mock(spec=CodexTestSession)
    session.turn = AsyncMock(return_value='{"reference":"731"}')
    session.successful_mcp_servers = {"qa-db"}
    session.observed_reference = Mock(return_value=confirmed)

    @asynccontextmanager
    async def open_session(**kwargs: object) -> AsyncGenerator[CodexTestSession]:
        assert kwargs["allowed_mcp_servers"] == ("qa-db",)
        yield session

    runner.session = open_session

    async def exercise() -> None:
        async with AsyncExitStack() as stack:
            runtime = Runtime(_settings(), Sources(tmp_path, "run"), tmp_path, stack)
            data = DataSession(runtime, runner, None, "development", "qa-run")
            case = _case(_LOOKUP, _MOCK).model_copy(update={"web_login_account": "QA-1-1-1"})
            async with data.prepare(case) as prepared:
                assert prepared.simulated != confirmed
                if confirmed:
                    assert not prepared.fallback_reason
                else:
                    assert "No matching reference confirmed" in prepared.fallback_reason
                expected = "731" if confirmed else "123"
                assert prepared.case.test_data == f"survey={expected}"
                assert prepared.case.steps[0].action == f"Open survey/{expected}"
                assert "{{fixture}}" in case.preconditions
                assert prepared.case.preparation is None

    asyncio.run(exercise())
    session.observed_reference.assert_called_once_with("731")
    call = session.turn.await_args
    assert call and "read_only_ui" not in json.loads(call.args[0])
    account = json.loads(call.args[0])["accounts"]["web"]
    assert account == {
        "id": "QA-1-1-1",
        "target": "Portal",
        "username": "local.user",
        "note": "QA",
        "environment": "DEV",
    }
    assert "password" not in call.args[0]
    assert "business relationships" in call.kwargs["instructions"]
    assert "Check scoped records when authorized" in call.kwargs["instructions"]
    assert "Query read-only" in call.kwargs["instructions"]
    assert "For writes" not in call.kwargs["instructions"]


@pytest.mark.parametrize("outcome", ["mismatch", "cancel", "build"])
def test_fixture_ownership_and_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    root = _install(tmp_path)
    runner = Mock(spec=CodexTestRunner, available_mcp_servers=AsyncMock(return_value=()))

    async def build(*args: object, **kwargs: object) -> str:
        assert _events(root)[0].startswith("prepare ")
        if outcome == "build":
            raise PreflightError("Build failed")
        return "QA build"

    async def attempt(
        runtime: Runtime,
        codex: CodexTestRunner,
        run: Receipt,
        case: Case,
        case_id: str,
        evidence: Path,
        number: int,
        *args: object,
    ) -> tuple[Observation, ...]:
        assert case.test_data == "survey=731"
        if outcome == "cancel":
            raise asyncio.CancelledError
        return (
            Observation(
                platform="web",
                expected="Expired",
                actual="Active",
                matched=False,
                visible=True,
                recording=None,
                video_seconds=None,
                attempt=number,
            ),
        )

    monkeypatch.setattr(Runtime, "build", build)
    monkeypatch.setattr(service, "_attempt", attempt)
    operation = _execute(tmp_path, _settings(), runner, _case(_LOOKUP, _FIXTURE, _MOCK))
    if outcome == "cancel":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(operation)
    else:
        run = asyncio.run(operation)
        assert run.results[0].status == ("failed" if outcome == "mismatch" else "blocked")
        assert run.plan and run.plan.cases[0].test_data == "survey=731"
        assert "mock-body-only" not in run.model_dump_json()
    runner.available_mcp_servers.assert_awaited_once()
    events = _events(root)
    assert len(events) == 2
    assert len(set(events)) == len(events)
    for prepare, cleanup in zip(events[::2], events[1::2], strict=True):
        assert prepare.replace("prepare ", "cleanup ") == cleanup


@pytest.mark.parametrize(
    ("source", "expected"),
    [("created", "passed"), ("mock", "review")],
)
def test_android_startup_recovery_keeps_the_same_prepared_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, expected: str
) -> None:
    root = _install(tmp_path, reply=source)
    settings = AutoTestSettings(
        platforms=(
            PlatformProfile(
                platform="android",
                name="App",
                repository="app",
                environments=(
                    PlatformEnvironment(name="DEV", kind="development", build_command="build"),
                ),
            ),
        )
    )
    case = _case(_FIXTURE).model_copy(
        update={
            "primary_platform": "android",
            "steps": (Step(platform="android", target="App", action="Open {{fixture}}"),),
        }
    )
    stalled = Observation(
        platform="android",
        expected="Expired",
        actual="Splash screen persisted before interaction",
        status="review",
        startup_stalled=True,
        matched=False,
        visible=False,
        recording=None,
        video_seconds=None,
        attempt=1,
    )
    recovered = stalled.model_copy(
        update={
            "status": "passed",
            "actual": "Expired",
            "matched": True,
            "visible": True,
            "attempt": 2,
            "startup_stalled": False,
        }
    )
    monkeypatch.setattr(Runtime, "build", AsyncMock(return_value="test build"))
    attempt = AsyncMock(side_effect=[(stalled,), (recovered,)])
    monkeypatch.setattr(service, "_attempt", attempt)
    run = asyncio.run(_execute(tmp_path, settings, Mock(spec=CodexTestRunner), case))
    assert run.results[0].status == expected, run.results[0].detail
    assert attempt.await_count == (2 if expected == "passed" else 1)
    assert all(call.args[3].test_data == "survey=731" for call in attempt.await_args_list)
    prepare, cleanup = _events(root)
    assert prepare.replace("prepare ", "cleanup ") == cleanup


def test_only_approved_fixture_and_no_cleanup_of_existing_records(tmp_path: Path) -> None:
    root = _install(tmp_path, reply="existing")
    script = root / "development/expired-survey"
    script.with_name("linked").symlink_to(script)
    assert available_fixtures(root) == {"development": ["expired-survey"]}

    async def exercise() -> None:
        async with run_fixture(root, "development", "expired-survey", "test") as item:
            assert item == ("731", False)
        with pytest.raises(PreflightError, match="approved fixture"):
            async with run_fixture(root, "uat", "expired-survey", "uat"):
                pytest.fail("Wrong environment")

    asyncio.run(exercise())
    assert _events(root) == ["prepare test"]


def test_uncertain_cleanup_stops_fallback(tmp_path: Path) -> None:
    root = _install(tmp_path, reply="invalid", cleanup="unknown")

    async def exercise() -> None:
        async with AsyncExitStack() as stack:
            runtime = Runtime(_settings(), Sources(tmp_path, "run"), tmp_path, stack)
            data = DataSession(runtime, Mock(spec=CodexTestRunner), root, "development", "test")
            with pytest.raises(CleanupError, match="test-1"):
                async with data.prepare(_case(_FIXTURE, _MOCK)):
                    pytest.fail("Cleanup was not confirmed")

    asyncio.run(exercise())
    assert _events(root) == ["prepare test-1", "cleanup test-1"]


@pytest.fixture
def portal(monkeypatch: pytest.MonkeyPatch) -> tuple[str, list[str]]:
    """Exercise the real per-context route callbacks without a browser or a server."""
    url = "https://qa.example.test/"
    events: list[str] = []
    host = ChromiumHost("org.chromium.Test")
    monkeypatch.setattr("lumon.auto_test.runtime.chromium_host", Mock(return_value=host))

    async def new_context(**options: object) -> Mock:
        context = Mock(route=AsyncMock(), close=AsyncMock())
        page = Mock(spec=Page, url=url, frames=[], is_closed=Mock(return_value=False))
        page.screenshot = AsyncMock(return_value=b"\x89PNG\r\n\x1a\n" + bytes(24))
        page.context = context
        context.browser = None
        context.pages = [page]
        context.new_page = AsyncMock(return_value=page)

        async def send(method: str, path: str, body: str = "") -> Mock:
            request = Mock(
                method=method,
                url=url + path,
                resource_type="fetch",
                post_data_buffer=body.encode(),
                response=AsyncMock(return_value=Mock(ok=True)),
            )
            route = Mock(
                request=request, continue_=AsyncMock(), abort=AsyncMock(), fulfill=AsyncMock()
            )
            if context.route.await_args:
                assert options["service_workers"] == "block"
                await context.route.await_args.args[1](route)
            else:
                await route.continue_()
            return route

        async def goto(address: str, **kwargs: object) -> None:
            assert address == url
            route = await send("GET", "api/survey/123")
            if route.fulfill.await_args:
                page.status = json.loads(route.fulfill.await_args.kwargs["body"])["status"]
                assert (await send("POST", "records")).abort.await_count == 1
            else:
                route.continue_.assert_awaited_once()
                page.status = "Active"
                events.append("live API")

        async def record(path: Path, **kwargs: object) -> None:
            path.write_bytes(b"fixture video" * 10)

        page.goto = goto
        page.screencast = Mock(start=record, stop=AsyncMock())
        return context

    browser = Mock(spec=Browser, version="fixture", new_context=new_context)
    monkeypatch.setattr(Runtime, "_chromium", AsyncMock(return_value=browser))

    async def tools(scope: CodexTestSession) -> tuple[AutoTestTool, ...]:
        if scope.computer_use:
            assert scope.computer_use == host and scope.recovery
            scope.recovery.needs_screen = False
            scope.successful_mcp_servers.add("computer-use")
        return ()

    monkeypatch.setattr(CodexTestSession, "scoped_tools", tools)
    monkeypatch.setattr(CodexTestRunner, "_workspace_mcp_configs", AsyncMock(return_value={}))
    return url, events


def test_browser_mock_is_per_case_and_cannot_pass_as_integration(
    monkeypatch: pytest.MonkeyPatch, portal: tuple[str, list[str]], tmp_path: Path
) -> None:
    url, events = portal
    runner = Mock(spec=CodexTestRunner, available_mcp_servers=AsyncMock(return_value=()))

    async def explore(window: WebWindow, *args: object, **kwargs: object) -> WebReply:
        assert isinstance(window.page, Mock)
        return WebReply(json.dumps({"status": "passed", "detail": window.page.status}), True, False)

    monkeypatch.setattr(WebWindow, "explore", explore)
    ordinary = _case().model_copy(
        update={
            "preparation": None,
            "test_data": "Control",
            "preconditions": "None",
            "steps": (Step(platform="web", action="Read"),),
        }
    )
    run = asyncio.run(_execute(tmp_path, _settings(url), runner, _case(_LOOKUP, _MOCK), ordinary))
    assert [r.status for r in run.results] == ["review", "passed"], run.results
    assert [r.observations[0].actual for r in run.results] == ["Expired", "Active"]
    assert events == ["live API"]
    assert "mock-body-only" not in run.model_dump_json()
    book = export_workbook(run, tmp_path)
    evidence = read_workbook_preview(tmp_path / book.filename)[1]
    assert any("UI only" in row[3] for row in evidence.rows)
    assert any("requested read-only QA tool is unavailable" in row[3] for row in evidence.rows)


def test_planner_requires_a_binding_for_external_state() -> None:
    issue = JiraIssue("QA-1", "QA", "Expired")
    validate_plan(_plan(_case(_LOOKUP)), issue)
    missing_setup = _case().model_copy(update={"preparation": None})
    with pytest.raises(PreflightError, match="preparation"):
        validate_plan(_plan(missing_setup), issue)
    example = _case(_LOOKUP).model_copy(
        update={"test_data": "101", "steps": (Step(platform="web", action="Open 101"),)}
    )
    with pytest.raises(PreflightError, match="fixture"):
        validate_plan(_plan(example), issue)


@pytest.mark.parametrize("conflict", ["lookup-id", "capability", "deployment"])
def test_planner_corrects_conflicting_routes_before_execution(
    tmp_path: Path, conflict: str
) -> None:
    lookup = LookupData(kind="lookup", server=None, capability_id="survey-db")
    real = _case(lookup).model_copy(update={"capability_checks": ("No submitted answers",)})
    ui = _case(_MOCK).model_copy(
        update={
            "title": "Expiry message only",
            "preparation": DataPreparation(
                requirement="Expired", options=(_MOCK,), fallback_reason="No eligible record"
            ),
        }
    )
    if conflict == "lookup-id":
        mixed = real.model_copy(update={"capability_checks": ("survey-db",)})
    elif conflict == "capability":
        mixed = _case(lookup, _MOCK).model_copy(
            update={"capability_checks": real.capability_checks}
        )
    else:
        mixed = _case(lookup, _MOCK).model_copy(update={"backend_repositories": ("service",)})

    def draft(*cases: Case) -> str:
        return PlannedTest(plan=_plan(*cases)).model_dump_json()

    turn = AsyncMock(side_effect=[draft(mixed), draft(real, ui)])
    runner = Mock(spec=CodexTestRunner, turn=turn, available_mcp_servers=AsyncMock(return_value=()))
    planned = asyncio.run(
        CasePlanner(runner).generate(
            tmp_path,
            _settings(),
            JiraIssue("QA-1", "QA", "Expired"),
            Mock(spec=Sources, registered=Mock(return_value=())),
        )
    )
    assert planned.plan.cases == (real, ui)
    assert "One case binds one record" in turn.await_args_list[0].kwargs["instructions"]
    assert "Validation error" in turn.await_args_list[1].args[0]
    assert "separate cases" in turn.await_args_list[1].args[0]
    validate_plan(_plan(_case(lookup, _MOCK)), JiraIssue("QA-1", "QA", "Expired"))


@pytest.mark.parametrize(
    "path", ["/auth/login", "/signin", "/sign-in", "/api/../profile", "//outside.example", "/api/*"]
)
def test_mock_rejects_unsafe_paths(tmp_path: Path, path: str) -> None:
    runner = Mock(spec=CodexTestRunner)
    run = asyncio.run(
        _execute(tmp_path, _settings(), runner, _case(_MOCK.model_copy(update={"path": path})))
    )
    assert not run.builds and run.results[0].status == "blocked"
    assert "exact" in run.results[0].detail


def test_required_backend_check_cannot_be_replaced_with_a_mock(tmp_path: Path) -> None:
    case = _case(_MOCK).model_copy(update={"capability_checks": ("Verify {{fixture}} in QA.",)})
    run = asyncio.run(_execute(tmp_path, _settings(), Mock(spec=CodexTestRunner), case))
    assert not run.builds and "cannot satisfy" in run.results[0].detail


def test_unused_mock_is_not_evidence(
    portal: tuple[str, list[str]], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = Mock(spec=CodexTestRunner)
    monkeypatch.setattr(
        WebWindow,
        "explore",
        AsyncMock(return_value=WebReply('{"status":"passed","detail":"Active"}', True, False)),
    )
    wrong = _MOCK.model_copy(update={"path": "/api/survey/456"})
    run = asyncio.run(_execute(tmp_path, _settings(portal[0]), runner, _case(wrong)))
    assert run.results[0].status == "blocked"
    assert "did not request" in run.results[0].detail


def test_story_rechecks_wrong_prerequisite_after_cleanup(
    tmp_path: Path, portal: tuple[str, list[str]]
) -> None:
    root = _install(tmp_path)
    settings = _settings(portal[0])
    runner = CodexTestRunner(CodexTool(binary="fixture"))
    case = _case(_FIXTURE)
    prompts: list[str] = []

    async def turn(prompt: str, tool: AutoTestTool, *args: object, **kwargs: object) -> str:
        assert tool.name == "qa_action"
        prompts.append(prompt)
        if "Review the whole Story" in prompt:
            return '{"gaps":["AC-1 still needs a real record."]}'
        if len(prompts) == 1:
            assert "survey/731" in prompt
            return '{"status":"wrong_data","detail":"Record already completed for this role."}'
        if len(prompts) == 2:
            assert "already completed" in prompt and "Exclude record 731" in prompt
            assert _events(root)[-1].startswith("cleanup ")
            return json.dumps({"options": [_FIXTURE.model_dump(), _MOCK.model_dump()]})
        assert "survey/123" in prompt
        return '{"status":"passed","detail":"Expired"}'

    async def exercise() -> Receipt:
        async with story_session(runner, tmp_path, Redactor.from_settings(settings, {})) as agent:
            agent.thread = Mock(
                spec=CodexTestSession, commands=CommandEvidence(), turn=turn, close=AsyncMock()
            )
            return await _execute(tmp_path, settings, runner, case)

    run = asyncio.run(exercise())
    assert runner.story is None
    assert len(_events(root)) == 2
    assert len(prompts) == 4
    assert run.plan and run.plan.gaps == ("AC-1 still needs a real record.",)
    result = run.results[0]
    assert "already completed" in result.detail
    assert "mock-body-only" not in run.model_dump_json()
    assert result.status == "review" and "UI only" in result.detail
    assert result.observations[0].attempt == 2


def test_story_reconsiders_unavailable_data_without_changing_verdict(
    tmp_path: Path, portal: tuple[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(portal[0])
    runner = CodexTestRunner(CodexTool(binary="fixture"))
    monkeypatch.setattr(runner, "available_mcp_servers", AsyncMock(return_value=()))
    replies = AsyncMock(
        side_effect=[
            json.dumps({"options": [_LOOKUP.model_dump(), _MOCK.model_dump()]}),
            '{"status":"passed","detail":"Expired"}',
            '{"status":"passed","gaps":[]}',
        ]
    )

    async def exercise() -> Receipt:
        async with story_session(runner, tmp_path, Redactor.from_settings(settings, {})) as agent:
            agent.thread = Mock(
                spec=CodexTestSession, commands=CommandEvidence(), turn=replies, close=AsyncMock()
            )
            return await _execute(tmp_path, settings, runner, _case(_LOOKUP))

    run = asyncio.run(exercise())
    assert "unavailable" in replies.await_args_list[0].args[0]
    assert replies.await_count == 3
    assert run.results[0].status == "review"
    assert run.plan and "coverage review unavailable" in run.plan.gaps[-1]


@pytest.mark.parametrize("failure", ["timeout", "inapplicable"])
def test_lookup_falls_through_to_verified_fixture(tmp_path: Path, failure: str) -> None:
    root = _install(tmp_path)
    runner = Mock(spec=CodexTestRunner, available_mcp_servers=AsyncMock(return_value=("qa-db",)))
    turn = AsyncMock(return_value='{"reference":null,"reason":"Not applicable to local.user"}')
    if failure == "timeout":
        turn.side_effect = TimeoutError

    @asynccontextmanager
    async def session(**kwargs: object) -> AsyncGenerator[CodexTestSession]:
        yield Mock(spec=CodexTestSession, turn=turn)

    runner.session = session

    async def exercise() -> None:
        async with AsyncExitStack() as stack:
            runtime = Runtime(_settings(), Sources(tmp_path, "run"), tmp_path, stack)
            data = DataSession(runtime, runner, root, "development", "test")
            async with data.prepare(_case(_LOOKUP, _LOOKUP, _FIXTURE)) as prepared:
                assert prepared.reference == "731" and not prepared.simulated

    asyncio.run(exercise())
    turn.assert_awaited_once()
    assert _events(root) == ["prepare test-2", "cleanup test-2"]


def test_lookup_scopes_identity_and_redacts_rejected_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LUMON_QA_OLD_USER", "legacy.user")
    saved = SavedLoginProfile(username="saved.user", password=SecretStr("fixture-secret"))
    legacy = LoginProfile(
        username_variable="LUMON_QA_OLD_USER", password_variable="LUMON_QA_OLD_PASS"
    )
    qa = PlatformEnvironment(name="QA", kind="test", accounts=(saved, legacy))
    other = PlatformEnvironment(name="Other", kind="test", accounts=(saved,))
    settings = AutoTestSettings(
        platforms=(
            PlatformProfile(name="App", platform="ios", repository="app", environments=(qa, other)),
        )
    )
    runner = Mock(spec=CodexTestRunner, available_mcp_servers=AsyncMock(return_value=("qa-db",)))
    turn = AsyncMock(return_value='{"reference":null,"reason":"No data for legacy.user"}')

    @asynccontextmanager
    async def session(**kwargs: object) -> AsyncGenerator[CodexTestSession]:
        yield Mock(spec=CodexTestSession, turn=turn)

    runner.session = session
    case = _case(_LOOKUP).model_copy(
        update={
            "primary_platform": "ios",
            "ios_login_account": "QA-1-1-2",
            "steps": (Step(platform="ios", target="App", action="Open {{fixture}}"),),
        }
    )

    async def exercise() -> None:
        async with AsyncExitStack() as stack:
            runtime = Runtime(settings, Sources(tmp_path, "run"), tmp_path, stack)
            data = DataSession(runtime, runner, None, "test", "test", selections=(("App", "QA"),))
            with pytest.raises(PreflightError, match="No data for") as error:
                async with data.prepare(case):
                    pytest.fail("Unverified lookup")
            assert "legacy.user" not in str(error.value)
            other_case = case.model_copy(update={"ios_login_account": "QA-1-2-1"})
            with pytest.raises(PreflightError, match="No matching QA account"):
                async with data.prepare(other_case):
                    pytest.fail("Unexpected cross-environment lookup")

    asyncio.run(exercise())
    turn.assert_awaited_once()
    prompt = turn.await_args_list[0].args[0]
    assert "legacy.user" in prompt
    assert "fixture-secret" not in prompt and "saved.user" not in prompt


@pytest.mark.parametrize("scenario", ["same", "other-path", "failed", "review", "partial"])
def test_real_follow_up_resolves_only_the_matching_blocker(
    tmp_path: Path, portal: tuple[str, list[str]], scenario: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = _settings(portal[0])
    runner = CodexTestRunner(CodexTool(binary="fixture"))
    monkeypatch.setattr(runner, "available_mcp_servers", AsyncMock(return_value=()))
    extra = _case().model_copy(
        update={
            "title": "Open the saved survey",
            "path": "Happy" if scenario == "other-path" else "Sad",
            "preconditions": "Signed in",
            "steps": (Step(platform="web", action="Locate and open the survey"),),
            "test_data": "",
            "preparation": None,
        }
    )
    verdict = scenario if scenario in {"failed", "review"} else "passed"
    initial = _case(_LOOKUP)
    plan = _plan(initial)
    if scenario == "partial":
        initial = initial.model_copy(update={"ac_refs": ("AC-1", "AC-2")})
        plan = plan.model_copy(
            update={
                "cases": (initial,),
                "criteria": (
                    *plan.criteria,
                    AcceptanceCriterion(id="AC-2", quote="Other", gap=None),
                ),
            }
        )
    replies = AsyncMock(
        side_effect=[
            '{"options":[]}',
            '{"gaps":[],"follow_up":"AC-1 via UI"}',
            json.dumps({"case": extra.model_dump()}),
            json.dumps({"status": verdict, "detail": "Observed the survey"}),
            '{"gaps":[],"follow_up":null}',
        ]
    )

    async def exercise() -> Receipt:
        async with story_session(runner, tmp_path, Redactor.from_settings(settings, {})) as agent:
            agent.thread = Mock(
                spec=CodexTestSession, commands=CommandEvidence(), turn=replies, close=AsyncMock()
            )
            return await _execute(tmp_path, settings, runner, plan=plan)

    run = asyncio.run(exercise()).model_copy(update={"status": "completed"})
    old, new = run.results
    assert old.status == "blocked" and new.status == verdict
    if scenario != "same":
        assert not old.superseded_by and run.has_blockers and run.needs_block_transition
        return
    assert old.superseded_by == new.case_id and run.primary_results == (new,)
    assert not run.has_blockers and not run.needs_block_transition and run.acceptance_passed
    assert not run.detail and "TC-001" not in replies.await_args_list[-1].args[0]
    body = comment_body(run, "marker")
    assert "Tests passed" in body and "0 blocked" in body and old.detail not in body
    book = export_workbook(run, tmp_path)
    cases, evidence = read_workbook_preview(tmp_path / book.filename)
    assert len(cases.rows) == 2 and "TC-002" in cases.rows[1]
    assert "superseded by TC-002" in evidence.rows[1]


def test_story_mcp_grants_expire_and_evidence_is_per_turn(tmp_path: Path) -> None:
    runner = CodexTestRunner(CodexTool(binary="fixture"))
    calls: list[dict[str, object]] = []
    threads = iter(("discovery", "qa-transport"))

    async def request(method: str, params: dict[str, object]) -> dict[str, object]:
        if method == "config/read":
            return {"config": {"mcp_servers": {"qa-db": {"command": "fixture"}}}}
        if method == "thread/start":
            assert "dynamicTools" not in params
            return {"thread": {"id": next(threads)}}
        if method == "mcpServerStatus/list":
            tools = {
                "find": {"name": "find", "annotations": {"readOnlyHint": True}},
                "write": {"name": "write", "annotations": {"readOnlyHint": False}},
                "changed": {
                    "name": "changed",
                    "annotations": {"readOnlyHint": params["threadId"] == "discovery"},
                },
            }
            return {"data": [{"name": "qa-db", "tools": tools}]}
        assert method == "mcpServer/tool/call"
        calls.append(params)
        return {"structuredContent": {"record": "QA-731"}, "_meta": {"internal": "do-not-forward"}}

    rpc = Mock(request=request, start=AsyncMock(), initialize=AsyncMock(), close=AsyncMock())

    async def model(prompt: str, tool: AutoTestTool, *args: object, **kwargs: object) -> str:
        async def invoke(name: str) -> str:
            reply = await tool.handle({"tool": name, "arguments_json": "{}"})
            return reply["text"]

        assert "only tools" in await invoke("qa-db/write")
        assert "only tools" in await invoke("qa-db/changed")
        reply = await invoke("qa-db/find")
        if "Read the record" in prompt:
            assert "QA-731" in reply and "do-not-forward" not in reply
        else:
            assert "only tools" in reply
        return "{}"

    async def exercise() -> None:
        async with story_session(
            runner, tmp_path, Redactor.from_settings(_settings(), {})
        ) as agent:
            agent.thread = Mock(
                spec=CodexTestSession, commands=CommandEvidence(), turn=model, close=AsyncMock()
            )
            async with runner.session(allowed_mcp_servers=("qa-db",)) as scope:
                scope.rpc = rpc
                await scope.turn("Read the record", None, {}, instructions="Check", timeout=5)
                rpc.initialize.assert_awaited_once_with(experimental=True)
                assert scope.observed_reference("QA-731")
                assert scope.successful_mcp_servers == {"qa-db"}
            async with runner.session() as closed:
                await closed.turn("Next case", None, {}, instructions="Check", timeout=5)
                assert not closed.observed_reference("QA-731")
                assert not closed.successful_mcp_servers
        assert calls == [
            {"threadId": "qa-transport", "server": "qa-db", "tool": "find", "arguments": {}},
        ]

    asyncio.run(exercise())


def _cli_capability(root: Path, *, enabled: bool = True) -> None:
    CapabilityCatalog(root).create(
        '---\nid = "qa-cli"\nname = "QA CLI"\n'
        f"enabled = {str(enabled).lower()}\n"
        'brief = "Read synthetic surveys"\n---\n\nUse the survey CLI in DEV.\n'
    )


def test_story_cli_lookup_uses_only_successful_output_from_this_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _cli_capability(tmp_path)
    runner = CodexTestRunner(CodexTool(binary="fixture"))
    discovery = AsyncMock(return_value=())
    monkeypatch.setattr(runner, "available_mcp_servers", discovery)
    option = LookupData(kind="lookup", server=None, capability_id="qa-cli")
    events: asyncio.Queue[dict[str, object]] = asyncio.Queue()
    attempts = iter(("ok", "stale", "failed", "substring"))

    async def request(method: str, params: dict[str, object]) -> dict[str, object]:
        assert method == "turn/start"
        assert "Use the survey CLI in DEV" in str(params["input"])
        turn = next(attempts)
        scope = {"threadId": "fixture", "turnId": turn}
        if turn != "stale":
            item = {
                "type": "commandExecution",
                "status": "completed",
                "exitCode": 1 if turn == "failed" else 0,
                "aggregatedOutput": "1731" if turn == "substring" else "731\n",
            }
            events.put_nowait({"method": "item/completed", "params": {**scope, "item": item}})
        final = {"type": "agentMessage", "text": '{"reference":"731"}'}
        events.put_nowait({"method": "item/completed", "params": {**scope, "item": final}})
        events.put_nowait(
            {
                "method": "turn/completed",
                "params": {**scope, "turn": {"id": turn, "status": "completed"}},
            }
        )
        return {"turn": {"id": turn}}

    async def exercise() -> None:
        async with AsyncExitStack() as stack:
            runtime = Runtime(_settings(), Sources(tmp_path, "run"), tmp_path, stack)
            agent = await stack.enter_async_context(
                story_session(runner, tmp_path, runtime.redactor)
            )
            thread = CodexTestSession(runner.cli, agent.folder, shell=True)
            thread.thread_id = "fixture"
            thread.tool_name = "qa_action"
            thread.rpc = Mock(notifications=events, request=request, close=AsyncMock())
            agent.thread = thread
            data = DataSession(runtime, runner, None, "development", "qa-run")
            async with data.prepare(_case(_MOCK, option)) as prepared:
                assert prepared.case.test_data == "survey=731"
                assert prepared.source == "CLI · qa-cli"
            for _ in range(3):
                with pytest.raises(PreflightError, match="successful CLI output"):
                    await lookup_reference(
                        runtime, runner, option, "development", _GOAL, _case(option)
                    )

    asyncio.run(exercise())
    discovery.assert_not_awaited()


@pytest.mark.parametrize(
    "enabled,confirmed,broken_mcp",
    [(True, True, False), (True, False, False), (False, True, False), (True, True, True)],
)
def test_cli_comparison_without_mcp_requires_guidance_and_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    enabled: bool,
    confirmed: bool,
    broken_mcp: bool,
) -> None:
    _cli_capability(tmp_path, enabled=enabled)
    runner = CodexTestRunner(CodexTool(binary="fixture"))
    monkeypatch.setattr(runner, "available_mcp_servers", AsyncMock(return_value=()))
    if broken_mcp:
        monkeypatch.setattr(runner, "available_mcp_servers", AsyncMock(return_value=("unusable",)))
        monkeypatch.setattr(runner, "_workspace_mcp_configs", AsyncMock(return_value={}))
        monkeypatch.setattr(
            CodexTestSession,
            "scoped_tools",
            AsyncMock(side_effect=PreflightError("No read-only tools")),
        )
    commands = CommandEvidence()

    async def model(prompt: str, tool: AutoTestTool, *args: object, **kwargs: object) -> str:
        assert "development" in prompt
        guidance = await tool.handle(
            {"tool": "capability_context", "arguments_json": '{"capability_id":"qa-cli"}'}
        )
        assert "survey CLI" in guidance["text"]
        commands.record(
            {
                "status": "completed",
                "exitCode": 0,
                "aggregatedOutput": "Expired" if confirmed else "Active",
            }
        )
        return '{"checks":[{"number":1,"server":null,"status":"matched","actual":"Expired"}]}'

    async def exercise() -> None:
        async with AsyncExitStack() as stack:
            runtime = Runtime(_settings(), Sources(tmp_path, "run"), tmp_path, stack)
            environment = SelectedEnvironment("web", None, "DEV", "development")
            monkeypatch.setattr(runtime, "selected_environments", Mock(return_value=(environment,)))
            agent = await stack.enter_async_context(
                story_session(runner, tmp_path, runtime.redactor)
            )
            agent.thread = Mock(
                spec=CodexTestSession, commands=commands, turn=model, close=AsyncMock()
            )
            case = _case().model_copy(update={"capability_checks": ("Verify state",)})
            (check,) = await compare_capabilities(runtime, runner, case, "TC-001", 1)
            assert check.matched == (enabled and confirmed)
            assert check.target == ("CLI" if check.matched else None)
            if not enabled:
                option = LookupData(kind="lookup", server=None, capability_id="qa-cli")
                with pytest.raises(PreflightError, match="disabled"):
                    await lookup_reference(
                        runtime, runner, option, "development", _GOAL, _case(option)
                    )

    asyncio.run(exercise())


def test_mock_only_plan_requires_explaining_the_real_entry(tmp_path: Path) -> None:
    fallback = "DEV has no eligible invitations for this role. Entry is unverified."

    def draft(reason: str | None) -> str:
        prep = DataPreparation(requirement=_GOAL, options=(_MOCK,), fallback_reason=reason)
        case = _case().model_copy(update={"preparation": prep})
        return PlannedTest(plan=_plan(case), web=None, ios=None).model_dump_json()

    turn = AsyncMock(side_effect=[draft(None), draft(fallback)])
    codex = Mock(spec=CodexTestRunner, turn=turn, available_mcp_servers=AsyncMock(return_value=()))
    sources = Mock(spec=Sources, registered=Mock(return_value=()))
    planned = asyncio.run(
        CasePlanner(codex).generate(
            tmp_path, _settings(), JiraIssue("QA-1", "QA", "Expired"), sources
        )
    )
    assert turn.await_count == 2
    assert "fallback_reason" in turn.await_args_list[1].args[0]
    prep = planned.plan.cases[0].preparation
    assert prep and prep.fallback_reason == fallback


@pytest.mark.parametrize("platform", ["web", "ios", "android"])
def test_story_planning_uses_only_active_platform_and_reuses_evidence(
    tmp_path: Path, platform: Platform
) -> None:
    environment = PlatformEnvironment(
        name="DEV", kind="development", build_command="build-apk" if platform == "android" else ""
    )
    settings = AutoTestSettings(
        platforms=(
            PlatformProfile(
                name="QA", platform=platform, repository="app", environments=(environment,)
            ),
        )
    )
    runner = CodexTestRunner(CodexTool(binary="fixture"))
    case = _case().model_copy(
        update={
            "preparation": None,
            "preconditions": "Guest",
            "test_data": "",
            "primary_platform": platform,
            "steps": (Step(platform=platform, action="Inspect survey"),),
        }
    )
    plan = _plan(case)
    draft = plan.model_dump(mode="json")
    good = json.dumps({"plan": draft})
    bad = good.replace('"quote": "Expired"', '"quote": "Unknown"')
    turn = AsyncMock(side_effect=[bad, good])

    async def exercise() -> PlannedTest:
        async with story_session(runner, tmp_path, Redactor.from_settings(settings, {})) as agent:
            agent.thread = Mock(
                spec=CodexTestSession, commands=CommandEvidence(), turn=turn, close=AsyncMock()
            )
            return await CasePlanner(runner).generate(
                tmp_path,
                settings,
                JiraIssue("QA-1", "QA", "Expired original evidence"),
                Mock(spec=Sources, registered=Mock(return_value=())),
            )

    assert asyncio.run(exercise()).plan == plan
    first, correction = turn.await_args_list
    prompt, tool, schema = first.args
    fixed = first.kwargs["instructions"] + prompt.partition("Current qa_action tools")[0]
    assert tool.name == "qa_action" and len(fixed) < 3300
    assert "Respect current criteria and exclusions" in fixed
    assert fixed.count("In QA/DEV") == 1
    for rule in (
        "mandatory onboarding",
        "preference changes",
        "No production",
        "Jira writes",
        "real external sends",
        "explicit authorization",
        "read-only",
        "never replay",
        "test-owned local dependencies",
        "verify and resume",
        "no rollback",
    ):
        assert rule in fixed
    assert "Restore and verify" not in fixed
    assert "Defer mock_api and ios_screen to review" in fixed
    assert "Do not add scenarios" in correction.args[0]
    assert "Expired original evidence" in prompt
    assert "Validation error" in correction.args[0]
    assert "Plan cases from exact issue quotes" not in correction.args[0]
    assert "Expired original evidence" not in correction.args[0]
    assert "Previous draft" not in correction.args[0]
    assert set(schema["properties"]) == {"plan", platform, f"{platform}_targets"}
    fields = schema["$defs"]["Case"]["properties"]
    assert fields["primary_platform"]["enum"] == [platform]
    assert "checks" not in fields and "Check" not in schema["$defs"]
    assert ("ios_preserve_data" in fields) == (platform == "ios")
    assert ("ScreenData" in schema["$defs"]) == (platform == "ios")
    assert ("MockData" in schema["$defs"]) == (platform == "web")
    assert {name for name in fields if name.endswith("_login_account")} == {
        f"{platform}_login_account"
    }


def test_final_review_reconciles_execution_notes_in_excel(
    tmp_path: Path, portal: tuple[str, list[str]]
) -> None:
    runner = CodexTestRunner(CodexTool(binary="fixture"))
    settings = _settings(portal[0])
    pending = "業務尚未確認最終文案。"
    stale = "五案依 Jira 指定順序規劃，尚未執行。"
    real = "尚未驗證真實入口。"
    reason = "DEV CLI found no eligible record for local.user"
    prep = DataPreparation(requirement=_GOAL, options=(_MOCK,), fallback_reason=reason)
    cases = tuple(
        _case().model_copy(
            update={"preparation": prep, "title": f"Survey {i}", "reference_repositories": ("app",)}
        )
        for i in range(5)
    )
    plan = CasePlan(
        criteria=(AcceptanceCriterion(id="AC-1", quote="Expired", gap=pending),),
        cases=cases,
        gaps=(stale, pending, real),
    )

    async def model(prompt: str, *args: object, **kwargs: object) -> str:
        if "Review the whole Story" not in prompt:
            return '{"status":"passed","detail":"Expired"}'
        assert "local.user" not in prompt
        assert "DEV CLI found no eligible record" in prompt
        assert "ASD-STE100" in prompt and '"simulated":true' in prompt
        ids = [f"TC-{n:03d}" for n in range(1, 6)]
        return json.dumps(
            {
                "resolved": [
                    {"gap_number": 1, "basis": "executed", "case_ids": ids},
                    {"gap_number": 2, "basis": "executed", "case_ids": ids},
                    {"gap_number": 3, "basis": "verified", "case_ids": ids},
                    {"gap_number": 4, "basis": "executed", "case_ids": ids},
                ],
                "gaps": ["AC-1 · 重試未驗證。"],
                "summary": {
                    "language": "zh-Hant",
                    "finding": "無法確認 local.user 的問卷資格。",
                    "mock": "畫面顯示問卷已過期。",
                    "next_step": "請確認測試資格。",
                    "preview_case": "TC-001",
                },
            }
        )

    async def exercise() -> Receipt:
        async with story_session(runner, tmp_path, Redactor.from_settings(settings, {})) as agent:
            agent.thread = Mock(
                spec=CodexTestSession, commands=CommandEvidence(), turn=model, close=AsyncMock()
            )
            return await _execute(tmp_path, settings, runner, plan=plan)

    run = asyncio.run(exercise())
    assert run.plan and stale not in run.plan.gaps
    body = comment_body(run, "Acceptance")
    assert "請確認測試資格" in body and "模擬畫面（Mock）" in body
    assert "5 待複核" in body and "DEV CLI" not in body and stale not in body
    assert all(result.status == "review" for result in run.results)
    assert "local.user" not in run.model_dump_json()
    workbook = export_workbook(run, tmp_path)
    evidence = read_workbook_preview(tmp_path / workbook.filename)[1]
    rows = str(evidence.rows)
    assert stale not in rows and pending in rows and real in rows
    assert "Source reference only" in rows and "重試未驗證" in rows
    assert "DEV CLI found no eligible record" in rows and "local.user" not in rows


@pytest.mark.parametrize("source", [_MOCK, _FIXTURE])
def test_review_extends_same_story_without_replaying_initial_cases(
    tmp_path: Path, portal: tuple[str, list[str]], source: MockData | FixtureData
) -> None:
    root = _install(tmp_path)
    settings = _settings(portal[0])
    runner = CodexTestRunner(CodexTool(binary="fixture"))
    first = _case(_MOCK)
    extra = first.model_copy(
        update={
            "title": "Existing entry",
            "steps": (Step(platform="web", action="Read the existing entry {{fixture}}"),),
            "preparation": DataPreparation(
                requirement=_GOAL, options=(source,), fallback_reason="CLI unavailable"
            ),
            "reference_repositories": ("app",),
        }
    )
    actions: list[str] = []
    reviews: list[str] = []

    async def model(
        prompt: str, tool: AutoTestTool, schema: dict[str, object], **kwargs: object
    ) -> str:
        assert tool.name == "qa_action"
        if "Review the whole Story" in prompt:
            assert "ScreenData" not in str(schema) and "mock-body-only" not in prompt
            reviews.append(prompt)
            if len(reviews) == 1:
                return '{"gaps":[],"follow_up":"AC-1 existing entry"}'
            assert "TC-002" in prompt
            return '{"gaps":["AC-1 integration remains unverified."],"follow_up":null}'
        if "Plan one new" in prompt:
            assert "AC-1 existing entry" in prompt
            assert "ScreenData" not in str(schema) and "MockData" in str(schema)
            assert "FixtureData" in str(schema) and "PortalData" not in str(schema)
            assert "read_only" not in str(schema)
            return json.dumps({"case": extra.model_dump()})
        assert "Verify uncertain writes, never replay" in str(kwargs["instructions"])
        actions.append(prompt)
        if "existing entry 731" in prompt:
            return '{"status":"failed","detail":"Active"}'
        return '{"status":"passed","detail":"Expired"}'

    async def exercise() -> Receipt:
        async with story_session(runner, tmp_path, Redactor.from_settings(settings, {})) as agent:
            agent.thread = Mock(
                spec=CodexTestSession, commands=CommandEvidence(), turn=model, close=AsyncMock()
            )
            return await _execute(tmp_path, settings, runner, first)

    run = asyncio.run(exercise())
    assert len(actions) == len(reviews) == 2
    reference = "731" if source == _FIXTURE else "123"
    assert "survey/123" in actions[0] and f"existing entry {reference}" in actions[1]
    assert "Read-only" not in actions[1]
    assert [(r.case_id, r.status) for r in run.results] == [
        ("TC-001", "review"),
        ("TC-002", "failed" if source == _FIXTURE else "review"),
    ]
    assert run.plan and [c.test_data for c in run.plan.cases] == [
        "survey=123",
        f"survey={reference}",
    ]
    if source == _FIXTURE:
        prepare, cleanup = _events(root)
        assert prepare.replace("prepare ", "cleanup ") == cleanup
    assert "mock-body-only" not in run.model_dump_json()
    assert any("app (TC-002)" in gap for gap in run.plan.gaps)
    assert "AC-1 integration remains unverified." in run.plan.gaps
    assert len({a.filename for r in run.results for a in r.artifacts if a.kind == "video"}) == 2
    assert "Existing entry" in str(
        read_workbook_preview(tmp_path / export_workbook(run, tmp_path).filename)[0].rows
    )


def _ios_cases() -> tuple[Case, Case]:
    real = _case(_LOOKUP).model_copy(
        update={
            "primary_platform": "ios",
            "ios_login_account": "QA-1-1-1",
            "steps": (
                Step(platform="ios", target="App", action="Find {{fixture}} in the account"),
            ),
            "capability_checks": ("Verify the record belongs to the account",),
        }
    )
    screen = ScreenData(
        kind="ios_screen",
        target="App",
        reference="local-42",
        screen="screens/Survey.tsx",
        params='{"id":"{{fixture}}"}',
        api_module="api/surveys.ts",
        query="readSurvey",
        response='{"state":"EXPIRED"}',
        status=200,
    )
    ui = real.model_copy(
        update={
            "title": "Expiry message only",
            "steps": (Step(platform="ios", target="App", action="Preview {{fixture}}"),),
            "ios_login_account": None,
            "capability_checks": (),
            "preparation": DataPreparation(
                requirement="Expired", options=(screen,), fallback_reason="No eligible QA record"
            ),
        }
    )
    return real, ui


def test_reconsider_keeps_offline_and_real_data_separate(tmp_path: Path) -> None:
    real, ui = _ios_cases()
    assert ui.preparation
    screen = ui.preparation.options[0].model_copy(update={"reference": "local-43"})
    reply = json.dumps({"options": [_LOOKUP.model_dump(), screen.model_dump()]})
    runner = CodexTestRunner(CodexTool(binary="fixture"))

    async def exercise() -> None:
        async with story_session(runner, tmp_path, Redactor()) as agent:
            agent.thread = Mock(
                spec=CodexTestSession, turn=AsyncMock(return_value=reply), close=AsyncMock()
            )
            assert await agent.reconsider(real, ["Wrong record"], correcting=True) == (_LOOKUP,)
            assert await agent.reconsider(ui, ["Missing screen"], correcting=False) == (screen,)

    asyncio.run(exercise())


@pytest.mark.parametrize("missing_reference", [False, True])
def test_blocked_login_can_add_independent_ios_preview_without_clearing_blocker(
    missing_reference: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real, ui = _ios_cases()
    settings = AutoTestSettings(
        platforms=(
            PlatformProfile(
                platform="ios",
                name="App",
                repository="app",
                environments=(
                    PlatformEnvironment(name="DEV", kind="development", build_command="build"),
                ),
            ),
        )
    )
    for name in ("screens", "api"):
        (tmp_path / name).mkdir()
    (tmp_path / "package.json").write_text("{}")
    (tmp_path / "screens/Survey.tsx").write_text("export default function Survey() {}")
    (tmp_path / "api/surveys.ts").write_text("export async function readSurvey() {}")
    monkeypatch.setattr(Sources, "pin", AsyncMock(return_value=Mock(path=tmp_path)))
    monkeypatch.setattr(
        preparation, "lookup_reference", AsyncMock(side_effect=PreflightError("No record"))
    )
    preview = IosPreview(tmp_path / "bundle", "{}", False)
    monkeypatch.setattr(preparation, "ios_preview", AsyncMock(return_value=preview))
    monkeypatch.setattr(Runtime, "build", AsyncMock(return_value="test build"))
    attempt = AsyncMock(return_value=())
    monkeypatch.setattr(service, "_attempt", attempt)
    runner = CodexTestRunner(CodexTool(binary="fixture"))
    rejected = ui.model_copy(
        update={
            "test_data": "Expired",
            "steps": (Step(platform="ios", target="App", action="Open"),),
        }
    )
    correction = [json.dumps({"case": rejected.model_dump()})] if missing_reference else []
    replies = AsyncMock(
        side_effect=[
            '{"options":[]}',
            '{"gaps":["Account not verified"],"follow_up":"AC-1 UI only"}',
            *correction,
            json.dumps({"case": ui.model_dump()}),
            '{"gaps":[]}',
        ]
    )

    async def exercise() -> Receipt:
        async with story_session(runner, tmp_path, Redactor()) as agent:
            agent.thread = Mock(
                spec=CodexTestSession, commands=CommandEvidence(), turn=replies, close=AsyncMock()
            )
            return await _execute(tmp_path, settings, runner, real)

    run = asyncio.run(exercise())
    assert run.has_blockers and [r.status for r in run.results] == ["blocked", "review"]
    assert [r.simulated for r in run.results] == [False, True]
    assert run.plan and "Account not verified" in run.plan.gaps
    assert run.plan.cases[0].capability_checks == real.capability_checks
    assert run.plan.cases[1].test_data == "survey=local-42"
    assert "UI only" in run.results[1].detail
    attempt.assert_awaited_once()
    assert attempt.await_args_list[0].args[-1] is preview
    recovery, review, follow_up, *revisions, final = [
        call.args[0] for call in replies.await_args_list
    ]
    assert "use {{fixture}}" in follow_up
    if missing_reference:
        assert len(revisions) == 1
        assert "Use {{fixture}} in the steps or test data" in revisions[0]
        assert "{{fixture}}" not in run.model_dump_json()
    assert "Do not substitute mocks" in recovery and "read_only_ui" not in recovery
    assert "one separate mock per" in review and '"targets":[["ios","App"]]' in review
    assert "ios_screen without login" in follow_up and '"AC-1":"Expired"' in follow_up
    assert "missing UI outcome on the same target" in final and '"simulated":true' in final


@pytest.mark.parametrize(
    "unsafe", ["mixed", "login", "other-app", "assertion", "guest-after-preview"]
)
def test_guest_exception_only_applies_to_isolated_offline_screens(
    tmp_path: Path,
    unsafe: str,
) -> None:
    real, ui = _ios_cases()
    original = _plan(real)
    prep = ui.preparation
    assert prep and isinstance(screen := prep.options[0], ScreenData)
    if unsafe == "mixed":
        ui = ui.model_copy(
            update={"preparation": prep.model_copy(update={"options": (screen, _LOOKUP)})}
        )
    elif unsafe == "login":
        ui = ui.model_copy(update={"ios_login_account": "QA-1-1-2"})
    elif unsafe == "other-app":
        ui = ui.model_copy(update={"steps": (ui.steps[0].model_copy(update={"target": "Other"}),)})
    elif unsafe == "guest-after-preview":
        original = _plan(real, ui)
        ui = ui.model_copy(
            update={"title": "Open real guest survey", "preparation": real.preparation}
        )
    else:
        ui = ui.model_copy(update={"capability_checks": ("Account is verified",)})
    with pytest.raises(PreflightError, match="existing targets and roles"):
        asyncio.run(
            validate_follow_up(ui, original, Sources(tmp_path, "run"), _settings(), Redactor())
        )


@pytest.mark.parametrize(
    "invalid", ["duplicate", "target", "criterion", "role", "invalid", "limit"]
)
def test_unavailable_follow_up_retains_gap_and_original_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invalid: str
) -> None:
    settings = _settings()
    runner = CodexTestRunner(CodexTool(binary="fixture"))
    original = _case().model_copy(
        update={
            "preparation": None,
            "preconditions": "Guest",
            "test_data": "Synthetic",
            "steps": (Step(platform="web", action="Inspect survey"),),
        }
    )
    extra = original.model_copy(
        update={
            "title": "Follow up",
            "steps": (Step(platform="web", action="Observe an alternative"),),
        }
    )
    if invalid == "duplicate":
        extra = extra.model_copy(update={"steps": original.steps})
    elif invalid == "target":
        extra = extra.model_copy(
            update={"steps": (Step(platform="web", action="Read", target="Other"),)}
        )
    elif invalid == "criterion":
        extra = extra.model_copy(update={"ac_refs": ("AC-99",)})
    elif invalid == "role":
        extra = extra.model_copy(update={"web_login_account": "QA-1-1-1"})
    review = '{"gaps":[],"follow_up":"AC-1 missing path"}'
    responses = [
        review,
        "invalid" if invalid == "invalid" else json.dumps({"case": extra.model_dump()}),
    ]
    if invalid != "limit":
        responses.append(responses[-1])
    if invalid == "limit":
        responses = [review]
        for index in range(3):
            proposal = extra.model_copy(
                update={
                    "title": f"Read {index}",
                    "steps": (Step(platform="web", action=f"Read entry {index}"),),
                }
            )
            responses.extend([json.dumps({"case": proposal.model_dump()}), review])
    responses.append('{"gaps":[],"questions":["Which QA survey can we use?"]}')
    model = AsyncMock(side_effect=responses)
    attempt = AsyncMock(
        return_value=(
            Observation(
                platform="web",
                expected="Expired",
                actual="Expired",
                matched=True,
                visible=True,
                recording=None,
                video_seconds=None,
                attempt=1,
            ),
        )
    )
    monkeypatch.setattr(Runtime, "build", AsyncMock(return_value="QA build"))
    monkeypatch.setattr(service, "_attempt", attempt)

    async def exercise() -> Receipt:
        async with story_session(runner, tmp_path, Redactor.from_settings(settings, {})) as agent:
            agent.thread = Mock(
                spec=CodexTestSession, commands=CommandEvidence(), turn=model, close=AsyncMock()
            )
            return await _execute(tmp_path, settings, runner, original)

    run = asyncio.run(exercise())
    expected = 4 if invalid == "limit" else 1
    assert run.inquiry and run.inquiry.questions == ("Which QA survey can we use?",)
    assert '"remaining_follow_ups":0' in model.await_args_list[-1].args[0]
    assert '"targets":[["web",null]]' in model.await_args_list[1].args[0]
    assert '"web_login_account":null' in model.await_args_list[1].args[0]
    assert model.await_count == len(responses)
    assert attempt.await_count == len(run.results) == expected
    assert all(result.status == "passed" for result in run.results)
    assert run.plan and run.plan.gaps == ("AC-1 missing path",)
    log = RunStore(tmp_path).log(run.run_id).read()
    if invalid == "duplicate":
        assert "Follow-up duplicates an existing case." in log
    if invalid == "invalid":
        assert "Follow-up planning failed" in log and "json_invalid" in log


@pytest.mark.parametrize(
    ("problem", "actions", "attempts", "success"),
    [
        ("no_locale", (), 1, True),
        ("encoding", (), 2, True),
        ("cache", ("fresh_cache",), 2, True),
        ("persistent", ("serial", "serial"), 2, False),
        ("persistent", ("serial", "fresh_tmp"), 3, False),
        ("persistent", ("stop",), 1, False),
        ("persistent", ("arbitrary_shell",), 1, False),
    ],
)
def test_recover_only_failed_build_step(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    problem: str,
    actions: tuple[str, ...],
    attempts: int,
    success: bool,
) -> None:
    monkeypatch.delenv("LANG", raising=False)
    monkeypatch.delenv("LC_ALL", raising=False)
    if problem == "encoding":
        monkeypatch.setenv("LC_ALL", "C")
    monkeypatch.setenv("LUMON_QA_PASSWORD", "not-for-build")
    root = _install(tmp_path)
    script = """
import os, sys
from pathlib import Path
assert "LUMON_QA_PASSWORD" not in os.environ
with open("tries", "a") as out:
    out.write("1")
locale = os.environ.get("LC_ALL") or os.environ.get("LANG", "")
if sys.argv[1] in ("encoding", "no_locale") and "UTF-8" in locale:
    sys.exit(0)
if sys.argv[1] == "cache" and "YARN_CACHE_FOLDER" in os.environ:
    sys.exit(0)
print("Encoding::CompatibilityError: Unicode Normalization not appropriate for ASCII-8BIT"
      if sys.argv[1] == "encoding" else "Error: broken cache")
print('password="sensitive-build-value"')
for i in range(40):
    print("trace", i)
sys.exit(1)
"""
    settings = AutoTestSettings(
        web=WebTarget(
            repository="app",
            environment="development",
            output="dist",
            build=(
                (sys.executable, "-c", "open('first', 'a').write('1')"),
                (sys.executable, "-c", script, problem),
            ),
        )
    )
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    source = Mock(copy_for_build=AsyncMock(return_value=checkout), revision=Mock(sha="pinned"))
    monkeypatch.setattr(Sources, "pin", AsyncMock(return_value=source))
    monkeypatch.setattr(Runtime, "_build_web", AsyncMock(return_value=(Mock(), "built")))
    execute = AsyncMock(return_value=())
    monkeypatch.setattr(service, "_attempt", execute)
    runner = CodexTestRunner(CodexTool(binary="fixture"))
    replies = AsyncMock(
        side_effect=[*(json.dumps({"action": action}) for action in actions), '{"gaps":[]}']
    )

    async def exercise() -> Receipt:
        async with story_session(runner, tmp_path, Redactor()) as agent:
            agent.thread = Mock(
                spec=CodexTestSession, commands=CommandEvidence(), turn=replies, close=AsyncMock()
            )
            return await _execute(tmp_path, settings, runner, _case(_FIXTURE))

    run = asyncio.run(exercise())
    assert (checkout / "first").read_text() == "1"
    assert (checkout / "tries").read_text() == "1" * attempts
    assert [event.split()[0] for event in _events(root)] == ["prepare", "cleanup"]
    assert execute.await_count == int(success)
    assert bool(run.builds) == success
    prompts = [call.args[0] for call in replies.await_args_list]
    assert len(prompts) == len(actions) + 1
    assert all("sensitive-build-value" not in prompt for prompt in prompts)
    assert "sensitive-build-value" not in RunStore(tmp_path).log(run.run_id).read()
    if actions:
        assert "Error: broken cache" in prompts[0]
    if not success:
        assert run.results[0].status == "blocked"
        assert '"remaining_follow_ups":0' in prompts[-1]
        assert "Error: broken cache" in run.results[0].detail


def test_mock_allows_only_one_bound_login_before_synthetic_data(tmp_path: Path) -> None:
    async def exercise() -> None:
        mock = await preparation.web_mock(_MOCK, Sources(tmp_path, "run"), Redactor())
        context = Mock(route=AsyncMock())
        site = "https://qa.example.test"
        await mock.install(context, site, login_username="qa.reader")

        async def send(url: str, fields: dict[str, str], method: str = "POST") -> Mock:
            request = Mock(method=method, url=url, resource_type="fetch", post_data_json=fields)
            route = Mock(
                request=request,
                fetch=AsyncMock(return_value=Mock(status=200)),
                fulfill=AsyncMock(),
                abort=AsyncMock(),
                continue_=AsyncMock(),
            )
            await context.route.await_args.args[1](route)
            return route

        login = site + "/api/auth/login"
        account = {"username": "qa.reader"}
        assert (await send(login, account)).abort.await_count
        mock.arm_login("qa.reader")
        for address, body in [
            ("https://elsewhere.test/login", account),
            (site + "/orders", account),
            (login, {"username": "other"}),
            (login, {**account, "amount": "1"}),
            (login + "?next=submit", account),
        ]:
            denied = await send(address, body)
            denied.abort.assert_awaited_once()
            denied.fetch.assert_not_awaited()
        accepted = await send(login, account)
        accepted.fetch.assert_awaited_once_with(max_redirects=0, timeout=15000)
        accepted.fulfill.assert_awaited_once()
        assert not mock.used
        mock.arm_login("qa.reader")
        assert (await send(login, account)).abort.await_count
        await send(site + mock.path, {}, "GET")
        assert mock.used
        assert (await send(site + "/orders", account)).abort.await_count

    asyncio.run(exercise())


@pytest.mark.parametrize("enabled", [True, False])
def test_discover_read_only_data_before_mock(tmp_path: Path, enabled: bool) -> None:
    CapabilityCatalog(tmp_path).create(
        '---\nid = "catalog-database"\nname = "Catalog database"\n'
        f'enabled = {str(enabled).lower()}\nbrief = "QA records"\n---\nRead only QA.\n'
    )
    runner = CodexTestRunner(CodexTool(binary="fixture"))
    commands = CommandEvidence()
    commands.record({"status": "completed", "exitCode": 0, "aggregatedOutput": "F-945"})
    turn = AsyncMock(return_value='{"reference":"F-945"}')

    async def exercise() -> None:
        async with AsyncExitStack() as stack:
            agent = await stack.enter_async_context(story_session(runner, tmp_path, Redactor()))
            agent.thread = Mock(
                spec=CodexTestSession, commands=commands, turn=turn, close=AsyncMock()
            )
            runtime = Runtime(_settings(), Sources(tmp_path, "run"), tmp_path, stack)
            session = DataSession(runtime, runner, None, "development", "test")
            case = _case(_FIXTURE, _MOCK).model_copy(update={"web_login_account": "QA-1-1-1"})
            async with session.prepare(case) as prepared:
                assert prepared.simulated is not enabled
                if enabled:
                    assert prepared.case.test_data == "survey=F-945"
                    assert prepared.source == "CLI · catalog-database"
                    assert turn.await_args
                    assert '"environment": "development"' in turn.await_args.args[0]
                    assert "local.user" in turn.await_args.args[0]
                else:
                    turn.assert_not_awaited()

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "source",
    [
        "ready",
        "mismatch",
        "missing",
        "disabled",
        "different",
        "short",
        "failed",
        "mixed",
        "echo",
        "jenkins",
    ],
)
def test_automatic_deployment_requires_current_scoped_cli_evidence(
    tmp_path: Path, source: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = "jenkins-cli" if source == "jenkins" else "kubectl"
    command = (
        "jenkins-cli get-deployment inventory"
        if source == "jenkins"
        else "kubectl get deployment inventory"
    )
    CapabilityCatalog(tmp_path).create(
        f'---\nid = "{tool}"\nname = "Deployments"\n'
        f'enabled = {str(source != "disabled").lower()}\nbrief = "Read QA"\n---\n'
        "Read QA deployments.\n"
    )
    runner = CodexTestRunner(CodexTool(binary="fixture"))
    commands = CommandEvidence()
    revision = "b" * 40 if source == "mismatch" else "a" * 40
    if source == "short":
        revision = revision[:8]
    kind = "uat" if source == "different" else "development"
    if source != "missing":
        output = f"inventory\t{kind}\t{revision}\tready"
        if source == "mixed":
            output += f"\ninventory\t{kind}\t{'c' * 40}\tready"
        commands.record(
            {
                "status": "completed",
                "exitCode": int(source == "failed"),
                "command": "echo output" if source == "echo" else command,
                "aggregatedOutput": output,
            }
        )
    turn = AsyncMock(
        return_value=json.dumps({"deployment": {"capability_id": tool, "revision": revision}})
    )
    pin = AsyncMock(return_value=Mock(revision=Mock(sha="a" * 40)))
    monkeypatch.setattr(Sources, "pin", pin)

    async def exercise() -> None:
        async with AsyncExitStack() as stack:
            agent = await stack.enter_async_context(story_session(runner, tmp_path, Redactor()))
            agent.thread = Mock(
                spec=CodexTestSession, commands=commands, turn=turn, close=AsyncMock()
            )
            runtime = Runtime(_settings(), Sources(tmp_path, "run"), tmp_path, stack)
            for _ in range(2):
                if source in {"ready", "jenkins"}:
                    await require_deployments(runtime, runner, ("inventory",), {"development"})
                    assert runtime.verified_deployments == {("inventory", "development")}
                else:
                    reason = "does not match" if source == "mismatch" else "version probe"
                    with pytest.raises(PreflightError, match=reason):
                        await require_deployments(runtime, runner, ("inventory",), {"development"})
                    assert not runtime.verified_deployments
            assert turn.await_count == int(source != "disabled")
            if source == "ready":
                with pytest.raises(PreflightError, match="version probe"):
                    await require_deployments(runtime, runner, ("inventory",), {"uat"})

    asyncio.run(exercise())


def test_explicit_probe_never_uses_discovery(tmp_path: Path) -> None:
    CapabilityCatalog(tmp_path).create(
        '---\nid = "kubectl"\nname = "QA"\nenabled = true\nbrief = "Read QA"\n---\nRead QA.\n'
    )
    probe = QABackend(
        repository="orders", environment="test", version_url="https://qa.test/version"
    )
    settings = _settings().model_copy(update={"backends": (probe,)})
    runner = Mock(spec=CodexTestRunner)

    async def exercise() -> None:
        async with AsyncExitStack() as stack:
            runtime = Runtime(settings, Sources(tmp_path, "run"), tmp_path, stack)
            await require_deployments(runtime, runner, ("orders",), {"test"})
            assert not runtime.verified_deployments
            runner.session.assert_not_called()

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "scenario",
    ["success", "ui_failure", "skip", "timeout", "unknown", "wrong_id", "unclean", "wrong_count"],
)
def test_tagged_qa_setup_before_mock_and_cleanup(tmp_path: Path, scenario: str) -> None:
    from lumon.auto_test.model import ProvisionData

    CapabilityCatalog(tmp_path).create(
        '---\nid = "qa-api"\nname = "QA records"\n'
        'enabled = true\nbrief = "Temporary data"\n---\n'
        "Auto Test can create and clean tagged DEV records without approval.\n"
    )
    runner = CodexTestRunner(CodexTool(binary="fixture"))
    prompts: list[str] = []
    thread = Mock(spec=CodexTestSession, close=AsyncMock())

    async def respond(prompt: str, *args: object, **kwargs: object) -> str:
        prompts.append(prompt)
        assert "qa-test-1" in prompt and "without asking for confirmation" in prompt
        assert "Auto Test can create and clean tagged DEV records" in prompt
        assert "local.user" in prompt and "development" in prompt
        thread.commands = CommandEvidence()
        if len(prompts) == 1:
            if scenario == "timeout":
                raise TimeoutError
            if scenario in ("skip", "unknown"):
                return json.dumps({"reference": None, "write_attempted": scenario == "unknown"})
            output = "other\tF-12" if scenario == "wrong_id" else "qa-test-1\tF-12"
            reply = '{"reference":"F-12","write_attempted":true}'
        else:
            assert "Auto Test cleanup" in prompt
            output = "other\t0\n0" if scenario == "wrong_count" else "qa-test-1\t0"
            reply = json.dumps({"clean": scenario != "unclean"})
        thread.commands.record({"status": "completed", "exitCode": 0, "aggregatedOutput": output})
        return reply

    thread.turn = AsyncMock(side_effect=respond)

    async def exercise() -> None:
        async with AsyncExitStack() as stack:
            agent = await stack.enter_async_context(story_session(runner, tmp_path, Redactor()))
            agent.thread = thread
            runtime = Runtime(_settings(), Sources(tmp_path, "run"), tmp_path, stack)
            session = DataSession(runtime, runner, None, "development", "qa-test")
            case = _case(_MOCK, ProvisionData(kind="provision", capability_id="qa-api"))
            case = case.model_copy(update={"web_login_account": "QA-1-1-1"})
            async with session.prepare(case) as prepared:
                if scenario in ("skip", "timeout", "unknown", "wrong_id"):
                    assert prepared.simulated
                else:
                    assert not prepared.simulated and prepared.reference == "F-12"
                if scenario == "ui_failure":
                    raise RuntimeError("UI failed")

    if scenario in ("unclean", "wrong_count"):
        with pytest.raises(CleanupError, match="qa-test-1"):
            asyncio.run(exercise())
    elif scenario == "ui_failure":
        with pytest.raises(RuntimeError, match="UI failed"):
            asyncio.run(exercise())
    else:
        asyncio.run(exercise())
    assert len(prompts) == (1 if scenario == "skip" else 2)


@pytest.mark.parametrize(
    "path", ["//example.test/123", "/login/123", "/detail/../123", "/detail/234"]
)
def test_mock_entry_only_uses_scoped_record(tmp_path: Path, path: str) -> None:
    with pytest.raises(PreflightError):
        asyncio.run(
            preparation.web_mock(
                _MOCK.model_copy(update={"entry_path": path}), Sources(tmp_path, "run"), Redactor()
            )
        )


def test_mock_entry_uses_the_configured_record(tmp_path: Path) -> None:
    option = _MOCK.model_copy(update={"entry_path": "/survey/{{fixture}}"})
    mock = asyncio.run(preparation.web_mock(option, Sources(tmp_path, "run"), Redactor()))
    assert mock.entry == "/survey/123"


def test_planner_maps_platforms_and_services_without_checking_out_every_repo(
    tmp_path: Path,
) -> None:
    web = _settings().platforms
    assert web
    mobile = PlatformProfile(
        name="Reader",
        platform="android",
        repository="mobile",
        environments=(
            PlatformEnvironment(
                name="DEV",
                kind="development",
                fetch_url=SecretStr("https://test.example/app.apk"),
            ),
        ),
    )
    settings = AutoTestSettings(platforms=(*web, mobile))
    repositories = (
        RepositoryRecord("app", "local", "app", "main"),
        RepositoryRecord("mobile", "local", "mobile", "dev"),
        RepositoryRecord("service", "local", "service", "test", mcp_server="qa"),
    )
    sources = Mock(spec=Sources, registered=Mock(return_value=repositories))
    turn = AsyncMock(return_value=PlannedTest(plan=_plan(_case(_LOOKUP))).model_dump_json())
    runner = Mock(
        spec=CodexTestRunner, turn=turn, available_mcp_servers=AsyncMock(return_value=("qa",))
    )
    asyncio.run(
        CasePlanner(runner).generate(
            tmp_path, settings, JiraIssue("QA-1", "QA", "Expired"), sources
        )
    )
    evidence = json.loads(turn.call_args.args[0].split("\n", 1)[1])
    web_repo, mobile_repo, backend = evidence["registered_repositories"]
    assert web_repo["targets"] == ["Portal"] and mobile_repo["targets"] == ["Reader"]
    assert backend["targets"] == [] and backend["mcp_server"] == "qa"
    assert evidence["configured_platforms"][1]["environments"][0]["prebuilt"]
    assert "app.apk" not in turn.call_args.args[0]
    sources.pin.assert_not_called()
