"""Maintenance must not modify active work, credentials, or deduplication state."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from lumon.agents.agent.model import InboundMessage
from lumon.agents.agent.session_store import AgentSessionStore
from lumon.auto_test.model import Artifact, JiraReceipt
from lumon.auto_test.model import TestRun as Receipt
from lumon.auto_test.store import RunStore
from lumon.auto_test.store import test_worker_lock as worker_lock
from lumon.cli.app import main
from lumon.delivery.model import (
    DeliveryActivity,
    DeliveryPoll,
    DeliveryPollState,
    DeliveryRun,
    DeliveryState,
)
from lumon.delivery.store import DeliveryRunStore
from lumon.errors import PreflightError
from lumon.flows.store import FlowRunStore
from lumon.maintenance.home import clean_home
from lumon.maintenance.workspace import clean_workspace
from lumon.scan.model import ScanRun, ScanState
from lumon.scan.store import ScanRunStore
from lumon.skills.installer import SkillInstaller
from lumon.workspace.initializer import WorkspaceInitializer
from lumon.workspace.model import InitRequest
from lumon.workspace.registry import WorkspaceRegistry
from lumon.workspace.settings import WorkspaceSettingsStore

NOW = datetime(2026, 12, 15, tzinfo=UTC)
OLD = NOW - timedelta(days=200)


@pytest.fixture
def lab(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[WorkspaceRegistry, Path, UUID]:
    registry = WorkspaceRegistry(tmp_path / "state")
    workspace = tmp_path / "workspace"
    WorkspaceInitializer(
        skill_installer=SkillInstaller(tmp_path / "skills"), registry=registry
    ).initialize(InitRequest(workspace))
    assert not (Path.home() / ".lumon").exists()
    monkeypatch.setenv("LUMON_HOME", str(registry.layout.root))
    return registry, workspace, registry.list()[0].workspace_id


def age(*paths: Path) -> None:
    for path in paths:
        os.utime(path, (OLD.timestamp(), OLD.timestamp()))


def test_home_preview_is_read_only_and_apply_preserves_unknown_state(
    lab: tuple[WorkspaceRegistry, Path, UUID], capsys: pytest.CaptureFixture[str]
) -> None:
    registry, _, owner = lab
    settings = WorkspaceSettingsStore()
    root = registry.layout.root
    assert not settings.path_for(uuid4()).exists()
    empty = registry.layout.profiles / str(uuid4())
    empty.mkdir()
    orphan, custom, extra = uuid4(), uuid4(), uuid4()
    for key in (orphan, custom, extra):
        settings.ensure(key)
    with settings.path_for(custom).open("a") as f:
        f.write("# unknown private field\n")
    settings.path_for(extra).with_name("test-data").mkdir()
    for key in (owner, orphan, custom, extra):
        path = settings.path_for(key)
        age(path, path.parent)
    age(empty)
    (registry.layout.profiles / str(uuid4())).symlink_to(empty, target_is_directory=True)
    logs = root / "logs"
    logs.mkdir()
    large = logs / f"delivery-{owner}.log"
    large.write_bytes(b"x" * (9 * 1024 * 1024))
    expired = logs / f"scan-{owner}.error.log"
    expired.write_bytes(b"old")
    snapshots = root / "codex-agent" / "shell_snapshots"
    snapshots.mkdir(parents=True)
    auth = snapshots.parent / "auth.json"
    snapshot = snapshots / f"{uuid4()}.sh"
    for path in (auth, snapshot, logs / "unknown.log"):
        path.write_bytes(b"keep private")
        age(path)
    (snapshots / f"{uuid4()}.sh").symlink_to(auth)
    age(expired)
    before = set(root.rglob("*"))
    assert main(["cleanup"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview == {
        "mode": "preview",
        "orphan_profiles": 2,
        "scheduler_logs": 2,
        "codex_cache": 1,
        "session_payloads": 0,
    }
    assert set(root.rglob("*")) == before
    assert main(["cleanup", "--apply"]) == 0
    assert not empty.exists() and not settings.path_for(orphan).parent.exists()
    assert not expired.exists() and not snapshot.exists()
    assert large.stat().st_size == 1024 * 1024
    assert auth.is_file() and (logs / "unknown.log").is_file()
    assert all(settings.path_for(key).is_file() for key in (owner, custom, extra))
    assert not any(clean_home(registry, datetime.now(UTC), apply=True).values())


def test_missing_registry_and_symlinks_never_authorize_profile_deletion(tmp_path: Path) -> None:
    registry = WorkspaceRegistry(tmp_path)
    folder = registry.layout.profiles / str(uuid4())
    folder.mkdir(parents=True)
    age(folder)
    assert clean_home(registry, NOW, apply=True)["orphan_profiles"] == 0
    registry.layout.registry.write_text("schema_version=1\n")
    target = tmp_path / "target"
    target.write_text("unknown")
    (folder / "config.toml").symlink_to(target)
    age(folder)
    assert clean_home(registry, NOW, apply=True)["orphan_profiles"] == 0
    assert target.is_file() and folder.is_dir()
    registry.layout.registry.write_text("schema_version=22")
    with pytest.raises(PreflightError):
        clean_home(registry, NOW, apply=True)


def test_session_compaction_preserves_pending_messages_and_duplicate_guard(tmp_path: Path) -> None:
    registry = WorkspaceRegistry(tmp_path)
    sessions = AgentSessionStore(tmp_path, now=lambda: OLD)
    message = InboundMessage(
        "event", "id", "chat", "p2p", "whole message", "sender", "user", request_text="request"
    )
    for key in ("done", "queued", "paused", "bound"):
        current = replace(message, event_id=key, chat_id=key)
        assert sessions.claim_event(key, current)
        if key != "queued":
            sessions.mark_event_status(key, "succeeded")
        session = sessions.get_or_create_session(current)
        if key == "bound":
            sessions.bind_agent_session(session.session_id, "provider")
        if key == "paused":
            sessions.request_write_control(session.session_id, key, pause=True)
    before = set(tmp_path.iterdir())
    assert clean_home(registry, NOW, apply=False)["session_payloads"] == 1
    assert set(tmp_path.iterdir()) == before
    assert clean_home(registry, NOW, apply=True)["session_payloads"] == 1
    assert clean_home(registry, NOW, apply=True)["session_payloads"] == 0
    assert sessions.recover_pending() == (replace(message, event_id="queued", chat_id="queued"),)
    assert not sessions.claim_event("done", replace(message, chat_id="done"))


def test_workspace_expiry_and_worker_exclusion(lab: tuple[WorkspaceRegistry, Path, UUID]) -> None:
    registry, workspace, owner = lab
    runs = RunStore(workspace)
    completed = Receipt(
        run_id=uuid4(),
        workspace_id=owner,
        jira_site="test.atlassian.net",
        issue_key="TEST-1",
        issue_title="First",
        started_at=OLD,
        finished_at=OLD,
        status="completed",
        jira=JiraReceipt(status="published", done_confirmed=True),
        workbook=Artifact(filename="test.xlsx", kind="workbook", size=4),
    )
    protected = (
        completed.model_copy(update={"run_id": uuid4(), "status": "running"}),
        completed.model_copy(update={"run_id": uuid4(), "status": "interrupted"}),
        completed.model_copy(update={"run_id": uuid4(), "jira": JiraReceipt(status="partial")}),
        completed.model_copy(update={"run_id": uuid4(), "workspace_id": uuid4()}),
    )
    for run in (completed, *protected):
        runs.save(run)
        evidence = runs.directory(run.run_id) / "evidence"
        evidence.mkdir()
        (evidence / "test.xlsx").write_bytes(b"1234")
        (evidence / "other.txt").write_bytes(b"keep")
    scans = ScanRunStore()
    scan = replace(
        ScanRun.start("scan", 7),
        started_at=OLD,
        finished_at=OLD,
        state=ScanState.COMPLETED,
        html_path="report.html",
    )
    scans.save(workspace, scan)
    scans.save(workspace, replace(scan, run_id="active", state=ScanState.RUNNING))
    for key in ("scan", "active"):
        (scans.path_for(workspace, key) / "report.html").write_text("report")
    with worker_lock(registry.layout.root, owner):
        with pytest.raises(PreflightError, match="running"):
            clean_workspace(registry, owner, NOW, apply=True)
    counts = clean_workspace(registry, owner, NOW, apply=False)
    assert counts["scan_reports"] == counts["test_files"] == 1
    assert runs.artifact(completed.run_id, "test.xlsx")[1].is_file()
    assert counts == clean_workspace(registry, owner, NOW, apply=True)
    assert scans.load(workspace, "scan").html_path is None
    assert scans.artifact_path(workspace, "active", "html").is_file()
    assert runs.load(completed.run_id).evidence_expired
    assert (runs.directory(completed.run_id) / "evidence" / "other.txt").exists()
    assert not (runs.directory(completed.run_id) / "evidence" / "test.xlsx").exists()
    for receipt in protected:
        assert runs.artifact(receipt.run_id, "test.xlsx")[1].exists()
    assert len(runs.list()) == 5
    assert not any(clean_workspace(registry, owner, NOW, apply=True).values())


def test_flow_retention_and_legacy_polls(lab: tuple[WorkspaceRegistry, Path, UUID]) -> None:
    registry, workspace, owner = lab
    store = DeliveryRunStore()
    flow = FlowRunStore(workspace, "sample")
    for index in range(54):
        start = OLD + timedelta(minutes=index)
        poll = DeliveryPoll(uuid4().hex, owner, DeliveryPollState.IDLE, start, finished_at=start)
        store.save_poll(workspace, poll)
        if index == 0:
            (store.path_for(workspace, poll.run_id) / "unexpected").touch()
        if index == 1:
            run = DeliveryRun.claim(
                "claim", "TEST-1", "First", workspace_id=owner, poll_id=poll.run_id
            )
            store.save(workspace, replace(run, state=DeliveryState.COMPLETED, finished_at=OLD))
            store.record_activity(workspace, "claim", DeliveryActivity(OLD, "work", "test"))
            age(store.path_for(workspace, "claim") / "activity.json")
        started = flow.start()
        if index:
            flow.finish(started, output="done")
    latest = flow.latest()
    counts = clean_workspace(registry, owner, datetime.now(UTC) + timedelta(days=100), apply=True)
    assert counts["idle_polls"] == 2 and counts["delivery_logs"] == 1
    assert len(store.list_polls(workspace)) == 52 and len(store.list(workspace)) == 1
    assert flow.latest() == latest and counts["flow_receipts"] == 3
    assert len(tuple(flow.directory.glob("*.json"))) == 51
    with pytest.raises(PreflightError):
        clean_workspace(registry, uuid4(), NOW, apply=True)
    (workspace / "lumon" / "manifest.json").write_text("{}")
    with pytest.raises(PreflightError):
        clean_workspace(registry, owner, NOW, apply=True)


def test_only_one_shot_workers_use_ephemeral_sessions(tmp_path: Path) -> None:
    from lumon.agents.agent.runner import CodexAgentRunner, create_agent_runner

    disposable = create_agent_runner(codex_home=tmp_path, ephemeral=True)
    resumable = create_agent_runner(codex_home=tmp_path)
    assert isinstance(disposable, CodexAgentRunner)
    assert isinstance(resumable, CodexAgentRunner)
    assert "--ephemeral" in disposable.tool.build_command(tmp_path)
    assert "--ephemeral" not in resumable.tool.build_command(tmp_path)
    assert "--ephemeral" not in disposable.tool.build_command(tmp_path, "session")


def test_archive_cleanup_preserves_receipt_and_unlisted_files(
    lab: tuple[WorkspaceRegistry, Path, UUID],
) -> None:
    registry, workspace, owner = lab
    runs = RunStore(workspace)
    run = Receipt(
        run_id=uuid4(),
        workspace_id=owner,
        jira_site="test.atlassian.net",
        issue_key="TEST-1",
        issue_title="Archived",
        started_at=OLD,
        finished_at=OLD,
        status="completed",
        jira=JiraReceipt(status="published", done_confirmed=True),
    )
    runs.save(run)
    (runs.directory(run.run_id) / "run.log").write_text("old")
    runs.archive_issue(run, (run.run_id,))
    archived = next((runs.root.parent / "test-archive" / run.issue_key).iterdir()) / str(run.run_id)
    (archived / "keep").touch()
    assert clean_workspace(registry, owner, NOW, apply=True)["test_files"] == 1
    assert not (archived / "run.log").exists()
    assert (archived / "run.json").exists() and (archived / "keep").exists()
