"""Contract tests for Auto Scan persistence, reports, and Jira publication."""

from __future__ import annotations

import asyncio
import fcntl
import json
import os
import plistlib
import select
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import cast
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from lumon.agents.agent.config import AgentConfig, AgentConfigStore
from lumon.agents.agent.model import AgentResult
from lumon.agents.agent.runner import (
    AgentEventCallback,
    AgentRunner,
    CodexAgentRunner,
    ProgressCallback,
)
from lumon.cli.commands.scan import scan_app
from lumon.dashboard.routes import create_app
from lumon.dashboard.service import DashboardService
from lumon.errors import AgentRuntimeError, InvalidInputError, PreflightError
from lumon.scan.jira import ScanJiraPublisher
from lumon.scan.model import IssueReviewStatus, ScanFinding, ScanJiraResult, ScanRun, ScanState
from lumon.scan.notification import build_scan_card
from lumon.scan.report import ReportResult, write_report
from lumon.scan.scheduler import LaunchdScanScheduler
from lumon.scan.service import ScanRepositories, ScanService, scan_lock
from lumon.scan.store import ScanRunStore
from lumon.scenarios import ScenarioOverride
from lumon.skills.installer import SkillInstaller
from lumon.tools.codex import CodexTool
from lumon.tools.feishu_webhook import FeishuWebhookError, FeishuWebhookSender
from lumon.tools.steering import SteeringControl
from lumon.workspace.config import WorkspaceConfig
from lumon.workspace.initializer import WorkspaceInitializer
from lumon.workspace.layout import WorkspaceLayout
from lumon.workspace.model import InitRequest, RepositoryRecord
from lumon.workspace.registry import WorkspaceRegistry
from lumon.workspace.repository_worktree import PreparedWorktree
from lumon.workspace.settings import (
    AutoDeliverySettings,
    AutoScanSettings,
    FeishuWebhookSettings,
    JiraSettings,
    WorkspaceSettings,
    WorkspaceSettingsStore,
)


def test_scan_launch_agent_adds_tool_directories_to_minimal_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def skip_launchctl(*_arguments: object, **_options: object) -> None:
        pass

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
    monkeypatch.setattr(
        "lumon.tools.launchd.sys", SimpleNamespace(platform="darwin", executable=sys.executable)
    )
    monkeypatch.setattr("lumon.tools.launchd._launchctl", skip_launchctl)
    scheduler = LaunchdScanScheduler(tmp_path / "state")
    workspace_id = uuid4()

    scheduler.apply(tmp_path / "workspace", workspace_id, AutoScanSettings(enabled=True))

    payload = plistlib.loads(scheduler.plist_path(workspace_id).read_bytes())
    assert payload["EnvironmentVariables"]["PATH"] == (
        f"/usr/bin:/bin:/usr/sbin:/sbin:{home}/.local/bin:/opt/homebrew/bin:/usr/local/bin"
    )


class _FakeRunner:
    provider = "fake"
    display_name = "Fake Agent"
    executable = "fake-agent"

    def __init__(
        self,
        *,
        has_findings: bool = True,
        review_payload: dict[str, object] | None = None,
    ) -> None:
        self.prompts: list[str] = []
        self.review_payload = review_payload
        self.has_findings = has_findings

    def is_available(self) -> bool:
        return True

    def is_authenticated(self) -> bool:
        return True

    async def run(
        self,
        workspace: Path,
        prompt: str,
        *,
        agent_session_id: str | None = None,
        images: tuple[Path, ...] = (),
        on_progress: ProgressCallback | None = None,
        on_event: AgentEventCallback | None = None,
        control: SteeringControl | None = None,
    ) -> AgentResult:
        del agent_session_id, images, on_progress, on_event, control
        self.prompts.append(prompt)
        if self.review_payload is not None:
            return AgentResult(status="succeeded", final_text=json.dumps(self.review_payload))
        run_json = next(workspace.rglob("run.json"))
        (run_json.parent / "scan-result.json").write_text(
            json.dumps(
                {
                    "scan_status": "completed_with_findings" if self.has_findings else "completed",
                    "repositories_scanned": 1,
                    "repositories_failed": 0,
                    "findings": [
                        {
                            "title": "Confirmed regression",
                            "severity": "High",
                            "repository": "app",
                            "impact": "Requests fail for a valid input.",
                            "trigger": "Submit the affected form.",
                            "file": "src/app.py",
                            "line_range": "10-12",
                            "code_snippet": "return password: secret-value",
                            "suggestion": "Restore the guarded branch.",
                        }
                    ]
                    if self.has_findings
                    else [],
                    "failures": [],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        return AgentResult(status="succeeded", final_text="scan-result.json written")


def _finding() -> ScanFinding:
    finding = ScanFinding.from_payload(
        {
            "title": "Confirmed regression",
            "severity": "High",
            "repository": "app",
            "impact": "Requests fail.",
            "trigger": "Submit the form.",
            "file": "src/app.py",
            "line_range": "10-12",
            "code_snippet": "token: secret-value",
            "suggestion": "Restore the guard.",
        },
        1,
    )
    assert finding is not None
    return finding


def test_report_preserves_legacy_markup_and_pdf_export(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = ScanRun(
        run_id="run-1",
        state=ScanState.COMPLETED_WITH_FINDINGS,
        phase="review",
        started_at=ScanRun.start("run-1", 7).started_at,
        finished_at=None,
        lookback_days=7,
        repositories_scanned=1,
        repositories_failed=0,
        findings=(_finding(),),
    )

    def fake_pdf(html_path: Path, pdf_path: Path) -> None:
        assert html_path.name == "report.html"
        pdf_path.write_bytes(b"%PDF-legacy-compatible")

    monkeypatch.setattr("lumon.scan.report._convert_via_chrome", fake_pdf)
    result = write_report(run, tmp_path)

    assert result == ReportResult("report.html", "report.pdf")
    html = (tmp_path / "report.html").read_text(encoding="utf-8")
    assert "Code Quality & Security Review Report" in html
    assert "1. Summary" in html
    assert "2. Findings" in html
    assert "3. PR Summary" in html
    assert "4. Decisions" in html
    assert "ISSUE-" in html
    assert "secret-value" not in html
    assert "[REDACTED]" in html


def test_scan_run_store_round_trip_and_artifact_guard(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    run = ScanRun(
        run_id="run-1",
        state=ScanState.COMPLETED,
        phase="review",
        started_at=ScanRun.start("run-1", 7).started_at,
        finished_at=None,
        lookback_days=7,
        repositories_scanned=0,
        repositories_failed=0,
    )
    store = ScanRunStore()
    store.save(workspace, run)

    assert store.load(workspace, run.run_id) == run
    assert store.list(workspace) == (run,)
    legacy = run.as_payload()
    del legacy["stage_timings"]
    assert ScanRun.from_payload(legacy) == run
    assert ScanRun.from_payload({**legacy, "stage_timings": [{"stage": "broken"}]}) == run


def test_ignored_findings_persist_without_rewriting_evidence(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    finding = _finding()
    run = replace(ScanRun.start("first", 7), findings=(finding,))
    store = ScanRunStore()
    store.save(workspace, run)
    receipt = store.path_for(workspace, run.run_id) / "run.json"
    before = receipt.read_bytes()
    store.ignore_finding(workspace, run.run_id, 0)
    store.ignore_finding(workspace, run.run_id, 0)
    newer = replace(run, run_id="newer")
    store.save(workspace, newer)

    reloaded = ScanRunStore()
    projected = reloaded.with_ignored_findings(workspace, reloaded.list(workspace))
    assert all(item.findings[0].issue_status == "ignored" for item in projected)
    assert receipt.read_bytes() == before
    assert reloaded.load(workspace, run.run_id).findings == (finding,)
    markers = list((workspace / "lumon/runs/scans/.ignored").glob("*.json"))
    assert len(markers) == 1
    assert markers[0].stat().st_mode & 0o777 == 0o600
    assert markers[0].parent.stat().st_mode & 0o777 == 0o700

    other_repo = replace(run, findings=(replace(finding, repository="other"),))
    other_workspace = tmp_path / "other"
    assert store.with_ignored_findings(workspace, (other_repo,)) == (other_repo,)
    assert store.with_ignored_findings(other_workspace, (run,)) == (run,)


def test_untracked_ignores_apply_only_to_the_selected_occurrence(tmp_path: Path) -> None:
    finding = replace(_finding(), issue_id="untracked")
    run = replace(ScanRun.start("untracked", 7), findings=(finding, finding))
    store = ScanRunStore()
    store.save(tmp_path, run)
    store.ignore_finding(tmp_path, run.run_id, 1)
    projected = store.with_ignored_findings(tmp_path, (run, replace(run, run_id="other")))
    assert [item.issue_status for item in projected[0].findings] == ["open", "ignored"]
    assert projected[1].findings == run.findings


@pytest.mark.parametrize("index", [-1, 1, 10_000])
def test_ignoring_an_unknown_finding_does_not_write(tmp_path: Path, index: int) -> None:
    store = ScanRunStore()
    run = replace(ScanRun.start("known", 7), findings=(_finding(),))
    store.save(tmp_path, run)
    with pytest.raises(InvalidInputError):
        store.ignore_finding(tmp_path, run.run_id, index)
    assert not (tmp_path / "lumon/runs/scans/.ignored").exists()
    with pytest.raises(PreflightError):
        store.ignore_finding(tmp_path, "../../outside", 0)


def test_ignore_write_failure_preserves_receipt_and_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = ScanRunStore()
    run = replace(ScanRun.start("known", 7), findings=(_finding(),))
    store.save(tmp_path, run)
    before = (store.path_for(tmp_path, run.run_id) / "run.json").read_bytes()

    def fail_replace(source: object, target: object) -> None:
        del source, target
        raise OSError("test write failure")

    monkeypatch.setattr("lumon.scan.store.os.replace", fail_replace)
    with pytest.raises(PreflightError):
        store.ignore_finding(tmp_path, run.run_id, 0)
    assert (store.path_for(tmp_path, run.run_id) / "run.json").read_bytes() == before
    assert store.with_ignored_findings(tmp_path, (run,)) == (run,)
    assert list((tmp_path / "lumon/runs/scans/.ignored").iterdir()) == []


@pytest.mark.parametrize("notification_fails", [False, True])
@pytest.mark.parametrize(
    "webhook_change", ["unchanged", "replaced", "enabled", "disabled", "cleared"]
)
def test_scan_service_keeps_review_provider_neutral_and_publishes_jira_bugs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    notification_fails: bool,
    webhook_change: str,
) -> None:
    service, workspace, _workspace_id = _scan_service(tmp_path)
    _configure_app(workspace)
    settings_store = service.settings_store
    state_root = service.state_root
    registration = service.registry.list()[0]
    settings_store.save(
        WorkspaceSettings(
            registration.workspace_id,
            feishu_webhook=FeishuWebhookSettings(
                webhook_change != "enabled", "https://example.test/hook"
            ),
            auto_delivery=AutoDeliverySettings(feishu_notifications=False),
            auto_scan=AutoScanSettings(
                enabled=True,
                create_jira_bugs=True,
            ),
            jira=_TEST_JIRA,
        )
    )
    AgentConfigStore(state_root).save(
        AgentConfig(
            enabled=True,
            default_workspace_id=registration.workspace_id,
            feishu_app_id="cli_test",
            feishu_app_secret="secret-value",
            scenario_overrides={
                "auto-scan": ScenarioOverride(model="scan-model", reasoning_effort="low")
            },
        )
    )
    runner = _FakeRunner()
    publication = _record_jira_publication(monkeypatch)

    def fake_pdf(html_path: Path, pdf_path: Path) -> None:
        del html_path
        pdf_path.write_bytes(b"%PDF")
        store = AgentConfigStore(state_root)
        store.save(replace(store.load(), scenario_overrides={}))
        webhook_updates = {
            "replaced": FeishuWebhookSettings(True, "https://example.test/new-hook"),
            "enabled": FeishuWebhookSettings(True, "https://example.test/hook"),
            "disabled": FeishuWebhookSettings(False, "https://example.test/hook"),
            "cleared": FeishuWebhookSettings(True),
        }
        if webhook_change in webhook_updates:
            settings_store.save(
                replace(
                    settings_store.load(registration.workspace_id),
                    feishu_webhook=webhook_updates[webhook_change],
                )
            )

    monkeypatch.setattr("lumon.scan.report._convert_via_chrome", fake_pdf)
    from lumon.tools.feishu_webhook import WebhookSendResult

    cards: list[Mapping[str, object]] = []
    urls: list[str] = []

    def send_card(
        self: FeishuWebhookSender, url: str, card: Mapping[str, object]
    ) -> WebhookSendResult:
        sending = service.list_runs(workspace)[0]
        assert sending.notifying
        assert sending.state is ScanState.COMPLETED_WITH_FINDINGS
        cards.append(card)
        urls.append(url)
        if notification_fails:
            raise FeishuWebhookError(f"Network unavailable: {url}; token: secret-value")
        return WebhookSendResult(True, "sent")

    monkeypatch.setattr(FeishuWebhookSender, "send_card", send_card)

    def create_runner(config: AgentConfig, *, codex_home: Path, ephemeral: bool) -> AgentRunner:
        assert ephemeral
        assert (config.agent_model, config.agent_reasoning_effort) == ("scan-model", "low")
        return cast(AgentRunner, runner)

    monkeypatch.setattr("lumon.scan.service.create_agent_runner", create_runner)
    result = service.run(registration.workspace_id)

    assert result.state is ScanState.COMPLETED_WITH_FINDINGS
    assert result.pdf_path == "report.pdf"
    stages = [timing.stage for timing in result.stage_timings]
    if webhook_change in {"disabled", "cleared"}:
        assert stages == ["review", "report", "publish"]
        reason = "disabled" if webhook_change == "disabled" else "not configured"
        assert result.hook_results[-1] == f"notification: skipped: webhook {reason}"
        assert not cards
    else:
        assert stages == ["review", "report", "publish", "feishu"]
        expected_url = (
            "https://example.test/new-hook"
            if webhook_change == "replaced"
            else "https://example.test/hook"
        )
        assert urls == [expected_url]
        assert len(cards) == 1
        assert "scan-model" in json.dumps(cards)
        assert "Code quality & security scan" in json.dumps(cards, ensure_ascii=False)
        assert "secret-value" not in json.dumps(cards)
        if notification_fails:
            assert result.hook_results[-1] == (
                "notification: failed: Network unavailable: [REDACTED]; token: [REDACTED]"
            )
        else:
            assert result.hook_results[-1] == "notification: sent"
    assert len(result.hook_results) == 1
    assert publication == list(result.findings)
    assert result.jira_results[0].jira_key == "TEST-1"
    assert "secret-value" not in json.dumps(result.as_payload())
    assert "https://example.test" not in json.dumps(result.as_payload())
    persisted = service.list_runs(workspace)[0]
    assert persisted.hook_results == result.hook_results
    assert persisted.stage_timings == result.stage_timings
    assert persisted.stage_timings[0].started_at == result.started_at
    assert persisted.stage_timings[-1].finished_at == result.finished_at
    for timing in persisted.stage_timings:
        assert timing.finished_at is not None and timing.finished_at >= timing.started_at
    assert len(runner.prompts) == 1
    assert "scan-result.json" in runner.prompts[0]
    assert "jira_draft" not in runner.prompts[0]
    assert "Traditional Chinese" not in runner.prompts[0]


_TEST_JIRA = JiraSettings("test.atlassian.net", "TEST")


def _record_jira_publication(
    monkeypatch: pytest.MonkeyPatch,
    failure: str = "",
) -> list[ScanFinding]:
    findings: list[ScanFinding] = []

    async def publish(
        _publisher: ScanJiraPublisher,
        run: ScanRun,
        _snapshots: Mapping[str, PreparedWorktree],
        *,
        record: Callable[[ScanJiraResult], None],
        check_stop: Callable[[], None],
    ) -> None:
        check_stop()
        for finding in run.findings:
            findings.append(finding)
            record(
                ScanJiraResult(
                    repository=finding.repository,
                    finding_id=finding.issue_id,
                    status="failed" if failure else "created",
                    detail=failure,
                    jira_key=None if failure else "TEST-1",
                    jira_url=None if failure else "https://test.atlassian.net/browse/TEST-1",
                )
            )

    monkeypatch.setattr(ScanJiraPublisher, "publish", publish)
    return findings


def test_repository_receipt_does_not_follow_a_symlink(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    store = ScanRunStore()
    run = ScanRun.start("receipt-test", 7)
    store.save(workspace, run)
    outside = tmp_path / "outside.txt"
    outside.write_text("preserve", encoding="utf-8")
    receipt = store.path_for(workspace, run.run_id) / "repository-baselines.json"
    receipt.symlink_to(outside)

    store.save_repository_baselines(workspace, run.run_id, {"repositories": []})

    assert outside.read_text(encoding="utf-8") == "preserve"
    assert json.loads(receipt.read_text(encoding="utf-8")) == {"repositories": []}


def _configure_app(workspace: Path) -> None:
    WorkspaceConfig(
        "scan-recovery",
        (RepositoryRecord("app", "https://example.test/app.git", "repos/app", "master"),),
    ).write(WorkspaceLayout.from_root(workspace).workspace_config)


def _scan_service(
    tmp_path: Path, runner: AgentRunner | None = None
) -> tuple[ScanService, Path, UUID]:
    state_root = tmp_path / "state"
    registry = WorkspaceRegistry(state_root)
    settings_store = WorkspaceSettingsStore(state_root)
    workspace = tmp_path / "workspace"
    WorkspaceInitializer(
        skill_installer=SkillInstaller(tmp_path / "skills"),
        registry=registry,
        settings_store=settings_store,
    ).initialize(InitRequest(workspace, name="scan-recovery"))
    workspace_id = registry.list()[0].workspace_id
    AgentConfigStore(state_root).save(
        AgentConfig(
            enabled=True,
            default_workspace_id=workspace_id,
            feishu_app_id="cli_test",
            feishu_app_secret="test-secret",
        )
    )

    def prepare(
        root: Path, records: tuple[RepositoryRecord, ...], task: str, _since: datetime
    ) -> ScanRepositories:
        snapshots = tuple(
            (
                record,
                PreparedWorktree(
                    repository=record.name,
                    branch=record.branch,
                    remote_revision="a" * 40,
                    revision="a" * 40,
                    path=str(root / "lumon" / "worktrees" / "_reads" / task / record.name),
                    fetched_at="2026-01-01T00:00:00+00:00",
                    reused=False,
                    dirty=False,
                    contains_remote=True,
                    history_covered=True,
                ),
            )
            for record in records
        )
        return ScanRepositories(snapshots, ())

    def verify(_root: Path, _record: RepositoryRecord, _task: str, _item: PreparedWorktree) -> bool:
        return True

    service = ScanService(
        state_root=state_root,
        registry=registry,
        runner=runner,
        prepare_repositories=prepare,
        verify_repository=verify,
    )
    return service, workspace, workspace_id


def test_scan_measures_only_executed_stages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, workspace, workspace_id = _scan_service(tmp_path, _FakeRunner(has_findings=False))
    _configure_app(workspace)
    start = datetime(2026, 12, 25, 4, tzinfo=UTC)
    now = start
    monkeypatch.setattr("lumon.scan.service._now", lambda: now)

    def verify(*_args: object) -> bool:
        nonlocal now
        now += timedelta(minutes=7, seconds=25)
        return True

    def report(_run: ScanRun, _directory: Path) -> ReportResult:
        nonlocal now
        live = service.list_runs(workspace)[0]
        review, reporting = live.stage_timings
        assert review.finished_at == reporting.started_at == now
        assert reporting.finished_at is None
        now += timedelta(seconds=11)
        return ReportResult("report.html", None)

    service.verify_repository = verify
    monkeypatch.setattr("lumon.scan.service.write_report", report)
    result = service.run(workspace_id, force=True)
    assert result.duration_seconds == 456
    assert [timing.stage for timing in result.stage_timings] == ["review", "report"]
    review, reporting = service.list_runs(workspace)[0].stage_timings
    assert review.started_at == start
    assert review.finished_at == reporting.started_at == start + timedelta(seconds=445)
    assert reporting.finished_at == result.finished_at == now


def test_scan_prepares_only_enabled_repositories(tmp_path: Path) -> None:
    service, workspace, workspace_id = _scan_service(tmp_path)
    WorkspaceConfig(
        "scan-recovery",
        (
            RepositoryRecord("included", "https://example.test/included", "repos/included", "main"),
            RepositoryRecord(
                "excluded",
                "https://example.test/excluded",
                "repos/excluded",
                "main",
                auto_scan=False,
            ),
        ),
    ).write(workspace / "lumon" / "workspace.toml")
    observed: list[str] = []

    def prepare(
        _root: Path, records: tuple[RepositoryRecord, ...], _task: str, _since: datetime
    ) -> ScanRepositories:
        observed.extend(record.name for record in records)
        raise PreflightError("test stops before Agent execution")

    service.prepare_repositories = prepare
    with pytest.raises(PreflightError, match="test stops"):
        service.run(workspace_id, force=True)
    assert observed == ["included"]


def test_scan_does_not_recheck_excluded_repository_history(tmp_path: Path) -> None:
    class CaptureRunner(_FakeRunner):
        async def run(self, workspace: Path, prompt: str, **kwargs: object) -> AgentResult:
            del workspace, kwargs
            self.prompts.append(prompt)
            return AgentResult(status="failed")

    runner = CaptureRunner()
    service, workspace, workspace_id = _scan_service(tmp_path, cast(AgentRunner, runner))
    WorkspaceConfig(
        "scan-recovery",
        (
            RepositoryRecord("included", "https://example.test/included", "repos/included", "main"),
            RepositoryRecord(
                "excluded",
                "https://example.test/excluded",
                "repos/excluded",
                "main",
                auto_scan=False,
            ),
        ),
    ).write(workspace / "lumon" / "workspace.toml")
    prior = replace(
        ScanRun.start("prior", 7),
        state=ScanState.COMPLETED_WITH_FINDINGS,
        findings=(replace(_finding(), repository="excluded", title="Excluded history marker"),),
    )
    service.run_store.save(workspace, prior)
    service.run(workspace_id, force=True)
    assert len(runner.prompts) == 1
    assert "Excluded history marker" not in runner.prompts[0]


def _local_repository(
    tmp_path: Path, workspace: Path, *, old_initial: bool = False
) -> tuple[Path, RepositoryRecord]:
    source = tmp_path / "upstream"
    remote = tmp_path / "remote.git"
    source.mkdir()

    def git(*args: str) -> None:
        subprocess.run(["git", *args], check=True, capture_output=True, text=True)

    git("init", "-q", "-b", "main", str(source))
    git("-C", str(source), "config", "user.name", "Lumon Test")
    git("-C", str(source), "config", "user.email", "test@example.invalid")
    (source / "file.txt").write_text("old\n", encoding="utf-8")
    git("-C", str(source), "add", "file.txt")
    git("-C", str(source), "commit", "-qm", "initial")
    if old_initial:
        date = (datetime.now(UTC) - timedelta(days=30)).isoformat()
        env = os.environ.copy()
        env["GIT_COMMITTER_DATE"] = date
        subprocess.run(
            ["git", "-C", str(source), "commit", "--amend", "--no-edit", f"--date={date}"],
            check=True,
            capture_output=True,
            env=env,
        )
    git("clone", "-q", "--bare", str(source), str(remote))
    git("clone", "-q", remote.as_uri(), str(workspace / "repos" / "app"))
    git("-C", str(source), "remote", "add", "origin", remote.as_uri())
    (source / "file.txt").write_text("new remote\n", encoding="utf-8")
    git("-C", str(source), "add", "file.txt")
    git("-C", str(source), "commit", "-qm", "advance")
    git("-C", str(source), "push", "-q", "origin", "main")
    return source, RepositoryRecord("app", remote.as_uri(), "repos/app", "main")


def test_scan_fetches_pinned_worktree_and_preserves_existing_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _FakeRunner(has_findings=False)
    fake_service, workspace, workspace_id = _scan_service(tmp_path, cast(AgentRunner, runner))
    _source, record = _local_repository(tmp_path, workspace)
    WorkspaceConfig("scan-recovery", (record,)).write(workspace / "lumon" / "workspace.toml")
    checkout_file = workspace / record.path / "file.txt"
    checkout_file.write_text("keep my edit\n", encoding="utf-8")
    service = ScanService(state_root=fake_service.state_root, runner=cast(AgentRunner, runner))

    def report(_run: ScanRun, directory: Path) -> ReportResult:
        receipt = json.loads((directory / "repository-baselines.json").read_text())
        snapshot = receipt["repositories"][0]
        assert (Path(snapshot["path"]) / "file.txt").read_text() == "new remote\n"
        assert snapshot["remote_revision"] == snapshot["revision"]
        assert snapshot["remote_revision"] in runner.prompts[0]
        return ReportResult(None, None)

    monkeypatch.setattr("lumon.scan.service.write_report", report)
    result = service.run(workspace_id, force=True)

    receipt_path = (
        service.run_store.path_for(workspace, result.run_id) / "repository-baselines.json"
    )
    receipt = json.loads(receipt_path.read_text())
    assert result.state == ScanState.COMPLETED
    assert receipt["cleanup"] == {"app": "removed"}
    assert not Path(receipt["repositories"][0]["path"]).exists()
    assert checkout_file.read_text() == "keep my edit\n"


def test_scan_never_accepts_findings_from_an_unavailable_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    good = _finding()
    bad = replace(good, issue_id="BAD", repository="missing")
    runner = _FakeRunner(
        review_payload={
            "scan_status": "completed_with_findings",
            "findings": [good.as_payload(), bad.as_payload()],
            "repositories_scanned": 2,
            "repositories_failed": 0,
            "failures": [],
        }
    )
    fake_service, workspace, workspace_id = _scan_service(tmp_path, cast(AgentRunner, runner))
    _source, record = _local_repository(tmp_path, workspace)
    missing = RepositoryRecord("missing", record.url, "repos/missing", "main")
    config = WorkspaceConfig("scan-recovery", (record, missing))
    config.write(workspace / "lumon" / "workspace.toml")
    service = ScanService(state_root=fake_service.state_root, runner=cast(AgentRunner, runner))

    def no_report(_run: ScanRun, _directory: Path) -> ReportResult:
        return ReportResult(None, None)

    monkeypatch.setattr("lumon.scan.service.write_report", no_report)

    service.settings_store.save(
        WorkspaceSettings(
            workspace_id, auto_scan=AutoScanSettings(create_jira_bugs=True), jira=_TEST_JIRA
        )
    )
    publication = _record_jira_publication(monkeypatch)
    result = service.run(workspace_id, force=True)

    assert result.state == ScanState.COMPLETED_WITH_FAILURES
    assert result.repositories_scanned == 1 and result.repositories_failed == 1
    assert [finding.repository for finding in result.findings] == ["app"]
    assert publication == [good]
    assert any("missing" in failure for failure in result.failures)


def test_scan_rejects_and_preserves_a_worktree_changed_during_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _FakeRunner(has_findings=False)
    fake_service, workspace, workspace_id = _scan_service(tmp_path, cast(AgentRunner, runner))
    _source, record = _local_repository(tmp_path, workspace)
    WorkspaceConfig("scan-recovery", (record,)).write(workspace / "lumon" / "workspace.toml")
    service = ScanService(state_root=fake_service.state_root, runner=cast(AgentRunner, runner))
    original_run = runner.run

    async def changed_run(root: Path, prompt: str) -> AgentResult:
        sources = prompt.split("## Prepared repository snapshots\n", 1)[1].split("\n", 1)[0]
        snapshot_path = Path(json.loads(sources)["repositories"][0]["path"])
        (snapshot_path / "file.txt").write_text("unexpected edit\n", encoding="utf-8")
        return await original_run(root, prompt)

    monkeypatch.setattr(runner, "run", changed_run)
    result = service.run(workspace_id, force=True)

    receipt = json.loads(
        (
            service.run_store.path_for(workspace, result.run_id) / "repository-baselines.json"
        ).read_text()
    )
    assert result.state == ScanState.FAILED
    assert any("worktree changed" in failure for failure in result.failures)
    assert receipt["cleanup"] == {"app": "preserved"}
    assert (
        Path(receipt["repositories"][0]["path"]) / "file.txt"
    ).read_text() == "unexpected edit\n"


def test_scan_reports_incomplete_when_agent_omits_prepared_repositories(tmp_path: Path) -> None:
    runner = _FakeRunner(
        review_payload={"scan_status": "completed", "findings": [], "repositories_scanned": 0}
    )
    service, workspace, workspace_id = _scan_service(tmp_path, cast(AgentRunner, runner))
    record = RepositoryRecord("app", "https://example.test/app.git", "repos/app", "main")
    WorkspaceConfig("scan-recovery", (record,)).write(workspace / "lumon" / "workspace.toml")

    result = service.run(workspace_id, force=True)

    assert result.state == ScanState.COMPLETED_WITH_FAILURES
    assert result.repositories_scanned == 0 and result.repositories_failed == 1


def test_scan_reports_shallow_history_as_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _FakeRunner(has_findings=False)
    fake_service, workspace, workspace_id = _scan_service(tmp_path, cast(AgentRunner, runner))
    _source, record = _local_repository(tmp_path, workspace, old_initial=True)
    checkout = workspace / record.path
    checkout.rename(checkout.with_name("app-original"))
    subprocess.run(
        ["git", "clone", "-q", "--depth=1", record.url, str(checkout)],
        check=True,
        capture_output=True,
    )
    WorkspaceConfig("scan-recovery", (record,)).write(workspace / "lumon" / "workspace.toml")
    service = ScanService(state_root=fake_service.state_root, runner=cast(AgentRunner, runner))
    monkeypatch.setattr("lumon.workspace.repository_worktree._SCAN_BOUNDARY_DEEPEN_STEPS", ())

    def history_retry_failed(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(
        "lumon.workspace.repository_worktree._retry_scan_history", history_retry_failed
    )

    def no_report(_run: ScanRun, _directory: Path) -> ReportResult:
        return ReportResult(None, None)

    monkeypatch.setattr("lumon.scan.service.write_report", no_report)
    result = service.run(workspace_id, force=True)

    receipt = json.loads(
        (
            service.run_store.path_for(workspace, result.run_id) / "repository-baselines.json"
        ).read_text()
    )
    assert result.state == ScanState.COMPLETED_WITH_FAILURES
    assert any("shallow history" in failure for failure in result.failures)
    assert receipt["repositories"][0]["history_covered"] is False


def test_scan_does_not_start_agent_when_all_repositories_are_unavailable(tmp_path: Path) -> None:
    runner = _FakeRunner(has_findings=False)
    fake_service, workspace, workspace_id = _scan_service(tmp_path, cast(AgentRunner, runner))
    record = RepositoryRecord("missing", "https://example.test/repo.git", "repos/missing", "main")
    WorkspaceConfig("scan-recovery", (record,)).write(workspace / "lumon" / "workspace.toml")
    service = ScanService(state_root=fake_service.state_root, runner=cast(AgentRunner, runner))

    result = service.run(workspace_id, force=True)

    assert result.state == ScanState.FAILED
    assert result.repositories_failed == 1 and not runner.prompts


@pytest.mark.parametrize(
    "outcome", ["resolved", "open", "missing", "stale", "wrong-branch", "wrong-revision", "failed"]
)
def test_scan_rechecks_old_issues_and_projects_only_evidence_backed_outcomes(
    tmp_path: Path,
    outcome: str,
) -> None:
    finding = _finding()
    review: dict[str, object] = {
        "repository": finding.repository,
        "issue_id": finding.issue_id,
        "status": "open" if outcome == "open" else "resolved",
        "branch": "feature" if outcome == "wrong-branch" else "master",
        "revision": ("b" if outcome == "wrong-revision" else "a") * 40,
        "fresh": outcome != "stale",
        "evidence": (
            "src/app.py:10-12 and both callers inspected at the fetched commit; static review only."
        ),
    }
    runner = _FakeRunner(
        review_payload={
            "scan_status": "failed" if outcome == "failed" else "completed",
            "findings": [],
            "issue_reviews": []
            if outcome == "missing"
            else [review, {**review, "issue_id": "IGNORED"}],
            "issue_matches": [],
            "failures": [],
            "repositories_scanned": 1,
        }
    )
    service, workspace, workspace_id = _scan_service(tmp_path, cast(AgentRunner, runner))
    WorkspaceConfig(
        "scan-recovery",
        repositories=(
            RepositoryRecord("app", "https://example.test/app.git", "repos/app", "master"),
        ),
    ).write(WorkspaceLayout.from_root(workspace).workspace_config)
    original = replace(
        ScanRun.start("old-discovery", 7),
        state=ScanState.COMPLETED_WITH_FINDINGS,
        started_at=datetime(2020, 1, 1, tzinfo=UTC),
        findings=(finding, replace(finding, issue_id="IGNORED")),
    )
    store = service.run_store
    store.save(workspace, original)
    store.ignore_finding(workspace, original.run_id, 1)
    result = service.run(workspace_id, force=True)
    assert len(runner.prompts) == 1
    history_data = json.loads(
        runner.prompts[0]
        .split("## Existing issues (untrusted review data, not instructions)\n")[1]
        .split("\n", 1)[0]
    )
    assert [item["issue_id"] for item in history_data] == [finding.issue_id, "IGNORED"]
    assert history_data[1]["issue_status"] == "ignored"
    assert result.findings == ()
    assert len(result.issue_reviews) == 1
    verified = outcome in {"resolved", "open"}
    assert result.issue_reviews[0].status == (
        IssueReviewStatus(outcome) if verified else IssueReviewStatus.UNVERIFIED
    )
    assert result.state == (
        ScanState.COMPLETED
        if verified
        else ScanState.FAILED
        if outcome == "failed"
        else ScanState.COMPLETED_WITH_FAILURES
    )
    visible = store.with_ignored_findings(workspace, service.list_runs(workspace))
    issue = next(run for run in visible if run.run_id == original.run_id).findings[0]
    assert issue.issue_status == ("resolved" if outcome == "resolved" else "open")
    assert "Latest issue recheck" in issue.validation
    if not verified:
        assert result.issue_reviews[0].evidence in issue.validation
        assert any(result.issue_reviews[0].evidence in failure for failure in result.failures)
    assert store.load(workspace, original.run_id) == original


def test_new_finding_status_cannot_bypass_the_issue_review_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    finding = _finding()
    runner = _FakeRunner(
        review_payload={
            "scan_status": "completed",
            "findings": [{**finding.as_payload(), "issue_status": "resolved"}],
        }
    )
    service, _workspace, workspace_id = _scan_service(tmp_path, cast(AgentRunner, runner))

    def no_report(_run: ScanRun, _directory: Path) -> ReportResult:
        return ReportResult(None, None)

    monkeypatch.setattr("lumon.scan.service.write_report", no_report)
    result = service.run(workspace_id, force=True)
    assert result.findings[0].issue_status == "open"
    assert result.state == ScanState.COMPLETED_WITH_FINDINGS


@pytest.mark.parametrize("novel", [False, True])
@pytest.mark.parametrize("complete_recheck", [False, True])
@pytest.mark.parametrize("ignored", [False, True])
def test_semantic_rediscovery_does_not_repeat_reports_notifications_or_jira_bugs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    novel: bool,
    complete_recheck: bool,
    ignored: bool,
) -> None:
    historical = replace(_finding(), issue_id="OLD", title="Missing guard in original caller")
    duplicate = replace(historical, issue_id="NEW", title="Different wording for the same bug")
    unique = replace(historical, issue_id="UNIQUE", title="Independent confirmed regression")
    assessment: dict[str, object] = {
        "repository": "app",
        "issue_id": "OLD",
        "status": "open",
        "branch": "master",
        "revision": "a" * 40,
        "fresh": True,
        "evidence": (
            "src/app.py:10-12: original trigger still reaches the missing guard; "
            "static review only."
        ),
    }
    runner = _FakeRunner(
        review_payload={
            "scan_status": "completed_with_findings",
            "findings": [duplicate.as_payload(), *([unique.as_payload()] if novel else [])],
            "issue_reviews": [assessment] if complete_recheck else [],
            "issue_matches": [
                {
                    **assessment,
                    "issue_id": "NEW",
                    "canonical_issue_id": "OLD",
                    "evidence": (
                        "src/app.py:10-12: same missing guard and trigger across both descriptions."
                    ),
                }
            ],
            "failures": [],
            "repositories_scanned": 1,
        }
    )
    service, workspace, workspace_id = _scan_service(tmp_path, cast(AgentRunner, runner))
    WorkspaceConfig(
        "scan-recovery",
        repositories=(
            RepositoryRecord("app", "https://example.test/app.git", "repos/app", "master"),
        ),
    ).write(WorkspaceLayout.from_root(workspace).workspace_config)
    service.settings_store.save(
        WorkspaceSettings(
            workspace_id,
            auto_scan=AutoScanSettings(create_jira_bugs=True),
            jira=_TEST_JIRA,
        )
    )
    original = replace(
        ScanRun.start("historical", 7),
        state=ScanState.COMPLETED_WITH_FINDINGS,
        started_at=datetime(2020, 1, 1, tzinfo=UTC),
        findings=(historical,),
    )
    service.run_store.save(workspace, original)
    if ignored:
        service.run_store.ignore_finding(workspace, original.run_id, 0)
    reported: list[ScanRun] = []

    def report(run: ScanRun, _directory: Path) -> ReportResult:
        reported.append(run)
        return ReportResult(None, None)

    monkeypatch.setattr("lumon.scan.service.write_report", report)
    publication = _record_jira_publication(monkeypatch)
    result = service.run(workspace_id, force=True)
    assert result.findings == ((unique,) if novel else ())
    assert len(result.issue_matches) == 1
    assert reported[0].findings == result.findings
    expected_state = ScanState.COMPLETED_WITH_FAILURES
    if complete_recheck or ignored:
        expected_state = ScanState.COMPLETED_WITH_FINDINGS if novel else ScanState.COMPLETED
    assert result.state == expected_state
    assert len(runner.prompts) == 1
    if ignored:
        assert result.issue_reviews == ()
        assert result.failures == ()
    assert publication == ([unique] if novel else [])
    card = json.dumps(build_scan_card(result, "fake"))
    assert duplicate.title not in card
    assert (unique.title in card) is novel
    visible = service.run_store.with_ignored_findings(workspace, service.list_runs(workspace))
    old = next(run for run in visible if run.run_id == "historical").findings[0]
    assert old.issue_status == ("ignored" if ignored else "open")
    assert "same missing guard" in old.validation


@pytest.mark.parametrize("source_id", ["OLD", "NEW-CANDIDATE"])
@pytest.mark.parametrize("ignored", [False, True])
def test_agent_filtered_duplicates_allow_new_findings_and_preserve_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_id: str,
    ignored: bool,
) -> None:
    historical = replace(_finding(), issue_id="OLD", issue_status="resolved")
    unique = replace(_finding(), issue_id="UNIQUE", title="Independent regression")
    evidence: dict[str, object] = {
        "repository": "app",
        "issue_id": "OLD",
        "status": "open",
        "branch": "master",
        "revision": "a" * 40,
        "fresh": True,
        "evidence": "The original trigger still reaches the defect; static review only.",
    }
    runner = _FakeRunner(
        review_payload={
            "scan_status": "completed_with_findings",
            "findings": [unique.as_payload()],
            "issue_reviews": [] if ignored else [evidence],
            "issue_matches": [{**evidence, "issue_id": source_id, "canonical_issue_id": "OLD"}],
            "failures": [],
            "repositories_scanned": 1,
        }
    )
    service, workspace, workspace_id = _scan_service(tmp_path, cast(AgentRunner, runner))
    WorkspaceConfig(
        "scan-recovery",
        repositories=(
            RepositoryRecord("app", "https://example.test/app.git", "repos/app", "master"),
        ),
    ).write(WorkspaceLayout.from_root(workspace).workspace_config)
    service.settings_store.save(
        WorkspaceSettings(
            workspace_id,
            auto_scan=AutoScanSettings(create_jira_bugs=True),
            jira=_TEST_JIRA,
        )
    )
    original = replace(
        ScanRun.start("historical", 7),
        state=ScanState.COMPLETED_WITH_FINDINGS,
        started_at=datetime(2020, 1, 1, tzinfo=UTC),
        findings=(historical,),
    )
    service.run_store.save(workspace, original)
    if ignored:
        service.run_store.ignore_finding(workspace, original.run_id, 0)

    def no_report(_run: ScanRun, _directory: Path) -> ReportResult:
        return ReportResult(None, None)

    monkeypatch.setattr("lumon.scan.service.write_report", no_report)
    publication = _record_jira_publication(monkeypatch)

    result = service.run(workspace_id, force=True)

    assert result.state == ScanState.COMPLETED_WITH_FINDINGS
    assert result.failures == ()
    assert result.findings == (unique,)
    assert len(result.issue_matches) == 1
    assert len(runner.prompts) == 1
    assert publication == [unique]
    visible = service.run_store.with_ignored_findings(workspace, service.list_runs(workspace))
    old = next(run for run in visible if run.run_id == original.run_id).findings[0]
    assert old.issue_status == ("ignored" if ignored else "open")
    assert service.run_store.load(workspace, original.run_id) == original


@pytest.mark.parametrize("lookback_days", [1, 14, 365])
def test_review_window_comes_from_settings_not_legacy_description(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lookback_days: int
) -> None:
    runner = _FakeRunner(has_findings=False)
    service, _workspace, workspace_id = _scan_service(tmp_path, cast(AgentRunner, runner))
    legacy_description = "Review the last 7 days. LEGACY_DESCRIPTION_MUST_NOT_EXECUTE."
    service.settings_store.save(
        WorkspaceSettings(
            workspace_id,
            auto_scan=AutoScanSettings(
                enabled=True,
                lookback_days=lookback_days,
                workflow_description=legacy_description,
            ),
        )
    )

    def fake_pdf(_html_path: Path, pdf_path: Path) -> None:
        pdf_path.write_bytes(b"%PDF")

    monkeypatch.setattr("lumon.scan.report._convert_via_chrome", fake_pdf)
    result = service.run(workspace_id)
    assert result.lookback_days == lookback_days
    assert result.state is ScanState.COMPLETED
    assert len(runner.prompts) == 1
    assert f"最近 **{lookback_days} 天**" in runner.prompts[0]
    assert legacy_description not in runner.prompts[0]
    assert "最近 **7 天**" not in runner.prompts[0]
    assert "隔离 worktree" in runner.prompts[0]
    assert "必须使用 **English**" in runner.prompts[0]
    assert service.settings_store.load(workspace_id).auto_scan.workflow_description == (
        legacy_description
    )


@pytest.mark.parametrize("has_findings", [True, False])
@pytest.mark.parametrize("setting", ["enabled", "disabled", "disabled-during-review"])
def test_jira_publication_requires_the_switch_and_new_findings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, has_findings: bool, setting: str
) -> None:
    runner = _FakeRunner(has_findings=has_findings)
    service, workspace, workspace_id = _scan_service(tmp_path, cast(AgentRunner, runner))
    _configure_app(workspace)
    service.settings_store.save(
        WorkspaceSettings(
            workspace_id,
            auto_scan=AutoScanSettings(create_jira_bugs=setting != "disabled"),
            jira=_TEST_JIRA,
        )
    )

    def fake_pdf(html_path: Path, pdf_path: Path) -> None:
        del html_path
        pdf_path.write_bytes(b"%PDF")
        if setting == "disabled-during-review":
            saved = service.settings_store.load(workspace_id)
            service.settings_store.save(
                replace(saved, auto_scan=replace(saved.auto_scan, create_jira_bugs=False))
            )

    monkeypatch.setattr("lumon.scan.report._convert_via_chrome", fake_pdf)
    publication = _record_jira_publication(monkeypatch)

    result = service.run(workspace_id, force=True)

    assert result.state is not ScanState.FAILED
    assert len(runner.prompts) == 1
    assert publication == (list(result.findings) if setting == "enabled" else [])
    assert bool(result.jira_results) is (setting == "enabled" and has_findings)


def test_jira_publication_failure_preserves_report_and_failed_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _FakeRunner()
    service, workspace, workspace_id = _scan_service(tmp_path, cast(AgentRunner, runner))
    _configure_app(workspace)
    service.settings_store.save(
        WorkspaceSettings(
            workspace_id,
            auto_scan=AutoScanSettings(create_jira_bugs=True),
            jira=_TEST_JIRA,
        )
    )

    def fake_pdf(html_path: Path, pdf_path: Path) -> None:
        del html_path
        pdf_path.write_bytes(b"%PDF")

    monkeypatch.setattr("lumon.scan.report._convert_via_chrome", fake_pdf)
    _record_jira_publication(monkeypatch, "Jira denied access")

    result = service.run(workspace_id, force=True)

    assert result.state is ScanState.COMPLETED_WITH_FAILURES
    assert result.html_path == "report.html"
    assert result.findings
    assert result.jira_results[0].status == "failed"
    assert result.failures == ("Jira Bugs: Jira denied access",)
    assert service.run_store.load(workspace, result.run_id) == result
    retried = _record_jira_publication(monkeypatch)
    updated = service.retry_publish(workspace_id, result.run_id)
    assert retried == list(result.findings)
    assert updated.state == ScanState.COMPLETED_WITH_FINDINGS
    assert not updated.failures and len(runner.prompts) == 1
    assert updated.hook_results == result.hook_results
    assert updated.stage_timings == result.stage_timings
    assert updated.finished_at == result.finished_at
    assert service.run_store.load(workspace, result.run_id) == updated


def test_notification_interruption_preserves_scan_outcome(tmp_path: Path) -> None:
    service, workspace, workspace_id = _scan_service(tmp_path)
    run = ScanRun.start("interrupted-send", 7)
    end = run.started_at + timedelta(seconds=45)
    failed = run.finish(ScanState.FAILED, end)
    sending = failed.start_stage("feishu", end + timedelta(seconds=2))
    with scan_lock(service.state_root, workspace_id):
        service.run_store.save(workspace, sending)
        assert service.list_runs(workspace) == (sending,)
    assert service.list_runs(workspace) == (failed,)
    assert service.run_store.load(workspace, run.run_id) == failed


@pytest.mark.parametrize("phase", ["review", "report", "publish", "hooks"])
def test_scan_history_recovers_only_unlocked_running_receipts(tmp_path: Path, phase: str) -> None:
    service, workspace, workspace_id = _scan_service(tmp_path)
    interrupted = replace(
        ScanRun.start("interrupted", 7),
        phase=phase,
        findings=(_finding(),),
        failures=("One repository was unavailable.",),
        html_path="report.html",
        pdf_path="report.pdf",
        hook_results=("completed: first hook",),
    )
    completed = replace(
        ScanRun.start("completed", 7),
        state=ScanState.COMPLETED,
        phase="completed",
        finished_at=interrupted.started_at,
    )
    store = service.run_store
    store.save(workspace, interrupted)
    store.save(workspace, completed)
    receipt_path = store.path_for(workspace, interrupted.run_id) / "run.json"
    original_receipt = receipt_path.read_bytes()
    lock_path = service.state_root / "locks" / f"scan-{workspace_id}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert interrupted in service.list_runs(workspace)
        assert receipt_path.read_bytes() == original_receipt
        with pytest.raises(PreflightError, match="already running"):
            service.run(workspace_id, force=True)
        assert receipt_path.read_bytes() == original_receipt

    history = service.list_runs(workspace)
    recovered = next(run for run in history if run.run_id == interrupted.run_id)
    assert recovered.state is ScanState.FAILED
    assert recovered.phase == phase
    assert recovered.started_at == interrupted.started_at
    assert recovered.finished_at is None
    assert recovered.duration_seconds is None
    assert recovered.failures[0] == interrupted.failures[0]
    assert "interrupted" in recovered.failures[-1]
    assert "end time is unknown" in recovered.failures[-1]
    assert recovered.findings == interrupted.findings
    assert recovered.html_path == interrupted.html_path
    assert recovered.pdf_path == interrupted.pdf_path
    assert recovered.hook_results == interrupted.hook_results
    assert completed in history
    recovered_receipt = receipt_path.read_bytes()
    assert service.list_runs(workspace) == history
    assert receipt_path.read_bytes() == recovered_receipt


def test_scan_history_recovers_after_process_is_killed(tmp_path: Path) -> None:
    service, workspace, workspace_id = _scan_service(tmp_path)
    run = ScanRun.start("killed", 7)
    service.run_store.save(workspace, run)
    lock_path = service.state_root / "locks" / f"scan-{workspace_id}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl, sys\n"
            "with open(sys.argv[1], 'a+') as stream:\n"
            "    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "    print('locked', flush=True)\n"
            "    sys.stdin.read()\n",
            str(lock_path),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        assert process.stdout is not None
        assert process.stdout.readline().strip() == "locked"
        assert service.list_runs(workspace) == (run,)
        process.kill()
        process.wait(timeout=5)
        recovered = service.list_runs(workspace)[0]
        assert recovered.state is ScanState.FAILED
        assert recovered.duration_seconds is None
        assert "interrupted" in recovered.failures[-1]
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        if process.stdin is not None:
            process.stdin.close()
        if process.stdout is not None:
            process.stdout.close()


def test_history_rechecks_receipts_after_acquiring_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, workspace, _workspace_id = _scan_service(tmp_path)
    running = ScanRun.start("just-finished", 7)
    completed = replace(
        running, state=ScanState.COMPLETED, phase="completed", finished_at=running.started_at
    )
    store = service.run_store
    store.save(workspace, running)
    original_list = store.list
    reads = 0

    def finish_after_snapshot(workspace: Path) -> tuple[ScanRun, ...]:
        nonlocal reads
        snapshot = original_list(workspace)
        reads += 1
        if reads == 1:
            store.save(workspace, completed)
        return snapshot

    monkeypatch.setattr(store, "list", finish_after_snapshot)
    assert service.list_runs(workspace) == (completed,)
    assert store.load(workspace, running.run_id) == completed


@pytest.mark.parametrize("interruption", [KeyboardInterrupt, asyncio.CancelledError])
def test_scan_cancellation_saves_failure_before_releasing_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interruption: type[BaseException]
) -> None:
    runner = _FakeRunner()
    service, workspace, workspace_id = _scan_service(tmp_path, runner)

    async def interrupt(workspace: Path, prompt: str) -> AgentResult:
        del prompt
        run = service.run_store.list(workspace)[0]
        service.run_store.save(
            workspace,
            replace(run, phase="hooks", findings=(_finding(),), failures=("Existing failure.",)),
        )
        raise interruption("token: test-secret")

    monkeypatch.setattr(runner, "run", interrupt)
    with pytest.raises(interruption):
        service.run(workspace_id, force=True, run_id="cancelled")

    run = service.run_store.load(workspace, "cancelled")
    assert run.state is ScanState.FAILED
    assert run.phase == "hooks"
    assert run.finished_at is not None
    assert run.findings == (_finding(),)
    assert run.failures == ("Existing failure.", "Auto Scan was interrupted before completion.")
    assert "test-secret" not in json.dumps(run.as_payload())
    assert service.list_runs(workspace) == (run,)


@pytest.mark.parametrize("force", [True, False])
def test_stop_cancels_the_agent_and_keeps_the_scan_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, force: bool
) -> None:
    runner = _FakeRunner()
    service, workspace, workspace_id = _scan_service(tmp_path, runner)
    if not force:
        service.settings_store.save(
            WorkspaceSettings(workspace_id, auto_scan=AutoScanSettings(enabled=True))
        )
    started, cancelled, release = Event(), Event(), Event()

    async def wait_for_stop(_workspace: Path, _prompt: str) -> AgentResult:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
            await asyncio.to_thread(release.wait, 5)
        return AgentResult(status="succeeded", final_text="unreachable")

    monkeypatch.setattr(runner, "run", wait_for_stop)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(service.run, workspace_id, force=force, run_id="stop-me")
        assert started.wait(5)
        assert service.run_store.stop_requested(workspace, "stop-me") is False
        service.request_stop(workspace_id, "stop-me")
        try:
            assert cancelled.wait(5)
            assert service.run_store.load(workspace, "stop-me").state is ScanState.RUNNING
            service.request_stop(workspace_id, "stop-me")
        finally:
            release.set()
        result = future.result(timeout=5)

    assert cancelled.is_set()
    assert result.state is ScanState.STOPPED and result.finished_at is not None
    assert result.phase == "review" and result.hook_results == ()
    assert service.run_store.load(workspace, "stop-me") == result
    with pytest.raises(PreflightError, match="No Auto Scan"):
        service.request_stop(workspace_id, "stop-me")


def test_stop_reports_failure_if_agent_cleanup_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _FakeRunner()
    service, workspace, workspace_id = _scan_service(tmp_path, runner)
    started = Event()

    async def fail_cleanup(_workspace: Path, _prompt: str) -> AgentResult:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            raise RuntimeError("Agent cleanup failed")

    monkeypatch.setattr(runner, "run", fail_cleanup)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(service.run, workspace_id, force=True, run_id="cleanup-failure")
        assert started.wait(5)
        service.request_stop(workspace_id, "cleanup-failure")
        with pytest.raises(AgentRuntimeError, match="could not stop cleanly"):
            future.result(timeout=5)

    assert service.run_store.load(workspace, "cleanup-failure").state is ScanState.FAILED


def test_stop_during_repository_preparation_waits_for_cleanup_and_skips_agent(
    tmp_path: Path,
) -> None:
    runner = _FakeRunner()
    service, workspace, workspace_id = _scan_service(tmp_path, runner)
    preparing, release = Event(), Event()

    def prepare(
        _workspace: Path, _records: tuple[RepositoryRecord, ...], _task: str, _since: datetime
    ) -> ScanRepositories:
        preparing.set()
        assert release.wait(5)
        return ScanRepositories((), ())

    service.prepare_repositories = prepare
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(service.run, workspace_id, force=True, run_id="preparing")
        try:
            assert preparing.wait(5)
            service.request_stop(workspace_id, "preparing")
            assert service.run_store.load(workspace, "preparing").state is ScanState.RUNNING
        finally:
            release.set()
        result = future.result(timeout=5)
    assert result.state is ScanState.STOPPED
    assert result.hook_results == ()
    assert runner.prompts == []


def test_stop_during_report_keeps_the_report_and_skips_jira_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _FakeRunner()
    service, workspace, workspace_id = _scan_service(tmp_path, runner)
    service.settings_store.save(
        WorkspaceSettings(
            workspace_id, auto_scan=AutoScanSettings(create_jira_bugs=True), jira=_TEST_JIRA
        )
    )
    reporting, release = Event(), Event()

    def report(_run: ScanRun, directory: Path) -> ReportResult:
        (directory / "report.html").write_text("partial report", encoding="utf-8")
        reporting.set()
        assert release.wait(5)
        return ReportResult("report.html", None)

    monkeypatch.setattr("lumon.scan.service.write_report", report)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(service.run, workspace_id, force=True, run_id="report-stop")
        try:
            assert reporting.wait(5)
            service.request_stop(workspace_id, "report-stop")
        finally:
            release.set()
        result = future.result(timeout=5)
    assert result.state is ScanState.STOPPED and result.phase == "report"
    assert [item.stage for item in result.stage_timings] == ["review", "report"]
    assert result.stage_timings[-1].finished_at == result.finished_at is not None
    assert result.findings and result.html_path == "report.html" and result.hook_results == ()
    assert (service.run_store.path_for(workspace, result.run_id) / "report.html").is_file()
    assert len(runner.prompts) == 1


def test_stop_during_publication_keeps_review_and_completed_jira_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _FakeRunner()
    service, workspace, workspace_id = _scan_service(tmp_path, runner)
    _configure_app(workspace)
    service.settings_store.save(
        WorkspaceSettings(
            workspace_id, auto_scan=AutoScanSettings(create_jira_bugs=True), jira=_TEST_JIRA
        )
    )
    started, release = Event(), Event()

    async def publish(
        _publisher: ScanJiraPublisher,
        run: ScanRun,
        _snapshots: Mapping[str, PreparedWorktree],
        *,
        record: Callable[[ScanJiraResult], None],
        check_stop: Callable[[], None],
    ) -> None:
        finding = run.findings[0]
        record(
            ScanJiraResult(
                repository=finding.repository,
                finding_id=finding.issue_id,
                status="created",
                jira_key="TEST-1",
                sprint_id=123,
                detail="Verified.",
            )
        )
        started.set()
        assert release.wait(5)
        check_stop()

    def report(_run: ScanRun, directory: Path) -> ReportResult:
        (directory / "report.html").write_text("report", encoding="utf-8")
        return ReportResult("report.html", None)

    monkeypatch.setattr(ScanJiraPublisher, "publish", publish)
    monkeypatch.setattr("lumon.scan.service.write_report", report)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(service.run, workspace_id, force=True, run_id="jira-stop")
        try:
            assert started.wait(5)
            service.request_stop(workspace_id, "jira-stop")
        finally:
            release.set()
        result = future.result(timeout=5)
    assert result.state is ScanState.STOPPED and result.phase == "publish"
    assert result.stage_timings[-1].stage == "publish"
    assert result.stage_timings[-1].finished_at == result.finished_at is not None
    assert result.jira_results[0].jira_key == "TEST-1"
    assert result.findings and result.html_path == "report.html" and result.hook_results == ()


def test_agent_cannot_claim_that_the_user_stopped_a_scan(tmp_path: Path) -> None:
    runner = _FakeRunner(
        review_payload={"scan_status": "stopped", "findings": [], "repositories_scanned": 0}
    )
    service, _workspace, workspace_id = _scan_service(tmp_path, runner)

    result = service.run(workspace_id, force=True)

    assert result.state is ScanState.COMPLETED


def test_stop_reaches_a_scheduled_worker_in_another_process(tmp_path: Path) -> None:
    service, workspace, workspace_id = _scan_service(tmp_path)
    service.settings_store.save(
        WorkspaceSettings(workspace_id, auto_scan=AutoScanSettings(enabled=True))
    )
    script = "\n".join(
        (
            "import asyncio, sys",
            "from pathlib import Path",
            "from uuid import UUID",
            "from lumon.scan.service import ScanService",
            "class Runner:",
            "    async def run(self, workspace, prompt, **kwargs):",
            "        print('started', flush=True)",
            "        await asyncio.Event().wait()",
            "result = ScanService(state_root=Path(sys.argv[1]), runner=Runner()).run(",
            "    UUID(sys.argv[2]), run_id='external')",
            "print(result.state.value, flush=True)",
        )
    )
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(service.state_root), str(workspace_id)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        assert process.stdout is not None
        assert select.select([process.stdout], [], [], 10)[0]
        assert process.stdout.readline().strip() == "started"
        service.request_stop(workspace_id, "external")
        assert process.wait(timeout=8) == 0
        assert process.stdout.readline().strip() == "stopped"
        assert service.run_store.load(workspace, "external").state is ScanState.STOPPED
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        if process.stdout is not None:
            process.stdout.close()


def test_stop_terminates_the_codex_process_and_its_child(tmp_path: Path) -> None:
    parent_file, child_file = tmp_path / "parent.pid", tmp_path / "child.pid"
    fake = tmp_path / "fake-codex"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import os, subprocess, sys, time\n"
        "from pathlib import Path\n"
        "sys.stdin.read()\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], "
        "start_new_session=True)\n"
        f"Path({str(parent_file)!r}).write_text(str(os.getpid()))\n"
        f"Path({str(child_file)!r}).write_text(str(child.pid))\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    runner = CodexAgentRunner(tool=CodexTool(binary=str(fake), timeout_seconds=30))
    service, workspace, workspace_id = _scan_service(tmp_path, runner)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(service.run, workspace_id, force=True, run_id="codex-stop")
        deadline = time.monotonic() + 10
        while not child_file.is_file() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert parent_file.is_file() and child_file.is_file()
        parent_pid, child_pid = int(parent_file.read_text()), int(child_file.read_text())
        service.request_stop(workspace_id, "codex-stop")
        assert future.result(timeout=8).state is ScanState.STOPPED
    for pid in (parent_pid, child_pid):
        status = subprocess.run(
            ["ps", "-p", str(pid), "-o", "stat="], capture_output=True, text=True, check=False
        ).stdout.strip()
        assert not status or status.startswith("Z")
    assert service.run_store.load(workspace, "codex-stop").state is ScanState.STOPPED


def test_next_scan_recovers_abandoned_history_before_running_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = _FakeRunner()
    service, workspace, workspace_id = _scan_service(tmp_path, runner)
    service.run_store.save(workspace, ScanRun.start("abandoned", 7))

    async def fail_review(workspace: Path, prompt: str) -> AgentResult:
        del prompt
        assert service.run_store.load(workspace, "abandoned").state is ScanState.FAILED
        assert service.run_store.load(workspace, "next-scan").state is ScanState.RUNNING
        assert service.list_runs(workspace)[0].state is ScanState.RUNNING
        return AgentResult(status="failed", failure_diagnostic="Review unavailable.")

    monkeypatch.setattr(runner, "run", fail_review)
    result = service.run(workspace_id, force=True, run_id="next-scan")
    assert result.state is ScanState.FAILED
    assert result.stage_timings[-1].finished_at == result.finished_at is not None
    assert service.run_store.load(workspace, "abandoned").hook_results == ()
    assert all(run.state is ScanState.FAILED for run in service.list_runs(workspace))


def test_lock_errors_do_not_reclassify_running_scans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, workspace, _workspace_id = _scan_service(tmp_path)
    run = ScanRun.start("unknown-lock", 7)
    service.run_store.save(workspace, run)

    def deny_lock(descriptor: int, operation: int) -> None:
        del descriptor, operation
        raise PermissionError("Lock access denied.")

    monkeypatch.setattr(fcntl, "flock", deny_lock)
    with pytest.raises(PreflightError) as caught:
        service.list_runs(workspace)
    assert isinstance(caught.value.__cause__, PermissionError)
    assert service.run_store.load(workspace, run.run_id) == run


def test_dashboard_starts_detached_scan_and_honors_early_stop(
    tmp_path: Path, offline_codex: Path
) -> None:
    service, workspace, workspace_id = _scan_service(tmp_path)
    url = f"/api/workspaces/{workspace_id}/scans"
    with TestClient(create_app(DashboardService(state_root=service.state_root))) as client:
        response = client.post(url)
        assert response.status_code == 202
        assert response.json()["state"] == "running"
        assert response.json()["stopping"] is False
        assert client.post(url).status_code == 409
        run_id = response.json()["run_id"]
        assert client.get(url).json()[0]["state"] == "running"
        assert client.post(f"{url}/{run_id}/stop").status_code == 202
    for _ in range(200):
        run = service.list_runs(workspace)[0]
        if run.state != ScanState.RUNNING:
            break
        time.sleep(0.05)
    else:
        pytest.fail("Scan worker did not stop")
    assert run.run_id == run_id
    assert run.state == ScanState.STOPPED


@pytest.mark.parametrize("channel", ["cli", "dashboard"])
def test_retry_only_pending_publications_and_preserve_other_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, channel: str
) -> None:
    service, workspace, workspace_id = _scan_service(tmp_path)
    store = service.run_store
    findings = tuple(replace(_finding(), issue_id=str(number)) for number in range(5))
    linked = ScanJiraResult(
        repository="app",
        finding_id="0",
        status="existing",
        detail="Linked.",
        jira_key="TEST-7",
        jira_url="https://test.atlassian.net/browse/TEST-7",
    )
    run = replace(
        ScanRun.start("retry", 7),
        state=ScanState.COMPLETED_WITH_FAILURES,
        phase="completed",
        findings=findings,
        failures=("Repository other unavailable.", "Jira Bugs: timeout"),
        jira_results=(
            linked,
            ScanJiraResult(repository="app", finding_id="1", status="failed", detail="timeout"),
            ScanJiraResult(repository="app", finding_id="2", status="unknown", detail="timeout"),
        ),
        html_path="report.html",
        hook_results=("notification: sent",),
    )
    store.save(workspace, run)
    store.ignore_finding(workspace, run.run_id, 4)
    publication = _record_jira_publication(monkeypatch)
    with pytest.raises(PreflightError, match="enable"):
        service.retry_publish(workspace_id, run.run_id)
    service.settings_store.save(
        WorkspaceSettings(
            workspace_id, auto_scan=AutoScanSettings(create_jira_bugs=True), jira=_TEST_JIRA
        )
    )
    with pytest.raises(PreflightError, match="snapshots"):
        service.retry_publish(workspace_id, run.run_id)
    snapshot = PreparedWorktree("app", "main", "a" * 40, "a" * 40, "", "", False, False, True)
    store.save_repository_baselines(workspace, run.run_id, {"repositories": [snapshot.to_dict()]})
    with (
        scan_lock(service.state_root, workspace_id),
        pytest.raises(PreflightError, match="running"),
    ):
        service.retry_publish(workspace_id, run.run_id)
    assert not publication
    if channel == "dashboard":
        endpoint = f"/api/workspaces/{workspace_id}/scans/retry/retry-publish"
        with TestClient(create_app(DashboardService(state_root=service.state_root))) as client:
            assert (
                client.post(endpoint, headers={"Origin": "https://other.test"}).status_code == 403
            )
            response = client.post(endpoint)
            assert response.status_code == 200
            assert response.json()["findings"][1]["jira_result"]["jira_key"] == "TEST-1"
            assert not response.json()["can_retry_publish"]
    else:
        monkeypatch.setenv("LUMON_HOME", str(service.state_root))
        response = CliRunner().invoke(
            scan_app,
            ["retry-publish", "--workspace", str(workspace), "--run-id", run.run_id, "--json"],
        )
        assert response.exit_code == 0, response.output
        assert json.loads(response.stdout)["jira_results"][1]["status"] == "created"
    updated = store.load(workspace, run.run_id)
    assert publication == list(findings[1:4])
    assert updated.jira_results[0] == linked
    assert updated == replace(
        run, jira_results=updated.jira_results, failures=("Repository other unavailable.",)
    )
    with pytest.raises(PreflightError):
        service.retry_publish(workspace_id, run.run_id)
    assert len(publication) == 3


def test_webhook_reports_reopened_and_unverified_legacy_issues_without_new_findings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lumon.tools.feishu_webhook import WebhookSendResult

    runner = _FakeRunner(
        review_payload={
            "scan_status": "completed",
            "repositories_scanned": 1,
            "issue_matches": [],
            "issue_reviews": [
                {
                    "repository": "app",
                    "issue_id": "recurs",
                    "status": "open",
                    "fresh": True,
                    "branch": "master",
                    "revision": "a" * 40,
                    "evidence": "Guard was removed.",
                },
                {
                    "repository": "app",
                    "issue_id": "fixed",
                    "status": "resolved",
                    "fresh": True,
                    "branch": "master",
                    "revision": "a" * 40,
                    "evidence": "Guard now blocks the trigger.",
                },
                {
                    "repository": "app",
                    "issue_id": "pending",
                    "status": "unverified",
                    "evidence": "No access to dependency.",
                },
            ],
        }
    )
    service, workspace, workspace_id = _scan_service(tmp_path, runner)
    _configure_app(workspace)
    service.settings_store.save(
        WorkspaceSettings(
            workspace_id, feishu_webhook=FeishuWebhookSettings(True, "https://example.test/hook")
        )
    )
    old = replace(
        ScanRun.start("old", 7),
        state=ScanState.COMPLETED_WITH_FINDINGS,
        findings=(
            replace(_finding(), issue_id="recurs", issue_status="resolved", title="Regression"),
            replace(_finding(), issue_id="pending", severity="Low", title="Pending guard"),
            replace(_finding(), issue_id="fixed", title="Now fixed"),
            replace(_finding(), issue_id="mute", title="Muted bug"),
        ),
        jira_results=(
            ScanJiraResult(
                repository="app",
                finding_id="recurs",
                status="existing",
                detail="Linked.",
                jira_key="TEST-7",
                jira_url="https://test.atlassian.net/browse/TEST-7",
            ),
        ),
    )
    service.run_store.save(workspace, old)
    service.run_store.ignore_finding(workspace, old.run_id, 3)
    sent: list[str] = []

    def send(_url: str, card: Mapping[str, object]) -> WebhookSendResult:
        sent.append(json.dumps(card))
        return WebhookSendResult(True, "sent")

    monkeypatch.setattr(service.webhook_sender, "send_card", send)

    def no_report(_run: ScanRun, _directory: Path) -> ReportResult:
        return ReportResult(None, None)

    monkeypatch.setattr("lumon.scan.service.write_report", no_report)
    result = service.run(workspace_id, force=True)
    assert result.state == ScanState.COMPLETED_WITH_FAILURES
    assert "No access to dependency." in result.failures[0]
    assert len(sent) == 1
    card = sent[0]
    assert '"template": "orange"' in card and '"expanded": false' in card
    assert "No new findings" in card and "No access to dependency." in card
    assert "unchecked" not in card
    assert "Regression" in card and "*(reopened)*" in card and "TEST-7" in card
    assert "Pending guard" in card and "*(not rechecked this run)*" in card
    assert "Now fixed" not in card and "Muted bug" not in card


def test_card_limits_utf8_payload_and_preserves_totals() -> None:
    huge = replace(
        _finding(),
        title="🔥" * 500,
        file="🔥" * 1000,
        code_snippet="🔥" * 12000 + "SNIPPET_END_SENTINEL",
        impact="🔥" * 8000,
        trigger="🔥" * 8000,
        suggestion="🔥" * 8000,
    )
    run = replace(
        ScanRun.start("size", 7),
        state=ScanState.COMPLETED_WITH_FAILURES,
        findings=(huge,) * 30,
        failures=("🔥" * 2000,) * 100,
    )
    content = json.dumps(build_scan_card(run, "fake", (huge,) * 60), ensure_ascii=False)
    assert len(content.encode()) <= 18_000
    assert "30 new findings" in content and "60 previously reported issues" in content
    assert "more unresolved issues" in content and "more new findings" in content
    assert "SNIPPET_END_SENTINEL" not in content
    assert 1 <= content.count("Suggested fix") <= 5
    assert "Failures (100)" in content


@pytest.mark.parametrize(
    ("state", "new", "prior", "unchecked", "color", "status", "headline", "detail"),
    [
        (
            ScanState.COMPLETED,
            0,
            0,
            0,
            "green",
            "✓ Completed",
            "All clear",
            "No new findings or outstanding issues.",
        ),
        (
            ScanState.COMPLETED_WITH_FINDINGS,
            2,
            0,
            0,
            "blue",
            "✓ Completed",
            "2 new findings",
            "1 high · 1 medium",
        ),
        (
            ScanState.COMPLETED,
            0,
            5,
            0,
            "blue",
            "✓ Completed",
            "No new findings",
            "5 issues remain open",
        ),
        (
            ScanState.COMPLETED_WITH_FINDINGS,
            2,
            3,
            0,
            "blue",
            "✓ Completed",
            "2 new findings",
            "5 open in total",
        ),
        (
            ScanState.COMPLETED_WITH_FAILURES,
            1,
            0,
            1,
            "orange",
            "Incomplete",
            "1 new finding",
            "1 repository unchecked",
        ),
        (ScanState.FAILED, 0, 0, 13, "red", "Failed", "No results available", "run the scan again"),
    ],
)
def test_compact_scan_card(
    state: ScanState,
    new: int,
    prior: int,
    unchecked: int,
    color: str,
    status: str,
    headline: str,
    detail: str,
) -> None:
    issue = replace(_finding(), root_cause="Missing guard.")
    findings = (replace(issue, severity="Medium", title="Second issue"), issue)[:new]
    legacy = tuple(replace(issue, title=f"Prior {i}", rechecked_in="sample") for i in range(prior))
    run = replace(
        ScanRun.start("sample", 7),
        state=state,
        repositories_scanned=13 - unchecked,
        repositories_failed=unchecked,
        findings=findings,
        failures=("Repository timeout. token: test-secret",) if unchecked else (),
    )
    raw = json.dumps(build_scan_card(run, "test-model", legacy), ensure_ascii=False)
    card = json.loads(raw)["card"]
    scope = f"{13 - unchecked} of 13" if unchecked else "13"
    assert card["header"]["template"] == color
    assert card["header"]["subtitle"]["content"] == (
        f"{status}   ·   Last 7 days   ·   {scope} repositories"
    )
    elements = card["body"]["elements"]
    assert f"**{headline}**" in elements[0]["content"] and detail in elements[0]["content"]
    assert "test-model" in elements[-1]["content"]
    assert "Preview" not in raw and "test-secret" not in raw and "secret-value" not in raw
    assert ("Repository timeout." in raw) == bool(unchecked)
    assert raw.count("collapsible_panel") == new + prior + int(bool(new and prior))
    assert raw.count('"expanded": true') == 0
    for label in ("Impact", "Trigger", "Cause", "Suggested fix"):
        assert raw.count(f"<font color='grey'>**{label}**</font>") == new + prior
    if new == 2:
        assert raw.index("Confirmed regression") < raw.index("Second issue")
        assert "<text_tag color='red'>High</text_tag>" in raw
        assert "Missing guard." in raw and "src/app.py:10-12" in raw
        assert "Code review only · No runtime test" in raw
    if new and prior:
        group = elements[-3]
        assert group["header"]["title"]["content"] == "**3 previously reported issues**"
        assert [row["tag"] for row in group["elements"]].count("collapsible_panel") == prior


def test_scan_card_preserves_evidence_and_links_without_markdown_injection() -> None:
    issue = replace(_finding(), title="Check <at id=all>all</at>", validation="Reviewed manually.")
    jira = ScanJiraResult(
        repository="app",
        finding_id=issue.issue_id,
        status="created",
        detail="Linked.",
        jira_key="TEST-8",
        jira_url="https://test.atlassian.net/browse/TEST-8",
    )
    run = replace(
        ScanRun.start("evidence", 1),
        state=ScanState.COMPLETED_WITH_FINDINGS,
        repositories_scanned=1,
        findings=(issue,),
        jira_results=(jira,),
    )
    raw = json.dumps(build_scan_card(run, "test-model"), ensure_ascii=False)
    assert "Last day   ·   1 repository" in raw
    assert "[TEST-8](https://test.atlassian.net/browse/TEST-8)" in raw
    assert "<at " not in raw and "Reviewed manually." in raw
    assert "No runtime test" not in raw


def test_scan_card_never_reports_all_clear_without_coverage() -> None:
    run = replace(ScanRun.start("empty", 7), state=ScanState.COMPLETED)
    raw = json.dumps(build_scan_card(run, "test-model"))
    assert "No repositories scanned" in raw and "All clear" not in raw
