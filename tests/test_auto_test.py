"""Auto Test contracts with local Git, a fixture Agent, and a fake Jira site."""

from __future__ import annotations

import asyncio
import base64
import json
import re
import shutil
import subprocess
import tomllib
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import Literal, cast
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4
from zipfile import ZipFile

import httpx
import pytest
import tomli_w
from fastapi.testclient import TestClient
from PIL import Image
from pydantic import ValidationError

from lumon.agents.agent.model import AgentResult
from lumon.auto_test import jira_media
from lumon.auto_test import service as auto_test
from lumon.auto_test.config import (
    AutoTestSettings,
    IosTarget,
    Platform,
    PlatformEnvironment,
    PlatformProfile,
)
from lumon.auto_test.control import PrepareRepo, Progress, Submit, send
from lumon.auto_test.evidence import Attachment
from lumon.auto_test.jira import JiraError, allow_status_retest
from lumon.auto_test.jira import TestJira as Jira
from lumon.auto_test.jira_media import document
from lumon.auto_test.jira_report import previews, question_body, report
from lumon.auto_test.model import (
    AcceptanceCriterion,
    AcceptanceReport,
    Artifact,
    Case,
    CaseResult,
    JiraInquiry,
    JiraReceipt,
    JiraReply,
    ManualCase,
    ManualCheck,
    ManualStep,
    Observation,
    PollResult,
    StageTiming,
    Step,
    StorySummary,
)
from lumon.auto_test.model import TestRun as RunReceipt
from lumon.auto_test.platforms import planner_platform_context
from lumon.auto_test.store import test_worker_lock as worker_lock
from lumon.dashboard.routes import create_app
from lumon.dashboard.service import DashboardService
from lumon.errors import InvalidInputError, PreflightError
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
        self.done_target = "Done"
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
                    {"id": "done", "toName": self.done_target, "requirements": []},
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
                self.status = self.done_target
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
                failure = self.upload_failure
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
) -> Case:
    return Case(
        title=title,
        ac_refs=("AC-1",),
        primary_platform=platform,
        path="Happy",
        preconditions="Signed in with a QA account.",
        steps=(Step(platform=platform, action="Save the QA draft."),),
        expected="Saved status is visible.",
    )


def _report(*cases: Case) -> AcceptanceReport:
    return AcceptanceReport(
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


def _save_screenshot(path: Path) -> None:
    image = Image.new("RGB", (32, 20), "white")
    image.paste("blue", (4, 4, 24, 12))
    image.save(path)


def _fixture_agent(
    monkeypatch: pytest.MonkeyPatch, report: AcceptanceReport | None = None
) -> list[str]:
    prompts: list[str] = []

    async def execute(workspace: Path, prompt: str) -> AgentResult:
        prompts.append(prompt)
        run_id, inbox = _run_inputs(prompt)
        payload: dict[str, object] = {
            "cases": [],
            "criteria": [],
            "summary": {"language": "en", "finding": "Test blocked."},
            "gaps": list(report.gaps) if report and report.gaps else ["Unavailable."],
        }
        if report and report.cases:
            payload = _submission()
            _save_screenshot(inbox / "draft.png")
            await asyncio.to_thread(
                send,
                run_id,
                Attachment(
                    file="draft.png", case_id="TC-001", ac=("AC-1",), platform="web", mode="real"
                ),
            )
        await asyncio.to_thread(send, run_id, Submit.model_validate({"report": payload}))
        return AgentResult(status="succeeded", final_text="Submitted.")

    monkeypatch.setattr(
        auto_test,
        "create_agent_runner",
        Mock(
            return_value=Mock(
                is_available=Mock(return_value=True),
                is_authenticated=Mock(return_value=True),
                run=execute,
            )
        ),
    )
    return prompts


def _run_inputs(prompt: str) -> tuple[UUID, Path]:
    identity = re.search(r"--run-id ([0-9a-f-]{36})", prompt)
    location = re.search(
        r"将媒体(?:文件|或后端证据 JSON)?\s*直接放入 `?([^`（，]+?)`?[（，]", prompt
    )
    assert identity and location
    return UUID(identity[1]), Path(location[1])


def _submission(platform: Platform = "web") -> dict[str, object]:
    return {
        "cases": [
            dict(
                _case("Save draft", platform).model_dump(mode="json"),
                case_id="TC-001",
                mode="real",
                status="passed",
                actual="Saved",
            )
        ],
        "criteria": [{"id": "AC-1", "quote": _REQUIREMENT}],
        "summary": {"language": "en", "finding": "Draft saved."},
    }


@pytest.mark.parametrize("path", ["../App.app", "/tmp/App.app", r"build\App.app", "build/Product"])
def test_ios_app_path_requires_a_relative_bundle_path(path: str) -> None:
    with pytest.raises(ValidationError):
        PlatformEnvironment(name="QA", kind="test", app_path=path)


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
        report=_report(_case("儲存草稿"), _case("送出審批"), _case("開啟信箱")),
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
    assert "測試失敗" in text and "✅ 通過 1 項 · ❌ 失敗 1 項 · Mock 1 項" in text
    assert text.index("TC-002") < text.index("TC-001") < text.index("TC-003")
    rich = json.dumps(jira_media.document(rendered, {}, blocker_root=False), ensure_ascii=False)
    for view in (text, rich):
        assert "✅ TC-001 · 通過" in view and "❌ TC-002 · 失敗" in view
        assert view.count("✅") == view.count("❌") == 2
        assert "預期結果" in view and "已儲存" in view
        assert "實際結果" in view and "草稿" in view
        assert (
            view.index("前置條件")
            < view.index("操作步驟")
            < view.index("預期結果")
            < view.index("實際結果")
        )
        assert "模擬畫面（Mock）" in view
        assert "old splash" not in view and "internal" not in view and "Excel" not in view


def test_jira_layout_change_preserves_prior_receipts_but_detects_changed_results() -> None:
    run = RunReceipt(
        run_id=uuid4(),
        workspace_id=uuid4(),
        jira_site=_JIRA,
        issue_key=_KEY,
        issue_title="Save draft",
        status="completed",
        report=_report(_case("Save draft")),
        results=(CaseResult(case_id="TC-001", status="passed", simulated=False, detail="Saved"),),
    )
    # Published with the expected result before the steps and no icons in v2.9.23.
    previous = "Auto Test revision 79be490d3d528160b628"
    assert report(run, "marker").revision == previous
    failed = run.results[0].model_copy(update={"status": "failed"})
    assert report(run.model_copy(update={"results": (failed,)}), "marker").revision != previous


def test_long_comment_keeps_each_case_and_questions_without_test_inputs() -> None:
    case = _case("存檔" * 590).model_copy(update={"test_data": "private account"})
    plan = _report(*([case] * 80)).model_copy(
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
        report=plan,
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
    assert "哪個角色可以審批？" not in text and "其餘內容請見 Lumon" in text
    assert "哪個角色可以審批？" in question_body(run)
    assert all(text.count(item.case_id) == 1 for item in run.results)
    assert text.count("❌ TC-") == 80
    adf = json.dumps(document(report(run, "marker"), {}, blocker_root=False), ensure_ascii=False)
    assert adf.count("❌ TC-") == 80 and adf.count("#AE2E24") == 81
    assert "private account" not in text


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
    monkeypatch.setattr("lumon.auto_test.jira.embed", AsyncMock())
    builds = _fixture_agent(monkeypatch, _report(_case("Save draft")))

    async def run() -> None:
        outcome = await service.poll(workspace_id)
        assert outcome.run_id is not None
        result = service.store(workspace_id).load(outcome.run_id)
        assert result.status == "blocked" and result.report is None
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
    monkeypatch.setattr("lumon.auto_test.jira.embed", AsyncMock())
    builds = _fixture_agent(monkeypatch, _report(_case("Save draft")))

    async def run() -> None:
        first = await service.poll(workspace_id)
        assert first.run_id is not None
        failed = service.store(workspace_id).load(first.run_id)
        assert failed.status == "blocked" and failed.jira.qa_claim_status == "pending"
        assert [entry.stage for entry in failed.stage_timings] == ["preflight", "claiming"]
        assert failed.stage_timings[-1].finished_at == failed.finished_at
        assert jira.status == "IN QA" and not builds
        jira.eligible = []
        assert (await service.poll(workspace_id, retest=first.run_id)).status == "idle"
        jira.eligible = [_KEY]
        retry = await service.poll(workspace_id, retest=first.run_id)
        assert retry.run_id is not None
        result = service.store(workspace_id).load(retry.run_id)
        assert result.status == "completed" and result.jira.qa_claim_status == "confirmed", (
            result.detail
        )
        assert result.results[0].status == "passed" and jira.transitions == ["qa", "done"]
        assert 'status = "IN QA"' in jira.queries[-1]
        timings = result.stage_timings
        assert [entry.stage for entry in timings] == [
            "preflight",
            "claiming",
            "preparing",
            "testing",
        ]
        assert timings[0].started_at == result.started_at
        assert timings[-1].finished_at == result.finished_at
        for current, following in zip(timings, timings[1:], strict=False):
            assert current.finished_at is not None
            assert current.started_at <= current.finished_at == following.started_at
        dashboard = DashboardService(registry=registry, state_root=registry.layout.root)
        path = f"/api/workspaces/{workspace_id}/auto-test/runs"
        with TestClient(create_app(dashboard)) as client:
            expected = result.model_dump(mode="json")["stage_timings"]
            assert client.get(path).json()["runs"][0]["stage_timings"] == expected
            assert client.get(f"{path}/{result.run_id}").json()["stage_timings"] == expected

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
    monkeypatch.setattr("lumon.auto_test.jira.embed", AsyncMock())
    builds = _fixture_agent(monkeypatch, _report(_case("Save draft")))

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
    _fixture_agent(monkeypatch, _report())

    monkeypatch.setattr(
        auto_test,
        "create_agent_runner",
        Mock(return_value=Mock(is_authenticated=Mock(return_value=False))),
    )

    async def run() -> None:
        outcome = await service.poll(workspace_id)
        assert outcome.run_id is not None
        result = service.store(workspace_id).load(outcome.run_id)
        assert result.status == "blocked" and result.jira.qa_claim_status == "none"
        assert jira.status == "Ready for Test" and not jira.transitions
        assert result.jira.comment_id == "102" and jira.comment_writes == ["reply:101"]
        assert "Install and sign in to Codex CLI." in jira.posts["102"]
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
    _fixture_agent(
        monkeypatch,
        _report().model_copy(update={"gaps": ("The QA fixture is unavailable.",)}),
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
    _fixture_agent(monkeypatch, _report())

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
    _fixture_agent(monkeypatch, _report())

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
    _fixture_agent(monkeypatch, _report())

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
    _fixture_agent(monkeypatch, _report())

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
    _fixture_agent(monkeypatch, _report())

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
    assert result.jira.status == "published" and result.jira.block_confirmed
    assert jira.status == "Block (migrated)" and jira.transitions == ["block"]
    assert jira.comment_writes == ["create"] and jira.parents["102"] is None
    assert not result.waiting_for_reply


@pytest.mark.parametrize("manual_only", [True, False])
def test_manual_checks_transition_to_block_without_waiting_for_reply(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    manual_only: bool,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    jira.status = "IN QA"
    service = _service(registry, workspace_id, jira)
    cases = () if manual_only else (_case("Save draft"),)
    results = (
        ()
        if manual_only
        else (CaseResult(case_id="TC-001", status="passed", simulated=False, detail="Saved"),)
    )
    criteria = [AcceptanceCriterion(id="AC-2", quote="Check inbox email receipt.")]
    if not manual_only:
        criteria.insert(0, AcceptanceCriterion(id="AC-1", quote=_REQUIREMENT))
    receipt = RunReceipt(
        run_id=uuid4(),
        workspace_id=workspace_id,
        jira_site=_JIRA,
        issue_key=_KEY,
        issue_title="Save draft",
        status="completed",
        report=AcceptanceReport(
            criteria=tuple(criteria),
            cases=cases,
            gaps=(),
            manual_checks=(
                ManualCheck(
                    ac_refs=("AC-2",),
                    action="Open the test inbox",
                    expected="Confirmation email arrived",
                ),
            ),
        ),
        results=results,
        jira=JiraReceipt(qa_claim_status="confirmed"),
    )
    service.store(workspace_id).save(receipt)
    saved = asyncio.run(service.retry_publication(workspace_id, receipt.run_id))
    assert saved.jira.status == "published"
    assert saved.jira.block_confirmed and not saved.jira.done_confirmed
    assert not saved.waiting_for_reply
    assert jira.status == "Block (migrated)" and jira.transitions == ["block"]
    assert (
        jira.comment_writes == ["create"]
        and "Open the test inbox → Confirmation email arrived" in jira.posts["100"]
    )


def _manual_draft() -> ManualCase:
    return ManualCase(
        case_id="MT-001",
        title="Save while offline",
        ac_refs=("AC-1",),
        primary_platform="web",
        target="Portal",
        environment="DEV",
        reason="A dedicated test device is needed",
        preconditions=("Sign in on the test device",),
        test_data=("An unpublished draft",),
        steps=(
            ManualStep(action="Disconnect the device and save", expected="Draft is retained"),
            ManualStep(action="Reconnect and retry", expected="One saved draft"),
        ),
    )


@pytest.mark.parametrize(
    ("language", "passed", "failed", "manual"),
    [
        ("en", "Passed", "Failed", "Manual checks"),
        ("zh-Hant", "通過", "失敗", "手動驗收"),
        ("zh-Hans", "通过", "失败", "手动验收"),
    ],
)
def test_jira_badges_only_color_the_summary_and_real_case_labels(
    language: Literal["en", "zh-Hant", "zh-Hans"], passed: str, failed: str, manual: str
) -> None:
    cases = _report(_case("Draft · Failed"), _case("Send"), _case("Mock"), _case("Review"))
    run = RunReceipt(
        run_id=uuid4(),
        workspace_id=uuid4(),
        jira_site=_JIRA,
        issue_key=_KEY,
        issue_title="Draft",
        status="completed",
        report=cases.model_copy(update={"manual_checks": (_manual_draft(),)}),
        results=(
            CaseResult(case_id="TC-001", status="passed", simulated=False, detail=""),
            CaseResult(case_id="TC-002", status="failed", simulated=False, detail=""),
            CaseResult(case_id="TC-003", status="failed", simulated=True, detail=""),
            CaseResult(case_id="TC-004", status="review", simulated=False, detail=""),
        ),
        summary=StorySummary(language=language, finding="Check results."),
    )
    rendered = report(run, "marker")
    markdown = rendered.markdown()
    body = document(rendered, {}, blocker_root=False)
    blocks = cast(list[dict[str, object]], body["content"])
    counts = cast(list[dict[str, object]], blocks[1]["content"])
    labels = [
        (f"✅ TC-001 · {passed}", "#216E4E"),
        (f"❌ TC-002 · {failed}", "#AE2E24"),
        (f"🟠 MT-001 · {manual}", "#A54800"),
    ]
    for prefix, color in labels:
        assert f"### {prefix} · " in markdown and markdown.count(prefix[0]) == 2
        marks = [{"type": "textColor", "attrs": {"color": color}}]
        assert [n["marks"] for n in counts if str(n["text"]).startswith(prefix[0])] == [marks]
        label = {"type": "text", "text": prefix, "marks": marks}
        assert any(
            row["type"] == "heading" and cast(list[object], row["content"])[0] == label
            for row in blocks
        )
    assert "❌ TC-003" not in markdown and "🟠 TC-004" not in markdown
    assert " · Web · Draft · Failed" in json.dumps(body, ensure_ascii=False)


@pytest.mark.parametrize("rich", [True, False])
def test_text_only_manual_comment_keeps_icons_without_republishing(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    rich: bool,
) -> None:
    registry, uid, _, _, _ = workspace
    jira = FakeJira()
    service = _service(registry, uid, jira)
    receipt = RunReceipt(
        run_id=uuid4(),
        workspace_id=uid,
        jira_site=_JIRA,
        issue_key=_KEY,
        issue_title="Save draft",
        status="completed",
        report=_report().model_copy(update={"manual_checks": (_manual_draft(),)}),
    )
    service.store(uid).save(receipt)
    original = jira.comments

    async def comments(key: str) -> list[dict[str, object]]:
        rows = await original(key)
        for row in rows:
            row.update(author={"accountId": "author"}, updated=row["created"])
            if isinstance(row["body"], str):
                row["body"] = {"type": "doc", "content": [{"type": "text", "text": row["body"]}]}
        return rows

    replace_comment = AsyncMock()
    token = Mock(return_value="fixture", side_effect=None if rich else jira_media.PreviewError())
    monkeypatch.setattr(jira, "comments", comments)
    monkeypatch.setattr(jira_media, "_identity", Mock(return_value="fixture@example.invalid"))
    monkeypatch.setattr(jira_media, "_preview_token", token)
    monkeypatch.setattr(jira_media, "replace_verified", replace_comment)
    for _ in range(2):
        saved = asyncio.run(service.retry_publication(uid, receipt.run_id))
        assert saved.jira.status == "published"
    assert jira.comment_writes == ["create"] and "🟠 MT-001 · Manual checks" in jira.posts["100"]
    token.assert_called_once()
    assert replace_comment.await_count == int(rich)
    if rich:
        assert replace_comment.await_args is not None
        body = json.dumps(replace_comment.await_args.args[3], ensure_ascii=False)
        assert body.count("#A54800") == 3 and "🟠 1 pending manual testing" in body


def test_old_manual_cases_keep_steps_without_retired_sections() -> None:
    draft = _manual_draft()
    legacy = {
        **draft.model_dump(),
        "evidence_required": ["Record the retry"],
        "cleanup": "Remove the draft",
    }
    restored = AcceptanceReport.model_validate(
        {**_report().model_dump(), "manual_checks": [legacy]}
    )
    assert restored.manual_checks == (draft,)
    assert "evidence_required" not in restored.model_dump_json()
    assert "cleanup" not in restored.model_dump_json()


@pytest.mark.parametrize("failure", ["rejected", "unconfirmed"])
def test_manual_report_and_questions_retry_independently(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    failure: Literal["rejected", "unconfirmed"],
) -> None:
    registry, uid, _, _, _ = workspace

    class PartialJira(FakeJira):
        async def _call(self, *arguments: str, timeout: float = 30) -> dict[str, object]:
            if arguments[:2] == ("comment", "create") and self.comment_writes == ["create"]:
                self.comment_failure = failure
            return await super()._call(*arguments, timeout=timeout)

    jira = PartialJira()
    jira.status = "IN QA"
    service = _service(registry, uid, jira)
    run = _blocked_attempt(uid).model_copy(
        update={
            "inquiry": JiraInquiry(questions=("Which role can publish?",)),
            "report": _report().model_copy(update={"manual_checks": (_manual_draft(),)}),
            "jira": JiraReceipt(qa_claim_status="confirmed"),
        }
    )
    service.store(uid).save(run)
    partial = asyncio.run(service.retry_publication(uid, run.run_id))
    assert partial.jira.status == "partial" and partial.jira.comment_id == "100"
    assert partial.jira.question_comment_id is None and not partial.waiting_for_reply
    assert "MT-001" in jira.posts["100"] and "Which role" not in jira.posts["100"]
    rich = str(document(report(partial, "marker"), {}, blocker_root=True))
    assert "Draft is retained" in rich and "One saved draft" in rich
    assert "Evidence to attach" not in rich and "After testing" not in rich
    assert "Which role" not in rich
    jira.replies = [
        {
            "parentId": "100",
            "id": "202",
            "created": "2026-10-12T11:00:00Z",
            "body": "Manual test passed",
        }
    ]
    assert asyncio.run(service.poll(uid)).status == "idle"
    if failure == "unconfirmed":
        # An accepted write can remain invisible for a while.
        question = jira.posts.pop("101")
        assert asyncio.run(service.retry_publication(uid, run.run_id)).jira.status == "partial"
        assert jira.comment_writes == ["create", "create"]
        jira.posts["101"] = question
    for _ in range(2):
        published = asyncio.run(service.retry_publication(uid, run.run_id))
        assert published.waiting_for_reply and published.jira.status == "published"
        assert published.jira.question_comment_id == "101" and published.jira.comment_id == "100"
    assert "Which role" in jira.posts["101"] and "MT-001" not in jira.posts["101"]
    assert jira.transitions == ["block"] and len(jira.posts) == 2
    assert asyncio.run(service.poll(uid)).status == "idle"
    dashboard = DashboardService(registry=registry, state_root=registry.layout.root)
    with TestClient(create_app(dashboard)) as client:
        path = f"/api/workspaces/{uid}/auto-test/runs"
        detail = client.get(f"{path}/{run.run_id}").json()
        assert client.get(path).json()["runs"][0]["manual_count"] == 1
        assert detail["counts"] == {} and detail["criteria"][0]["id"] == "AC-1"
        assert detail["manual_checks"] == [_manual_draft().model_dump(mode="json")]
        assert detail["pending_questions"] == ["Which role can publish?"]
        assert detail["jira"]["question_comment_id"] == "101"


def test_backend_record_artifact_skips_jira_upload_and_renders_inline_summary(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    jira.status = "IN QA"
    service = _service(registry, workspace_id, jira)
    store = service.store(workspace_id)
    run_id = uuid4()
    folder = store.directory(run_id) / "evidence"
    folder.mkdir(parents=True)
    record_file = folder / "TC-001-sync.json"
    record_bytes = json.dumps(
        {
            "environment": "DEV",
            "service": "order-service",
            "source": "api",
            "action": "Call POST /api/v1/orders/sync",
            "observed": "HTTP 200 returned synced=12.",
        }
    ).encode()
    record_file.write_bytes(record_bytes)
    artifact = Artifact(
        filename=record_file.name,
        kind="record",
        size=len(record_bytes),
        case_id="TC-001",
        platform="backend",
        target="order-service",
        step=1,
        attempt=1,
        purpose="acceptance",
        ac_refs=("AC-1",),
        simulated=False,
        sha256=sha256(record_bytes).hexdigest(),
        summary="[API · DEV · order-service] HTTP 200 returned synced=12.",
    )
    case = Case(
        title="Verify order sync endpoint",
        ac_refs=("AC-1",),
        primary_platform="backend",
        path="Happy",
        preconditions="DEV admin session ready.",
        steps=(Step(platform="backend", target="order-service", action="Call sync API"),),
        expected="HTTP 200 returned synced=12.",
    )
    receipt = RunReceipt(
        run_id=run_id,
        workspace_id=workspace_id,
        jira_site=_JIRA,
        issue_key=_KEY,
        issue_title="Order sync",
        status="completed",
        report=AcceptanceReport(
            criteria=(AcceptanceCriterion(id="AC-1", quote=_REQUIREMENT),),
            cases=(case,),
            gaps=(),
        ),
        results=(
            CaseResult(
                case_id="TC-001",
                status="passed",
                simulated=False,
                detail="Passed",
                observations=(
                    Observation(
                        platform="backend",
                        target="order-service",
                        expected="HTTP 200 returned synced=12.",
                        actual="HTTP 200 returned synced=12.",
                        matched=True,
                        visible=False,
                        video_seconds=None,
                        attempt=1,
                        recording=None,
                    ),
                ),
                artifacts=(artifact,),
            ),
        ),
        jira=JiraReceipt(qa_claim_status="confirmed"),
    )
    store.save(receipt)
    saved = asyncio.run(service.retry_publication(workspace_id, run_id))
    assert saved.jira.status == "published" and saved.jira.done_confirmed
    assert not jira.uploads
    assert "HTTP 200 returned synced=12." in jira.posts["100"]
    loaded, path = store.artifact(run_id, record_file.name)
    assert loaded.kind == "record" and path == record_file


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
        report=_report(_case("Save draft")),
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
        report=_report(_case("Save draft")),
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
        update={"report": _report(_case("Save"), _case("Read"))}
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
    _fixture_agent(monkeypatch, _report())

    async def run() -> None:
        outcome = await service.poll(workspace_id)
        assert outcome.run_id is not None
        result = service.store(workspace_id).load(outcome.run_id)
        assert result.jira.status == "published" and result.jira.comment_id == "102"
        assert jira.rich_bodies["101"] == original and jira.comment_writes == ["reply:101"]

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["rejected", "unconfirmed"])
def test_retry_jira_publication_reuses_the_comment_and_reconciles_uploads(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    failure: Literal["rejected", "unconfirmed"],
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    monkeypatch.setattr("lumon.auto_test.jira.embed", AsyncMock())
    jira.upload_failure = failure
    service = _service(registry, workspace_id, jira)
    _fixture_agent(monkeypatch, _report(_case("Save draft")))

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
    _fixture_agent(monkeypatch)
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
    external = client.put(
        prefix + "/settings", headers={"Origin": "https://example.net"}, json=body
    )
    assert external.status_code == 403
    updated = client.put(prefix + "/settings", json=body)
    assert updated.status_code == 200 and updated.json()["trigger_jql"] == _QA_JQL
    for internal in ("web", "ios", "model", "web_build_override"):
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
    assert client.get(f"/api/workspaces/{uuid4()}/auto-test/settings").status_code == 404
    assert client.get(prefix + "/runs").json() == {"runs": [], "poll": None, "starting": False}
    assert asyncio.run(auto_test.AutoTestService(registry).poll(workspace_id)).status == "disabled"


def test_legacy_qa_domains_load_from_disk_but_cannot_be_saved_again(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
) -> None:
    registry, workspace_id, _, _, _ = workspace
    dashboard = DashboardService(registry=registry, state_root=registry.layout.root)
    client = TestClient(create_app(dashboard))
    path = f"/api/workspaces/{workspace_id}/auto-test/settings"
    settings = _settings(enabled=False)
    saved = client.put(path, json=settings.model_dump(mode="json"))
    assert saved.status_code == 200
    retired = {
        "qa_origins": ["https://qa.example.test"],
        "qa_environments": {"uat": ["https://uat.example.test"]},
        "backends": [{"repository": "app", "version_url": "https://uat.example.test/version"}],
    }
    assert retired.keys().isdisjoint(saved.json())
    profile = dashboard.settings_store.path_for(workspace_id)
    config = tomllib.loads(profile.read_text())
    config["auto_test"].update(retired)
    legacy = tomli_w.dumps(config)
    profile.write_text(legacy)
    assert client.get(path).json() == saved.json()
    for field, value in retired.items():
        assert client.put(path, json={field: value}).status_code == 422
    assert profile.read_text() == legacy
    updated = client.put(path, json={"schedule_expression": "*/10 * * * *"})
    assert updated.json() == {**saved.json(), "schedule_expression": "*/10 * * * *"}
    assert retired.keys().isdisjoint(tomllib.loads(profile.read_text())["auto_test"])
    assert dashboard.settings_store.load(workspace_id).auto_test.ios == settings.ios


def test_dashboard_has_no_auto_test_mcp_settings(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    registry, workspace_id, _, _, _ = workspace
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
    saved = client.put(path, json={"platforms": platforms}, headers=headers)
    assert saved.status_code == 200
    assert saved.headers["cache-control"] == "no-store"
    assert saved.json()["platforms_version"] != first["platforms_version"]
    reloaded = client.get(path).json()["platforms"]
    assert reloaded == saved.json()["platforms"]
    assert reloaded[0]["environments"][0]["app_url"] == direct_url
    assert reloaded[1]["environments"][0]["build_command"] == ios_env["build_command"]
    assert reloaded[1]["environments"][0]["app_path"] == ios_env["app_path"]
    assert reloaded[1]["environments"][0]["bundle_id"] == ios_env["bundle_id"]
    assert client.put(path, json={"platforms": []}, headers=headers).is_error
    assert client.get(path).json() == saved.json()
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
    assert environment.app_url.split("?")[0].startswith(endpoint)


def test_startup_command_rejects_null_and_is_hidden_from_repr() -> None:
    with pytest.raises(ValidationError, match="invalid character"):
        PlatformEnvironment(name="QA", kind="test", startup_command="bad\0command")
    command_text = "private startup script"
    environment = PlatformEnvironment(name="QA", kind="test", startup_command=command_text)
    assert command_text not in repr(environment)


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
    _fixture_agent(monkeypatch, _report())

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
    _fixture_agent(monkeypatch, _report())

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


def test_dashboard_completes_blocked_card_once_without_altering_results(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    registry, uid, *_ = workspace
    jira = FakeJira()
    jira.status = jira.blocked_target
    jira.done_target = "Accepted"
    service = _service(registry, uid, jira)
    settings = service.settings_store.load(uid)
    service.settings_store.save(
        replace(
            settings, auto_test=settings.auto_test.model_copy(update={"done_status": "Accepted"})
        )
    )
    store = service.store(uid)
    failed = CaseResult(case_id="TC-001", status="failed", simulated=False, detail="Mismatch")
    run = _replied_attempt(uid, jira).model_copy(update={"results": (failed,)})
    store.save(run)
    monkeypatch.setattr(auto_test, "AutoTestService", Mock(return_value=service))
    path = f"/api/workspaces/{uid}/auto-test/runs"
    complete = f"{path}/{run.run_id}/complete"
    payload = {"done_status": "Accepted"}
    dashboard = DashboardService(registry=registry, state_root=registry.layout.root)
    with TestClient(create_app(dashboard)) as client:
        denied = client.post(complete, headers={"Origin": "https://example.net"}, json=payload)
        assert denied.status_code == 403
        assert client.post(complete, json={"done_status": "Done"}).status_code == 409
        with worker_lock(registry.layout.root, uid) as locked:
            assert locked and client.post(complete, json=payload).status_code == 409
        assert not jira.transitions
        assert client.post(complete, json=payload).status_code == 204
        assert client.post(complete, json=payload).status_code == 204
        summary = client.get(path, params={"group_by_issue": True}).json()["runs"][0]
        assert summary["jira"]["manually_completed_at"] and summary["jira"]["done_confirmed"]
        assert summary["counts"] == {"failed": 1} and summary["pending_questions"] == []
    saved = store.load(run.run_id)
    assert saved.model_copy(update={"jira": run.jira}) == run
    assert not saved.waiting_for_reply and not saved.acceptance_passed
    assert jira.status == "Accepted" and jira.transitions == ["done"]
    assert not jira.comment_writes and not jira.uploads
    jira.status = jira.blocked_target
    assert asyncio.run(service.poll(uid)).status == "idle"
    assert store.list() == (saved,)


def test_completion_rejects_ineligible_runs_and_unrelated_jira_status(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
) -> None:
    registry, uid, *_ = workspace
    jira = FakeJira()
    service = _service(registry, uid, jira)
    store = service.store(uid)
    stale = _blocked_attempt(uid)
    store.save(stale)
    run = _blocked_attempt(uid)
    for invalid in (
        run.model_copy(update={"pilot": True}),
        run.model_copy(update={"status": "running"}),
        run.model_copy(update={"workspace_id": uuid4()}),
        run.model_copy(update={"jira_site": "other.atlassian.net"}),
    ):
        store.save(invalid)
        with pytest.raises(PreflightError):
            asyncio.run(service.complete_card(uid, run.run_id, done_status="Done"))
    store.save(run)
    with pytest.raises(PreflightError, match="latest"):
        asyncio.run(service.complete_card(uid, stale.run_id, done_status="Done"))
    with pytest.raises(JiraError, match="must be in"):
        asyncio.run(service.complete_card(uid, run.run_id, done_status="Done"))
    assert not jira.transitions and store.load(run.run_id) == run


def test_manual_completion_reconciles_unconfirmed_transition_on_retry(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
) -> None:
    class UnconfirmedDone(FakeJira):
        async def _call(self, *arguments: str, timeout: float = 30) -> dict[str, object]:
            response = await super()._call(*arguments, timeout=timeout)
            if arguments == ("transition", "--id", _KEY, "--transition-id", "done"):
                raise JiraError("Unconfirmed write")
            return response

    registry, uid, *_ = workspace
    jira = UnconfirmedDone()
    jira.status = jira.qa_target
    service = _service(registry, uid, jira)
    store = service.store(uid)
    run = _blocked_attempt(uid)
    store.save(run)
    with pytest.raises(JiraError, match="Unconfirmed"):
        asyncio.run(service.complete_card(uid, run.run_id, done_status="Done"))
    assert store.load(run.run_id) == run
    asyncio.run(service.complete_card(uid, run.run_id, done_status="Done"))
    assert store.load(run.run_id).jira.manually_completed_at and jira.transitions == ["done"]


@pytest.mark.parametrize("permanent", [False, True])
def test_dashboard_removes_only_confirmed_card_and_permits_fresh_pilot(
    permanent: bool,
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
    archives = store.root.parent / "test-archive" / _KEY
    previous = archives / "previous"
    previous.mkdir(parents=True)
    saved = previous / "log.txt"
    saved.write_text("preserved")
    (evidence / "external").symlink_to(saved)
    method = "DELETE" if permanent else "POST"
    url = f"{path}/{original.run_id}" + ("" if permanent else "/reset")
    body = {"attempt_ids": [str(original.run_id), str(latest.run_id)]}
    with TestClient(create_app(dashboard)) as client:
        denied = client.request(method, url, headers={"Origin": "https://example.net"}, json=body)
        assert denied.status_code == 403
        stale = client.request(method, url, json={"attempt_ids": [str(original.run_id)]})
        assert stale.status_code == 409
        with worker_lock(registry.layout.root, workspace_id) as locked:
            assert locked
            assert client.request(method, url, json=body).status_code == 409
        assert len(store.list()) == 4
        assert client.request(method, url, json=body).status_code == 204
        history = client.get(path, params={"group_by_issue": True}).json()
        assert {item["run_id"] for item in history["runs"]} == {
            str(other.run_id),
            str(foreign.run_id),
        }
        assert history["poll"] is None
    assert saved.read_text() == "preserved"
    snapshots = set(archives.iterdir()) - {previous}
    if permanent:
        assert not snapshots
    else:
        (archive,) = snapshots
        assert (
            archive / str(original.run_id) / "evidence" / "screen.png"
        ).read_bytes() == b"fixture"
        assert (archive / str(latest.run_id) / "run.json").is_file()
        assert (archive / "poll.json").is_file()
    _fixture_agent(monkeypatch, _report())
    outcome = asyncio.run(service.poll(workspace_id, pilot_issue=_KEY))
    assert outcome.run_id and str(outcome.run_id) not in body["attempt_ids"]
    fresh = store.load(outcome.run_id)
    assert fresh.pilot and fresh.issue_key == _KEY and fresh.clarification_run_id is None


def test_delete_reports_incomplete_cleanup(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, uid, _, _, _ = workspace
    jira = FakeJira()
    service = _service(registry, uid, jira)
    store = service.store(uid)
    run = _blocked_attempt(uid)
    store.save(run)
    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", Mock(side_effect=OSError("fixture failure")))
        with pytest.raises(PreflightError, match="some local files could not be deleted"):
            service.reset_card(uid, run.run_id, (run.run_id,), permanent=True)
    assert not store.list()
    (snapshot,) = (store.root.parent / "test-archive" / _KEY).iterdir()
    assert (snapshot / str(run.run_id) / "run.json").is_file()
    assert not jira.queries and not jira.transitions and not jira.comment_writes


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

    assert "selected_account" not in sidecar.read_text()

    renamed_version = renamed.json()["platforms_version"]
    public_account["password"] = "fixture-replacement"
    rotated = client.put(
        path, json={"platforms": public_profiles}, headers={"If-Match": f'"{renamed_version}"'}
    )
    assert rotated.status_code == 200 and rotated.json()["platforms_version"] != renamed_version
    assert public_account["password"] not in rotated.text
    assert password not in sidecar.read_text()


@pytest.mark.parametrize("command_line", ["node scripts/android-dev.cjs --build-only", ""])
def test_android_profile_roundtrip_and_account_selection(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    command_line: str,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    client = TestClient(
        create_app(DashboardService(registry=registry, state_root=registry.layout.root))
    )
    path = f"/api/workspaces/{workspace_id}/auto-test/settings"
    first = client.get(path).json()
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
    saved = client.put(path, json={"platforms": [ios, android]}, headers=headers)
    assert saved.status_code == 200 and "fixture-password" not in saved.text
    assert client.get(path).json()["platforms"] == saved.json()["platforms"]
    settings = WorkspaceSettingsStore(registry.layout.root).load_test_platforms(workspace_id)
    assert settings.platforms is not None
    assert settings.platforms[1].environments[0].build_command == command_line
    config = AutoTestSettings(platforms=settings.platforms)
    assert "fixture-password" not in str(planner_platform_context(config))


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


@pytest.mark.parametrize(
    ("width", "height", "preview_width"),
    [(1440, 2380, 242), (1500, 950, 480), (320, 640, 200), (160, 90, 160)],
)
def test_jira_screenshot_preview_fits_without_resizing_original(
    width: int, height: int, preview_width: int
) -> None:
    image = jira_media.Media(str(uuid4()), width, height)
    block = image.block("TC-001", screenshot=True)
    assert block["attrs"] == {"layout": "center", "width": preview_width, "widthType": "pixel"}
    assert block["content"] == [
        {
            "type": "media",
            "attrs": {
                "type": "file",
                "id": image.identifier,
                "collection": "",
                "alt": "TC-001",
                "width": width,
                "height": height,
            },
        }
    ]


def test_jira_embeds_evidence_for_each_current_case(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry, workspace_id, _, _, _ = workspace
    jira = FakeJira()
    service = _service(registry, workspace_id, jira)
    store = service.store(workspace_id)
    run_id = uuid4()
    folder = store.directory(run_id) / "evidence"
    folder.mkdir(parents=True)

    def capture(case_id: str, step: int, diagnostic: bool = False) -> Artifact:
        path = folder / f"{case_id}-{step}.png"
        Image.new("RGB", (100 + step, 60)).save(path)
        return Artifact(
            filename=path.name,
            kind="screenshot",
            case_id=case_id,
            platform="web",
            step=step,
            attempt=1,
            purpose="diagnostic" if diagnostic else "acceptance",
            size=path.stat().st_size,
            sha256=sha256(path.read_bytes()).hexdigest(),
        )

    results: list[CaseResult] = []
    steps = [(1, 2), (1,), (1,), (2, 3, 4), (2,), (2, 3)]
    for i, group in enumerate([*steps, (1,)], 1):
        case_id = f"TC-{i:03d}"
        photos = [capture(case_id, step) for step in reversed(group)]
        if i == 6:
            photos.append(capture(case_id, 1, diagnostic=True))
        results.append(
            CaseResult(
                case_id=case_id,
                status="review" if i == 5 else "passed",
                simulated=False,
                superseded_by="TC-006" if i == 7 else None,
                detail="",
                artifacts=tuple(photos),
            )
        )
    store.save(
        RunReceipt(
            run_id=run_id,
            workspace_id=workspace_id,
            jira_site=_JIRA,
            issue_key=_KEY,
            issue_title="Save draft",
            status="completed",
            results=tuple(results),
            report=_report(*(_case(f"Draft {i}") for i in range(1, 8))),
            summary=StorySummary(language="en", finding="Check draft 5.", preview_case="TC-004"),
        )
    )
    embed = AsyncMock()
    monkeypatch.setattr("lumon.auto_test.jira.embed", embed)
    saved = asyncio.run(service.retry_publication(workspace_id, run_id))
    assert saved.jira.status == "published"
    order = [(i, step) for i, group in enumerate(steps, 1) for step in group]
    filenames = [f"TC-{i:03d}-{step}.png" for i, step in order]
    assert sorted(jira.uploads) == filenames
    sizes = {
        saved.jira.attachments[name]: (100 + step, 60)
        for name, (_, step) in zip(filenames, order, strict=True)
    }
    assert embed.await_args is not None and embed.await_args.args[5] == sizes
    media = {key: jira_media.Media(key, *size) for key, size in sizes.items()}
    body = jira_media.document(report(saved, "marker"), media, blocker_root=False)
    rich = json.dumps(body, ensure_ascii=False)
    assert rich.count("mediaSingle") == 10 and "TC-007" not in rich
    assert [caption for caption, _ in report(saved, "marker").links] == [
        f"Screenshot · TC-{i:03d} · Draft {i} · Web · Step {step}" for i, step in order
    ]


@pytest.mark.parametrize("scheduled", [False, True])
def test_jira_inline_preview_retries_on_the_same_reply(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    scheduled: bool,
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
            report=_report(_case("開啟問卷"), _case("顯示過期提示")),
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
    monkeypatch.delenv("JIRA_TOKEN", raising=False)
    monkeypatch.setattr(jira_media, "sys", Mock(platform="darwin"))
    lookup = Mock(return_value=subprocess.CompletedProcess([], 44, b""))
    monkeypatch.setattr(jira_media.subprocess, "run", lookup)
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
        assert kwargs["auth"] == ("fixture@example.invalid", "test-only")
        return client(base_url=str(kwargs["base_url"]), transport=httpx.MockTransport(respond))

    monkeypatch.setattr(jira_media.httpx, "AsyncClient", fake_client)
    missing = asyncio.run(service.retry_publication(workspace_id, run_id))
    assert missing.jira.status == "partial" and missing.jira.comment_id == "102"
    assert "API token" in missing.jira.detail and not writes
    assert lookup.call_args.args[0] == [
        "/usr/bin/security",
        "find-generic-password",
        "-s",
        f"com.lumon.jira-media.{_JIRA}",
        "-a",
        "fixture@example.invalid",
        "-w",
    ]
    if scheduled:
        lookup.return_value = subprocess.CompletedProcess([], 0, b"test-only\n")
    else:
        monkeypatch.setenv("JIRA_TOKEN", "test-only")
        lookup.side_effect = AssertionError("Shell credentials need no Keychain access")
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
    blocks = [node for node in json.loads(body)["content"] if node["type"] == "mediaSingle"]
    video, screenshot = blocks
    assert video["attrs"] == {"layout": "center"}
    assert screenshot["attrs"]["widthType"] == "pixel"
    assert screenshot["content"][0]["attrs"]["id"] == ids[1]
    assert "驗收受阻" in body and "阻塞 1 項" in body and "Mock 1 項" in body
    assert "private" not in body and "tableCell" not in body
    assert body.count("/attachment/content/") == 2
    assert "顯示過期提示" in body and "開啟問卷" in body
    assert "bulletList" in body and "Excel" not in body and "internal log" not in body
    assert all(f"https://{_JIRA}/rest/api/3/attachment/content/{i}" in body for i in (1, 2))
    ids[0] = str(uuid4())
    mismatch = asyncio.run(service.retry_publication(workspace_id, run_id))
    assert mismatch.jira.status == "partial" and len(writes) == 1
    assert "test-only" not in mismatch.jira.detail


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


@pytest.mark.parametrize(
    ("suffix", "preview"),
    [
        ("/app.apk", "/app.apk"),
        ("/app.zip?signature=fixture-token", "/app.zip"),
        ("/app.tar?signature=fixture-token", "/app.tar"),
        ("/app.tar.gz", "/app.tar.gz"),
        (
            "/repos/team/app/actions/workflows/android-dev.yml",
            "/repos/team/app/actions/workflows/android-dev.yml",
        ),
        ("/private/fixture-token/app.apk", "/…"),
    ],
)
def test_fetch_url_dashboard_roundtrip(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    suffix: str,
    preview: str,
) -> None:
    registry, uid, _, _, _ = workspace
    client = TestClient(
        create_app(DashboardService(registry=registry, state_root=registry.layout.root))
    )
    path = f"/api/workspaces/{uid}/auto-test/settings"
    url = "https://bot:fixture-token@files.example.test" + suffix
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
    for result in (saved, response):
        assert result.json()["fetch_url_previews"] == {
            "Mobile": {"QA": "https://files.example.test" + preview}
        }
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


def test_single_agent_cli_and_private_context(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    from pydantic import SecretStr

    from lumon.auto_test.config import LoginProfile, SavedLoginProfile
    from lumon.capabilities.catalog import CapabilityCatalog

    registry, uid, root, _, sha = workspace
    jira = FakeJira()
    service = _service(registry, uid, jira)
    secret = uuid4().hex + "中文"
    other = uuid4().hex
    encoded = base64.b64encode(secret.encode()).decode()
    env_encoded = base64.b64encode(other.encode()).decode()
    monkeypatch.setenv("LUMON_QA_SECOND", other)
    monkeypatch.setenv("LUMON_QA_USER", "author")
    env = PlatformEnvironment(
        name="DEV",
        kind="development",
        startup_command="npm run dev",
        app_url="http://localhost:5000",
        accounts=(
            SavedLoginProfile(username="tester@example.test", password=SecretStr(secret)),
            LoginProfile(username_variable="LUMON_QA_USER", password_variable="LUMON_QA_SECOND"),
        ),
    )
    profile = PlatformProfile(name="Portal", platform="web", repository="app", environments=(env,))
    store = service.settings_store
    store.save_test_platforms(uid, store.prepare_test_platforms_update(uid, (profile,)))
    catalog = CapabilityCatalog(root)
    for key, enabled in (("drafts", "true"), ("hidden-cap", "false")):
        catalog.create(
            f'---\nid = "{key}"\nname = "Draft tools"\nenabled = {enabled}\n'
            'brief = "Find a draft."\n---\n\n# Drafts\nPrivate full text.\n'
        )
    diagram = root / "lumon" / "flows" / "auto-test-case-generation.puml"
    diagram.parent.mkdir(exist_ok=True)
    diagram.write_text("@startuml\n' Private comment\nA -> B: Check draft $price\n@enduml\n")
    seen: list[UUID] = []
    prepared_paths: list[Path] = []
    secrets = (secret, encoded, other, env_encoded)

    async def execute(workspace: Path, prompt: str) -> AgentResult:
        run_id, inbox = _run_inputs(prompt)
        seen.append(run_id)
        assert sha not in prompt and "npm run dev" in prompt and "Check draft $price" in prompt
        assert "### 测试流程图" in prompt and "## 补充澄清重测" not in prompt
        assert "### 可用 Flows" not in prompt
        assert "- repository: app; branch: main" in prompt and "prepare-repo" in prompt
        assert "### 可用 Capabilities" in prompt and "id: drafts; name: Draft tools" in prompt
        assert "禁止向真实用户发送" in prompt and "manual_checks" in prompt
        assert "Offline" in prompt and "MT-001" in prompt
        assert "evidence_required" not in prompt and "`cleanup`" not in prompt
        assert "转阻塞待人工核验" in prompt
        assert "Web 截完整页面" in prompt and "iOS / Android 截设备整屏" in prompt
        assert "细红色空心矩形" in prompt and "保持画面原貌" in prompt
        assert "录制精简短片" in prompt and "--file flow.mp4" in prompt
        assert 'platform: "backend"' in prompt and "复用已配置平台" in prompt
        assert "lumon/capabilities/drafts.md" in prompt and "hidden-cap" not in prompt
        assert "Private comment" not in prompt and "Private full text" not in prompt
        assert secret not in prompt and other not in prompt and "tester@example.test" not in prompt
        assert encoded in prompt and env_encoded in prompt

        async def command(name: str, *args: str, body: bytes = b"", ok: bool = True) -> str:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "lumon",
                "auto-test",
                name,
                "--run-id",
                str(run_id),
                *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, err = await process.communicate(body)
            assert all(token.encode() not in out + err for token in secrets)
            assert (process.returncode == 0) == ok, (out, err)
            return out.decode()

        assert service.store(uid).load(run_id).revisions == ()
        prepared = json.loads(await command("prepare-repo", "--repo", "app"))
        assert prepared["repository"] == "app" and prepared["branch"] == "main"
        assert prepared["sha"] == sha
        prepared_path = Path(prepared["path"])
        assert prepared_path.is_dir()
        assert (prepared_path / "index.html").read_text() == "latest registered branch"
        prepared_paths.append(prepared_path)
        assert json.loads(await command("prepare-repo", "--repo", "app")) == prepared
        await command("prepare-repo", "--repo", "missing-repo", ok=False)

        await command(
            "progress", "--detail", "Checking " + " ".join(secrets), "--case-id", "TC-001"
        )
        assert service.store(uid).load(run_id).current_case_id == "TC-001"
        _save_screenshot(inbox / "proof.png")
        await command(
            "attach",
            "--file",
            "proof.png",
            "--target",
            "Portal",
            "--step",
            "1",
            "--attempt",
            "1",
            "--purpose",
            "acceptance",
            "--case-id",
            "TC-001",
            "--platform",
            "web",
            "--mode",
            "real",
            "--ac",
            "AC-1",
        )
        payload = _submission()
        payload["summary"] = {"language": "en", "finding": "Saved " + " ".join(secrets)}
        payload["cases"] = [
            dict(
                _case("Save").model_dump(),
                case_id="TC-001",
                mode="real",
                status="passed",
                actual=" ".join(secrets),
                test_data=encoded,
            )
        ]
        await command("submit", body=json.dumps(payload).encode())
        await command("progress", "--detail", "late", ok=False)
        return AgentResult(status="succeeded", final_text=encoded)

    factory = Mock(return_value=Mock(run=execute))
    monkeypatch.setattr(auto_test, "create_agent_runner", factory)
    monkeypatch.setattr("lumon.auto_test.jira.embed", AsyncMock())
    poll = asyncio.run(service.poll(uid))
    assert poll.run_id and seen == [poll.run_id] and factory.call_args.kwargs["ephemeral"]
    store = service.store(uid)
    run = store.load(poll.run_id)
    assert run.acceptance_passed and jira.transitions == ["qa", "done"]
    assert run.revisions[0].sha == sha and run.results[0].artifacts[0].sha256
    assert prepared_paths and not prepared_paths[0].exists()
    assert not (root / "repos" / "app" / "index.html").read_text().startswith("latest")
    assert "Checking" in store.log(run.run_id).read()
    saved_text = run.model_dump_json() + store.log(run.run_id).path.read_text() + str(jira.posts)
    assert all(token not in saved_text for token in secrets)
    assert asyncio.run(service.poll(uid)).status == "idle" and len(seen) == 1
    file, location = store.artifact(run.run_id, run.artifacts[0].filename)
    location.write_bytes(b"x" * file.size)
    with pytest.raises(PreflightError, match="changed"):
        store.artifact(run.run_id, file.filename)
    with pytest.raises(PreflightError, match="changed"):
        asyncio.run(service.retry_publication(uid, run.run_id))


def test_jira_retest_passes_natural_replies_and_history_to_one_agent(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    registry, uid, _, _, _ = workspace
    jira = FakeJira()
    service = _service(registry, uid, jira)
    prompts: list[str] = []

    async def execute(workspace: Path, prompt: str) -> AgentResult:
        prompts.append(prompt)
        run_id, _ = _run_inputs(prompt)
        payload = {
            "criteria": [{"id": "AC-1", "quote": _REQUIREMENT}],
            "manual_checks": [_manual_draft().model_dump(mode="json")],
            "cases": [],
            "gaps": ["Missing test data."],
            "summary": {"finding": "Blocked", "language": "en"},
            "questions": ["Which draft?", "Which role?"],
        }
        await asyncio.to_thread(send, run_id, Submit.model_validate({"report": payload}))
        return AgentResult(status="succeeded", final_text="Reported")

    monkeypatch.setattr(auto_test, "create_agent_runner", Mock(return_value=Mock(run=execute)))
    store = service.store(uid)
    first = asyncio.run(service.poll(uid))
    assert first.run_id and store.load(first.run_id).waiting_for_reply
    assert '"clarifications": []' in prompts[0] and "## 补充澄清重测" not in prompts[0]
    assert "Answer all" not in jira.posts["100"]
    assert "Which draft?" not in jira.posts["100"] and "Which draft?" in jira.posts["101"]
    assert jira.parents == {"100": None, "101": None}
    # Simulate a receipt from the numbered-answer workflow.
    path = store.directory(first.run_id) / "run.json"
    legacy = json.loads(path.read_text())
    legacy["inquiry"].pop("replies")
    legacy["inquiry"]["reminder_sent"] = True
    legacy["answers"] = [{"question": "Which site?", "quote": "Site A", "comment_id": "90"}]
    legacy["reply_round"] = 15
    path.write_text(json.dumps(legacy))
    reply: dict[str, object] = {
        "id": "201",
        "parentId": "101",
        "created": "2026-10-12T10:01:00Z",
        "body": "阻塞原因：请用草稿 12。\nhttps://example.test/view?private=hidden-query",
    }
    jira.replies.extend(
        [
            {**reply, "parentId": "100", "id": "200", "body": "Tester verified"},
            {**reply, "parentId": "99", "id": "202", "body": "Unrelated reply"},
            {**reply, "author": {"accountType": "bot"}, "id": "203", "body": "Bot reply"},
            {**reply, "created": "2026-10-12T09:59:00Z", "id": "204", "body": "Old reply"},
            {**reply, "parentId": None, "id": "205", "body": "Issue context"},
            {**reply, "id": "206", "body": "x" * 6001},
        ]
    )
    assert asyncio.run(service.poll(uid)).status == "idle"
    assert len(prompts) == 1 and jira.comment_writes == ["create", "create"]

    original = jira.posts["101"]
    jira.replies.append(reply)
    jira.posts["101"] = original.replace("Which draft?", "Which draft? Changed text.")
    assert asyncio.run(service.poll(uid)).status == "idle"
    jira.posts["101"] = original
    jira.parents["101"] = "100"
    assert asyncio.run(service.poll(uid)).status == "idle"
    jira.parents["101"] = None
    jira.posts["104"] = original
    assert asyncio.run(service.poll(uid)).status == "idle"
    del jira.posts["104"]
    jira.rich_bodies["101"] = {
        "type": "doc",
        "content": [
            {"type": "text", "text": line}
            for line in original.replace("**", "\n").splitlines()
            if line
        ],
    }
    second = asyncio.run(service.poll(uid))
    assert second.run_id and second.run_id != first.run_id
    run = store.load(second.run_id)
    assert run.answered_run_id == first.run_id and run.reply_round == 16
    assert run.status == "blocked" and run.waiting_for_reply
    jira.replies.append({**reply, "id": "208", "body": "Answer to an older question"})
    assert asyncio.run(service.poll(uid)).status == "idle"
    assert jira.comment_writes == ["create", "create", "reply:100", "create"]
    assert len(prompts) == 2 and "补充澄清重测" in prompts[1]
    assert _REQUIREMENT in prompts[1] and "Issue context" in prompts[1]
    for text in (
        "Tester verified",
        "Unrelated reply",
        "Bot reply",
        "Old reply",
        "hidden-query",
        "x" * 6001,
    ):
        assert text not in prompts[1] and text not in path.read_text()
    reviewed = store.load(first.run_id).inquiry
    assert reviewed and reviewed.reviewed_digest and reviewed.replies[0].comment_id == "201"
    assert "草稿 12" in reviewed.replies[0].body and "[REDACTED]" in reviewed.replies[0].body

    # The next read no longer includes the old replies. Their receipt supplies the history.
    jira.replies = [{**reply, "id": "207", "parentId": "103", "body": "Use the editor role."}]
    monkeypatch.setattr("lumon.auto_test.jira.embed", AsyncMock())
    retests = _fixture_agent(monkeypatch, _report(_case("Save draft")))
    third = asyncio.run(service.poll(uid))
    assert third.run_id and store.load(third.run_id).acceptance_passed
    assert len(retests) == 1 and jira.transitions == ["qa", "block", "qa", "block", "qa", "done"]
    card = json.loads(retests[0].split("### Jira 卡片\n\n```json\n")[1].split("\n```")[0])
    assert card["answers"] == legacy["answers"]
    assert card["clarifications"] == [
        {
            "questions": ["Which draft?", "Which role?"],
            "replies": [reviewed.replies[0].model_dump()],
        },
        {
            "questions": ["Which draft?", "Which role?"],
            "replies": [{"comment_id": "207", "body": "Use the editor role."}],
        },
    ]


def _replied_attempt(uid: UUID, jira: FakeJira, *, reviewed: bool = False) -> RunReceipt:
    run = _blocked_attempt(uid)
    jira.posts["100"] = f"Lumon Auto Test run {run.run_id}\nWhich draft?\nrevision"
    jira.replies = [
        {"id": "201", "parentId": "100", "created": "2026-10-12T10:01:00Z", "body": "Draft 12"}
    ]
    digest = sha256(json.dumps({"201": "Draft 12"}).encode()).hexdigest()
    inquiry = JiraInquiry(questions=("Which draft?",), reviewed_digest=digest if reviewed else "")
    receipt = JiraReceipt(
        qa_claim_status="confirmed",
        block_confirmed=True,
        comment_id="100",
        comment_revision="revision",
    )
    return run.model_copy(update={"inquiry": inquiry, "jira": receipt})


@pytest.mark.parametrize("separate_thread", [True, False])
def test_jira_reply_survives_two_failed_logins_without_an_extra_attempt(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    separate_thread: bool,
) -> None:
    registry, uid, _, _, _ = workspace
    jira = FakeJira()
    service = _service(registry, uid, jira)
    store = service.store(uid)
    source = _replied_attempt(uid, jira)
    if separate_thread:
        source = source.model_copy(
            update={"jira": JiraReceipt(qa_claim_status="confirmed", block_confirmed=True)}
        )
        jira.posts.clear()
        store.save(source)
        source = asyncio.run(service.retry_publication(uid, source.run_id))
        assert source.jira.question_comment_id == "101"
        assert "Which draft?" not in jira.posts["100"]
        jira.replies[0]["parentId"] = source.jira.question_comment_id
        jira.comment_writes.clear()
    store.save(source)
    jira.status = jira.blocked_target
    monkeypatch.setattr("lumon.auto_test.jira.embed", AsyncMock())
    prompts = _fixture_agent(monkeypatch, _report(_case("Save draft")))
    runner = cast(Mock, auto_test.create_agent_runner).return_value
    runner.is_authenticated.side_effect = [False, False, True]

    for _ in range(2):
        poll = asyncio.run(service.poll(uid))
        assert poll.status == "failed" and "sign in" in poll.detail
        assert store.list() == (source,)
        assert not prompts and not jira.transitions and not jira.comment_writes

    resumed = asyncio.run(service.poll(uid))
    assert resumed.run_id and resumed.status == "ran"
    child = store.load(resumed.run_id)
    assert child.answered_run_id == source.run_id and child.reply_round == 1
    assert child.acceptance_passed
    assert asyncio.run(service.poll(uid)).status == "idle"
    assert len(prompts) == 1 and "Draft 12" in prompts[0]
    assert jira.transitions == ["qa", "done"] and len(store.list()) == 2
    assert runner.is_authenticated.call_count == 3


def test_jira_retest_rechecks_the_answer_after_login(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    registry, uid, _, _, _ = workspace
    jira = FakeJira()
    service = _service(registry, uid, jira)
    store = service.store(uid)
    source = _replied_attempt(uid, jira)
    store.save(source)
    jira.status = jira.blocked_target
    prompts = _fixture_agent(monkeypatch)

    def authenticate() -> bool:
        jira.replies[0]["body"] = "Use draft 14 instead."
        return True

    runner = cast(Mock, auto_test.create_agent_runner).return_value
    runner.is_authenticated.side_effect = authenticate
    assert asyncio.run(service.poll(uid)).status == "idle"
    assert not prompts and not jira.transitions and store.list() == (source,)
    assert asyncio.run(service.poll(uid)).status == "ran"
    assert len(prompts) == 1 and "Use draft 14 instead." in prompts[0]
    assert "Draft 12" not in prompts[0]


@pytest.mark.parametrize("failure", ["rejected", "unconfirmed", "readback", "not_applied"])
def test_jira_retest_reconciles_claim_without_replaying_a_transition(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    registry, uid, _, _, _ = workspace

    class ClaimJira(FakeJira):
        async def _call(self, *arguments: str, timeout: float = 30) -> dict[str, object]:
            if (
                failure == "not_applied"
                and not self.transitions
                and arguments == ("transition", "--id", _KEY, "--transition-id", "qa")
            ):
                self.transitions.append("timeout")
                raise JiraError("Connection lost before the transition reached Jira.")
            return await super()._call(*arguments, timeout=timeout)

        async def issue_status(self, key: str) -> str:
            if failure == "readback" and self.status == self.qa_target and self.deny_read:
                self.deny_read = False
                raise JiraError("Read denied after successful write.", rejected=True)
            return await super().issue_status(key)

    jira = ClaimJira()
    jira.deny_read = True
    service = _service(registry, uid, jira)
    store = service.store(uid)
    source = _replied_attempt(uid, jira)
    store.save(source)
    jira.status = jira.blocked_target
    if failure in ("rejected", "unconfirmed"):
        jira.transition_failure = failure
    monkeypatch.setattr("lumon.auto_test.jira.embed", AsyncMock())
    prompts = _fixture_agent(monkeypatch, _report(_case("Save draft")))

    assert asyncio.run(service.poll(uid)).status == "failed"
    saved = store.load(source.run_id)
    assert saved.inquiry == source.inquiry and len(store.list()) == 1
    assert not prompts and not jira.comment_writes and len(jira.transitions) == 1
    pending = saved.retest_claim
    if failure == "rejected":
        assert pending is None
        # Another worker owns a subsequent QA transition after a definitive rejection.
        jira.status = jira.qa_target
        assert asyncio.run(service.poll(uid)).status == "idle"
        jira.status = jira.blocked_target
    elif failure == "not_applied":
        assert pending and jira.status == jira.blocked_target
        store.directory(pending.run_id).mkdir()
    else:
        assert pending and jira.status == jira.qa_target
        jira.eligible = []
        assert asyncio.run(service.poll(uid)).status == "idle"
        jira.eligible = [_KEY]
        jira.replies[0]["body"] = "Different answer"
        assert asyncio.run(service.poll(uid)).status == "idle"
        jira.replies[0]["body"] = "Draft 12"
    assert not prompts and len(jira.transitions) == 1
    jira.transition_failure = None
    restarted = auto_test.AutoTestService(registry, jira=lambda site: jira)
    resumed = asyncio.run(restarted.poll(uid))
    assert resumed.run_id and (not pending or resumed.run_id == pending.run_id)
    child = store.load(resumed.run_id)
    assert child.acceptance_passed and child.reply_round == 1
    before_retry = {"not_applied": ["timeout"], "rejected": ["qa"]}
    assert jira.transitions == [*before_retry.get(failure, []), "qa", "done"]
    saved = store.load(source.run_id)
    assert saved.retest_claim and saved.retest_claim.run_id == resumed.run_id
    assert saved.inquiry and saved.inquiry.reviewed_digest == saved.retest_claim.digest
    assert not pending or saved.inquiry.reviewed_digest == pending.digest
    assert asyncio.run(restarted.poll(uid)).status == "idle"
    assert len(prompts) == 1 and len(store.list()) == 2


@pytest.mark.parametrize("interruption", ["before_child", "before_answers", "before_execution"])
def test_jira_retest_recovers_a_claim_interrupted_before_execution(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    interruption: str,
) -> None:
    registry, uid, _, _, _ = workspace
    jira = FakeJira()
    service = _service(registry, uid, jira)
    store = service.store(uid)
    source = _replied_attempt(uid, jira)
    store.save(source)
    jira.status = jira.blocked_target
    monkeypatch.setattr("lumon.auto_test.jira.embed", AsyncMock())
    prompts = _fixture_agent(monkeypatch, _report(_case("Save draft")))
    original = auto_test.RunStore.save
    claimed_ids: list[UUID] = []

    def save(target: auto_test.RunStore, run: RunReceipt) -> None:
        if run.phase == "preparing":
            claimed_ids.append(run.run_id)
            if interruption == "before_child":
                raise asyncio.CancelledError
        if run.inquiry and run.inquiry.reviewed_digest:
            if interruption == "before_answers":
                raise asyncio.CancelledError
            original(target, run)
            raise asyncio.CancelledError
        original(target, run)

    with monkeypatch.context() as patch:
        patch.setattr(auto_test.RunStore, "save", save)
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(service.poll(uid))
    assert jira.transitions == ["qa"] and not prompts and not jira.comment_writes
    restarted = auto_test.AutoTestService(registry, jira=lambda site: jira)
    restarted.history(uid)
    poll = asyncio.run(restarted.poll(uid))
    assert poll.run_id and claimed_ids == [poll.run_id]
    assert store.load(poll.run_id).acceptance_passed
    assert len(store.list()) == 2 and jira.transitions == ["qa", "done"]
    assert len(prompts) == 1 and "Draft 12" in prompts[0]


def test_jira_retest_never_replays_an_interrupted_agent(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    registry, uid, _, _, _ = workspace
    jira = FakeJira()
    service = _service(registry, uid, jira)
    store = service.store(uid)
    source = _replied_attempt(uid, jira)
    store.save(source)
    jira.status = jira.blocked_target
    runner = Mock(run=AsyncMock(side_effect=asyncio.CancelledError))
    monkeypatch.setattr(auto_test, "create_agent_runner", Mock(return_value=runner))

    poll = asyncio.run(service.poll(uid))
    assert poll.run_id and store.load(poll.run_id).status == "interrupted"
    assert asyncio.run(service.poll(uid)).status == "idle"
    assert len(store.list()) == 2 and jira.transitions == ["qa"]
    runner.run.assert_awaited_once()


@pytest.mark.parametrize("history", ["login", "later", "testing", "unverified"])
def test_jira_retest_recovers_only_a_proven_legacy_login_failure(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    history: str,
) -> None:
    registry, uid, _, _, _ = workspace
    jira = FakeJira()
    service = _service(registry, uid, jira)
    store = service.store(uid)
    source = _replied_attempt(uid, jira, reviewed=True)
    assert source.inquiry
    saved_body = "Draft 12" if history != "unverified" else "Wrong snapshot"
    source = source.model_copy(
        update={
            "inquiry": source.inquiry.model_copy(
                update={"replies": (JiraReply(comment_id="201", body=saved_body),)}
            )
        }
    )
    store.save(source)
    stage = "testing" if history == "testing" else "preflight"
    attempt = _blocked_attempt(uid).model_copy(
        update={
            "answered_run_id": source.run_id,
            "reply_round": 1,
            "detail": "Install and sign in to Codex CLI.",
            "stage_timings": (StageTiming(stage=stage, started_at=datetime.now(UTC)),),
            "jira": JiraReceipt(status="published", comment_id="101", comment_revision="old"),
        }
    )
    store.save(attempt)
    if history == "later":
        store.save(_blocked_attempt(uid))
    jira.status = jira.blocked_target
    monkeypatch.setattr("lumon.auto_test.jira.embed", AsyncMock())
    prompts = _fixture_agent(monkeypatch, _report(_case("Save draft")))
    result = asyncio.run(service.poll(uid))
    if history != "login":
        assert result.status == "idle" and not prompts and not jira.transitions
        return
    assert result.run_id and result.run_id != attempt.run_id
    child = store.load(result.run_id)
    assert child.answered_run_id == source.run_id and child.reply_round == 1
    assert store.load(attempt.run_id) == attempt
    assert asyncio.run(service.poll(uid)).status == "idle"
    assert len(prompts) == 1 and "Draft 12" in prompts[0] and child.acceptance_passed


@pytest.mark.parametrize("change", ["status", "returned", "jql", "reply", "reviewed"])
def test_jira_retest_defers_changed_or_reviewed_replies(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    registry, uid, _, _, _ = workspace

    class ChangingJira(FakeJira):
        async def _call(self, *arguments: str, timeout: float = 30) -> dict[str, object]:
            if arguments == ("get", _KEY, "--full"):
                if change == "status":
                    self.status = "Done"
                elif change == "returned":
                    self.status = "Ready for Test"
                elif change == "jql":
                    self.eligible = []
                elif change == "reply":
                    self.replies[0]["body"] = "Use draft 14 instead."
            return await super()._call(*arguments, timeout=timeout)

    jira = ChangingJira()
    service = _service(registry, uid, jira)
    prompts = _fixture_agent(monkeypatch)
    run = _replied_attempt(uid, jira, reviewed=change == "reviewed")
    jira.status = jira.blocked_target
    store = service.store(uid)
    store.save(run)
    assert asyncio.run(service.poll(uid)).status == "idle"
    assert not prompts and not jira.transitions and not jira.comment_writes
    assert store.load(run.run_id).inquiry == run.inquiry
    assert any("AND key = " in query for query in jira.queries) == (change != "reviewed")


@pytest.mark.parametrize(
    ("jql", "ignored"),
    [
        (_QA_JQL, "In Progress"),
        ("project = QADEMO", "IN QA"),
        ("project = QADEMO", "Done"),
    ],
)
def test_jira_retest_picks_up_replied_card_moved_back_to_trigger_status(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    jql: str,
    ignored: str,
) -> None:
    registry, uid, _, _, _ = workspace
    jira = FakeJira()
    service = _service(registry, uid, jira)
    profile = service.settings_store.load(uid)
    settings = profile.auto_test.model_copy(update={"trigger_jql": jql})
    service.settings_store.save(replace(profile, auto_test=settings))
    monkeypatch.setattr("lumon.auto_test.jira.embed", AsyncMock())
    prompts = _fixture_agent(monkeypatch, _report(_case("Save draft")))
    run = _replied_attempt(uid, jira)
    store = service.store(uid)
    store.save(run)

    jira.status = ignored
    assert asyncio.run(service.poll(uid)).status == "idle"
    assert not prompts and not jira.transitions and not jira.comment_writes
    assert store.load(run.run_id).inquiry == run.inquiry

    jira.status = "Ready for Test"
    retest = asyncio.run(service.poll(uid))
    assert retest.run_id and retest.run_id != run.run_id
    retest_run = store.load(retest.run_id)
    assert retest_run.answered_run_id == run.run_id
    assert retest_run.acceptance_passed and jira.transitions == ["qa", "done"]
    assert len(prompts) == 1 and "Draft 12" in prompts[0]


@pytest.mark.parametrize("outcome", ["stop", "no-report", "failure", "exception"])
def test_agent_without_a_valid_finish_never_closes(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    registry, uid, _, _, _ = workspace
    jira = FakeJira()
    service = _service(registry, uid, jira)

    async def execute(workspace: Path, prompt: str) -> AgentResult:
        run_id, _ = _run_inputs(prompt)
        active = service.store(uid).load(run_id)
        assert active.stage_timings[-1].stage == "testing"
        assert active.stage_timings[-1].finished_at is None
        if outcome == "stop":
            service.store(uid).stop(run_id)
            await asyncio.Event().wait()
        if outcome == "exception":
            raise RuntimeError(prompt)
        if outcome == "failure":
            return AgentResult(status="failed", failure_diagnostic=prompt)
        return AgentResult(status="succeeded", final_text="Passed")

    monkeypatch.setattr(auto_test, "create_agent_runner", Mock(return_value=Mock(run=execute)))
    poll = asyncio.run(service.poll(uid))
    assert poll.run_id
    run = service.store(uid).load(poll.run_id)
    assert run.status == ("stopped" if outcome == "stop" else "blocked")
    assert run.stage_timings[-1].finished_at == run.finished_at is not None
    assert "done" not in jira.transitions and "### 仓库" not in run.model_dump_json()
    if outcome == "stop":
        assert not jira.posts


@pytest.mark.parametrize(
    "url",
    ["http://example.test/file", 'https://host/a"', "https://host/a\nnext", "file:///tmp/app.apk"],
)
def test_validate_fetch_url(url: str) -> None:
    from pydantic import SecretStr

    with pytest.raises(ValidationError):
        PlatformEnvironment(name="DEV", kind="development", fetch_url=SecretStr(url))


@pytest.mark.parametrize("platform", ["web", "ios", "android"])
def test_agent_prepares_selected_platform_and_submits_evidence(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    platform: Platform,
) -> None:
    from pydantic import SecretStr

    registry, uid, _, _, _ = workspace
    service = _service(registry, uid, FakeJira())
    token = uuid4().hex
    url = f"https://user:{token}@example.test/build.apk?key={token}"
    dev = PlatformEnvironment(name="DEV", kind="development")
    ios = dev.model_copy(update={"build_command": "yarn build:ios"})
    android = dev.model_copy(
        update={"fetch_url": SecretStr(url), "build_command": "yarn build:android"}
    )
    uat = PlatformEnvironment(name="UAT", kind="uat")
    profiles = (
        PlatformProfile(name="Portal", platform="web", repository="app", environments=(dev,)),
        PlatformProfile(name="Mobile", platform="ios", repository="app", environments=(ios,)),
        PlatformProfile(
            name="Android", platform="android", repository="app", environments=(android, uat)
        ),
    )
    settings = service.settings_store
    settings.save_test_platforms(uid, settings.prepare_test_platforms_update(uid, profiles))
    monkeypatch.setattr("lumon.auto_test.jira.embed", AsyncMock())
    files: list[Path] = []

    async def execute(workspace: Path, prompt: str) -> AgentResult:
        run_id, inbox = _run_inputs(prompt)
        assert token not in prompt and "example.test/build.apk" not in prompt
        assert "QA 环境域名" not in prompt and "${origins}" not in prompt
        targets = json.loads(prompt.split("### 测试平台")[1].split("```json")[1].split("```")[0])
        assert [target["kind"] for target in targets] == ["development"] * 3 + ["uat"]
        assert targets[1]["build_command"] == "yarn build:ios"
        assert "fetch_url_file" not in targets[1]
        assert targets[2]["build_command"] == "yarn build:android"
        assert "fetch_url_file" not in targets[3] and not targets[3]["build_command"]
        assert "同一笔业务记录" in prompt and "独立取证" in prompt
        assert "自行安装依赖" in prompt and "独立临时目录" in prompt
        assert "自主恢复" in prompt and "AC1" in prompt
        assert "### 测试流程图" not in prompt and "## 补充澄清重测" not in prompt
        assert "### 可用 Flows" not in prompt and "### 可用 Capabilities" not in prompt
        assert "后端与 API 验收" in prompt and "复用已配置平台" in prompt
        assert "项目技术栈" in prompt and "自主选择或组合测试方式" in prompt
        assert "优先复用" in prompt and "无需逐项执行" in prompt
        assert "Jest Component Test" in prompt and "React Native Testing Library" in prompt
        assert "单元测试" not in prompt and "unit test" not in prompt.lower()
        assert "不能仅凭组件测试判定通过" in prompt
        assert "同一业务 ID" in prompt and "轮询结果，不重复提交" in prompt
        assert "现场已可用工具" in prompt and "无需为换工具额外安装框架或重新编译" in prompt
        assert "Computer Use" in prompt
        reference = Path(targets[2]["fetch_url_file"])
        files.append(reference)
        assert reference.parent != inbox and reference.stat().st_mode & 0o077 == 0
        if platform == "android":
            assert reference.read_text() == url
            progress = Progress(case_id="TC-001", detail=f"Android download {url}")
            await asyncio.to_thread(send, run_id, progress)
        _save_screenshot(inbox / "test.png")
        proof = Attachment(
            file="test.png", case_id="TC-001", ac=("AC-1",), platform=platform, mode="real"
        )
        await asyncio.to_thread(send, run_id, proof)
        await asyncio.to_thread(
            send, run_id, Submit.model_validate({"report": _submission(platform)})
        )
        return AgentResult(status="succeeded", final_text="Done")

    monkeypatch.setattr(auto_test, "create_agent_runner", Mock(return_value=Mock(run=execute)))
    poll = asyncio.run(service.poll(uid))
    assert poll.run_id
    store = service.store(uid)
    run = store.load(poll.run_id)
    assert run.acceptance_passed and not run.builds, run.detail
    assert len(files) == 1 and not files[0].exists()
    assert token not in run.model_dump_json()
    if platform == "android":
        log = store.log(run.run_id).read()
        assert "[TC-001] Android download" in log and token not in log


def test_mobile_setup_block_does_not_discard_independent_web_evidence(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    registry, uid, _, _, _ = workspace
    jira = FakeJira()
    service = _service(registry, uid, jira)
    dev = PlatformEnvironment(name="DEV", kind="development")
    profiles = (
        PlatformProfile(name="App", platform="android", repository="app", environments=(dev,)),
        PlatformProfile(name="Portal", platform="web", repository="app", environments=(dev,)),
    )
    settings = service.settings_store
    settings.save_test_platforms(uid, settings.prepare_test_platforms_update(uid, profiles))
    monkeypatch.setattr("lumon.auto_test.jira.embed", AsyncMock())

    async def execute(workspace: Path, prompt: str) -> AgentResult:
        run_id, inbox = _run_inputs(prompt)
        reason = "Android step 1: no compatible device after checking installed emulators."
        await asyncio.to_thread(send, run_id, Progress(case_id="TC-001", detail=reason))
        _save_screenshot(inbox / "web.png")
        proof = Attachment(
            file="web.png", case_id="TC-002", ac=("AC-1",), platform="web", mode="real"
        )
        await asyncio.to_thread(send, run_id, proof)
        report = _submission()
        report["cases"] = [
            dict(
                _case("App draft", "android").model_dump(mode="json"),
                case_id="TC-001",
                mode="real",
                status="blocked",
                actual=reason,
            ),
            dict(
                _case("Web draft").model_dump(mode="json"),
                case_id="TC-002",
                mode="real",
                status="passed",
                actual="Draft visible",
            ),
        ]
        report["summary"] = {"language": "en", "finding": "Web passed. Android blocked."}
        await asyncio.to_thread(send, run_id, Submit.model_validate({"report": report}))
        return AgentResult(status="succeeded", final_text="Done")

    runner = Mock(run=AsyncMock(side_effect=execute))
    monkeypatch.setattr(auto_test, "create_agent_runner", Mock(return_value=runner))
    poll = asyncio.run(service.poll(uid))
    assert poll.run_id
    run = service.store(uid).load(poll.run_id)
    runner.run.assert_awaited_once()
    assert [item.status for item in run.results] == ["blocked", "passed"], run.detail
    assert run.has_blockers and not run.acceptance_passed and "done" not in jira.transitions
    assert "no compatible device" in run.results[0].detail
    assert run.results[1].artifacts[0].platform == "web"


def test_legacy_web_settings_provide_the_build_and_login_in_one_request(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from lumon.auto_test.config import TargetSetup, WebTarget

    registry, uid, _, _, _ = workspace
    service = _service(registry, uid, FakeJira())
    secret = uuid4().hex
    monkeypatch.setenv("LUMON_QA_PASSWORD", secret)
    web = WebTarget(
        repository="app",
        environment="test",
        output="dist",
        build=(("npm", "run", "compile"),),
        setup=(
            TargetSetup(action="fill", selector="#pw", environment_variable="LUMON_QA_PASSWORD"),
        ),
    )
    store = service.settings_store
    settings = store.load(uid)
    store.save(
        replace(
            settings,
            auto_test=settings.auto_test.model_copy(
                update={"platforms": None, "web": web, "ios": None}
            ),
        )
    )
    prompts = _fixture_agent(monkeypatch)
    assert asyncio.run(service.poll(uid)).run_id
    assert len(prompts) == 1 and "compile" in prompts[0] and "#pw" in prompts[0]
    assert secret not in prompts[0] and base64.b64encode(secret.encode()).decode() in prompts[0]


def test_render_registered_repositories_strips_credentials_and_handles_ssh() -> None:
    from lumon.auto_test.prompts import render_registered_repositories

    records = (
        RepositoryRecord(
            name="api",
            url="https://user:super-secret@github.com/acme/api.git",
            path="repos/api",
            branch="dev",
            mcp_server="github",
        ),
        RepositoryRecord(
            name="mobile",
            url="git@github.com:acme/mobile-app.git",
            path="repos/mobile",
            branch="main",
        ),
        RepositoryRecord(
            name="local",
            url="file:///tmp/private/local-repo",
            path="repos/local",
            branch="main",
        ),
    )
    rendered = render_registered_repositories(records, lambda text: text)
    assert "- repository: api; branch: dev; mcp: github; remote: acme/api" in rendered
    assert "- repository: mobile; branch: main; remote: acme/mobile-app" in rendered
    assert "- repository: local; branch: main" in rendered
    assert "super-secret" not in rendered and "/tmp/private" not in rendered
    assert render_registered_repositories((), lambda text: text) == "(当前无已登记仓库)"

    grouped_records = (
        RepositoryRecord(
            name="api",
            url="https://github.com/acme/api.git",
            path="repos/api",
            branch="master",
            mcp_server="gh-mcp",
        ),
        RepositoryRecord(
            name="web",
            url="git@github.com:acme/web.git",
            path="repos/web",
            branch="master",
            mcp_server="gh-mcp",
        ),
        RepositoryRecord(
            name="ops",
            url="https://github.com/acme/ops.git",
            path="repos/ops",
            branch="main",
            mcp_server="gh-mcp",
        ),
    )
    grouped = render_registered_repositories(grouped_records, lambda text: text)
    assert grouped == (
        "(shared MCP: gh-mcp; org: acme)\n- branch master: api, web\n- branch main: ops"
    )


def test_auto_test_prompt_filters_planning_flows_and_keeps_custom_flows(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from lumon.flows.catalog import FlowCatalog

    registry, uid, root, _, _ = workspace
    flows = FlowCatalog(root)
    flows.create(
        '---\nid = "lumon-story-planning"\nname = "Story Planning"\nenabled = true\n'
        'brief = "Draft story."\n---\n\n# Story\n'
    )
    flows.create(
        '---\nid = "test-case-generation"\nname = "Test Cases"\nenabled = true\n'
        'brief = "Generate cases."\n---\n\n# Cases\n'
    )
    service = _service(registry, uid, FakeJira())
    prompts = _fixture_agent(monkeypatch)
    assert asyncio.run(service.poll(uid)).run_id
    assert len(prompts) == 1
    assert "### 可用 Flows" in prompts[0]
    assert "id: test-case-generation" in prompts[0]
    assert "lumon-story-planning" not in prompts[0]
    assert "### 测试流程图" not in prompts[0]
    assert "\n\n\n" not in prompts[0]


def test_on_demand_prepare_repo_skips_unrelated_and_detects_tampering(
    workspace: tuple[WorkspaceRegistry, UUID, Path, Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from lumon.workspace.config import load_workspace_config

    registry, uid, root, _, _ = workspace
    config_path = root / "lumon" / "workspace.toml"
    existing = load_workspace_config(config_path)
    broken = RepositoryRecord(
        name="broken",
        url=(root / "does-not-exist.git").as_uri(),
        path="repos/broken",
        branch="main",
    )
    WorkspaceConfig(existing.name, (*existing.repositories, broken)).write(config_path)

    jira = FakeJira()
    service = _service(registry, uid, jira)
    monkeypatch.setattr("lumon.auto_test.jira.embed", AsyncMock())

    backend_proof = json.dumps(
        {
            "environment": "DEV",
            "service": "draft-api",
            "source": "api",
            "action": "Call GET /api/drafts with DEV session",
            "observed": "Returned HTTP 200 with draft id 12.",
        }
    )

    def _backend_report() -> dict[str, object]:
        payload = _submission()
        payload["cases"] = [
            {
                "case_id": "TC-001",
                "ac_refs": ["AC-1"],
                "title": "Query drafts API in DEV and verify expected draft record",
                "path": "Happy",
                "primary_platform": "backend",
                "preconditions": "Valid DEV admin session; draft-api healthy.",
                "steps": [
                    {
                        "platform": "backend",
                        "target": "draft-api",
                        "action": "Call GET /api/drafts and verify response payload.",
                    }
                ],
                "expected": "API returns HTTP 200 with draft id 12.",
                "actual": "API returned HTTP 200 with draft id 12.",
                "mode": "real",
                "status": "passed",
            }
        ]
        return payload

    async def execute_without_repo(workspace_root: Path, prompt: str) -> AgentResult:
        del workspace_root
        run_id, inbox = _run_inputs(prompt)
        assert "- repository: app; branch: main" in prompt
        assert "- repository: broken; branch: main" in prompt
        (inbox / "api.json").write_text(backend_proof)
        await asyncio.to_thread(
            send,
            run_id,
            Attachment(
                file="api.json",
                case_id="TC-001",
                ac=("AC-1",),
                platform="backend",
                target="draft-api",
                step=1,
                mode="real",
            ),
        )
        await asyncio.to_thread(send, run_id, Submit.model_validate({"report": _backend_report()}))
        return AgentResult(status="succeeded", final_text="Done")

    monkeypatch.setattr(
        auto_test, "create_agent_runner", Mock(return_value=Mock(run=execute_without_repo))
    )
    first = asyncio.run(service.poll(uid))
    assert first.run_id
    first_run = service.store(uid).load(first.run_id)
    assert first_run.acceptance_passed and first_run.revisions == ()
    assert jira.transitions == ["qa", "done"]

    # Second run prepares 'app' on demand and tampers with it; Lumon must block and clean up.
    tampered_paths: list[Path] = []
    jira.status = "Ready for Test"
    jira.transitions.clear()

    async def execute_with_tamper(workspace_root: Path, prompt: str) -> AgentResult:
        del workspace_root
        run_id, inbox = _run_inputs(prompt)
        reply = await asyncio.to_thread(send, run_id, PrepareRepo(repository="app"))
        worktree = Path(json.loads(reply)["path"])
        tampered_paths.append(worktree)
        (worktree / "index.html").write_text("tampered by agent")
        (inbox / "api.json").write_text(backend_proof)
        await asyncio.to_thread(
            send,
            run_id,
            Attachment(
                file="api.json",
                case_id="TC-001",
                ac=("AC-1",),
                platform="backend",
                target="draft-api",
                step=1,
                mode="real",
            ),
        )
        await asyncio.to_thread(send, run_id, Submit.model_validate({"report": _backend_report()}))
        return AgentResult(status="succeeded", final_text="Done")

    monkeypatch.setattr(
        auto_test, "create_agent_runner", Mock(return_value=Mock(run=execute_with_tamper))
    )
    second = asyncio.run(service.poll(uid, pilot_issue=_KEY))
    assert second.run_id
    second_run = service.store(uid).load(second.run_id)
    assert second_run.status == "blocked" and not second_run.acceptance_passed
    assert "The pinned source changed during testing." in second_run.detail
    assert "done" not in jira.transitions
    assert tampered_paths and tampered_paths[0].exists()
