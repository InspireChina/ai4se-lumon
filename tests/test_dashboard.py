"""HTTP contract tests for the local Dashboard."""

from __future__ import annotations

import fcntl
import json
import os
import socket
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.request import Request
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from lumon.agents.agent.config import AgentConfig, AgentConfigStore
from lumon.agents.agent.model import AgentRunResult, InboundMessage, Message
from lumon.agents.agent.planning import planning_briefs
from lumon.agents.agent.session_store import AgentSessionStore
from lumon.auto_test.config import PlatformEnvironment, PlatformProfile
from lumon.auto_test.model import (
    AcceptanceReport,
    Case,
    CaseResult,
    PreflightCheck,
    PreflightReport,
    Step,
)
from lumon.auto_test.model import TestRun as AutoTestReceipt
from lumon.auto_test.service import AutoTestService
from lumon.dashboard.routes import create_app
from lumon.dashboard.server import DashboardServer, create_dashboard_app, select_port
from lumon.dashboard.service import DashboardService
from lumon.errors import AgentRuntimeError, PreflightError
from lumon.flows.catalog import FlowCatalog
from lumon.scan.model import IssueReviewStatus, ScanFinding, ScanIssueReview, ScanRun, ScanState
from lumon.scan.store import ScanRunStore
from lumon.skills.installer import SkillInstaller
from lumon.skills.manager import CodexSkillManager, SkillInventory, WorkspaceSkill
from lumon.skills.settings import WorkspaceSkillSettings
from lumon.tools.codex_mcp import (
    CodexMcpManager,
    McpDiscovery,
    McpInventory,
    McpNewServer,
    McpServer,
)
from lumon.tools.codex_models import CodexModel
from lumon.tools.codex_status import CodexCliUpdateChecker
from lumon.tools.feishu_directory import FeishuDirectory, FeishuDisplayNames
from lumon.tools.feishu_webhook import FeishuWebhookSender
from lumon.version import __version__
from lumon.workspace.initializer import WorkspaceInitializer
from lumon.workspace.model import InitRequest
from lumon.workspace.registry import WorkspaceRegistry
from lumon.workspace.settings import (
    AutoDeliverySettings,
    AutoScanSettings,
    FlowScheduleSettings,
    WorkspaceSettingsStore,
)


class _NoopDeliveryScheduler:
    def apply(
        self,
        workspace: Path,
        workspace_id: UUID,
        settings: AutoDeliverySettings,
    ) -> None:
        del workspace, workspace_id, settings


class _NoopScanScheduler:
    def apply(
        self,
        workspace: Path,
        workspace_id: UUID,
        settings: AutoScanSettings,
    ) -> None:
        del workspace, workspace_id, settings


class _RecordingFlowScheduler:
    def __init__(self) -> None:
        self.calls: list[FlowScheduleSettings] = []

    def apply(
        self,
        workspace: Path,
        workspace_id: UUID,
        schedule: FlowScheduleSettings,
    ) -> None:
        del workspace, workspace_id
        self.calls.append(schedule)


class _RecordingDeliveryScheduler:
    def __init__(self) -> None:
        self.calls: list[AutoDeliverySettings] = []
        self.fail = False

    def apply(
        self,
        workspace: Path,
        workspace_id: UUID,
        settings: AutoDeliverySettings,
    ) -> None:
        del workspace, workspace_id
        self.calls.append(settings)
        if self.fail:
            raise PreflightError("scheduler test failure")


class _RecordingScanScheduler:
    def __init__(self) -> None:
        self.calls: list[AutoScanSettings] = []
        self.fail = False

    def apply(
        self,
        workspace: Path,
        workspace_id: UUID,
        settings: AutoScanSettings,
    ) -> None:
        del workspace, workspace_id
        self.calls.append(settings)
        if self.fail:
            raise PreflightError("scheduler test failure")


def _flow_content(
    flow_id: str = "dashboard-flow",
    brief: str = "Handle a dashboard request.",
    *,
    enabled: bool = True,
) -> str:
    enabled_value = "true" if enabled else "false"
    return (
        "---\n"
        f'id = "{flow_id}"\n'
        'name = "Dashboard flow"\n'
        f"enabled = {enabled_value}\n"
        f'brief = "{brief}"\n'
        "---\n\n"
        "# Dashboard flow\n\n"
        "Follow the dashboard flow.\n"
    )


def _capability_content(
    capability_id: str = "dashboard-capability",
    *,
    enabled: bool = True,
    brief: str = "Handle a dashboard capability.",
) -> str:
    enabled_value = "true" if enabled else "false"
    return (
        "---\n"
        f'id = "{capability_id}"\n'
        'name = "Dashboard capability"\n'
        f"enabled = {enabled_value}\n"
        f'brief = "{brief}"\n'
        "---\n\n"
        "# Dashboard capability\n\n"
        "Follow the dashboard capability.\n"
    )


class _Response:
    status = 200

    def read(self, amount: int = -1) -> bytes:
        del amount
        return b'{"code": 0}'

    def close(self) -> None:
        pass


def _opener(request: Request, timeout: float) -> _Response:
    del request, timeout
    return _Response()


def _service(
    tmp_path: Path,
    folder_picker: Callable[[], Path | None] | None = None,
    flow_scheduler: _RecordingFlowScheduler | None = None,
    model_loader: Callable[[], Awaitable[tuple[CodexModel, ...]]] | None = None,
    codex_update_checker: CodexCliUpdateChecker | None = None,
    mcp_manager: CodexMcpManager | None = None,
    skill_manager: CodexSkillManager | None = None,
) -> DashboardService:
    state_root = tmp_path / "user-state"
    registry = WorkspaceRegistry(state_root)
    settings = WorkspaceSettingsStore(state_root)
    initializer = WorkspaceInitializer(
        skill_installer=SkillInstaller(tmp_path / "skills"),
        registry=registry,
        settings_store=settings,
    )
    return DashboardService(
        registry=registry,
        settings_store=settings,
        initializer=initializer,
        webhook_sender=FeishuWebhookSender(opener=_opener),
        folder_picker=folder_picker,
        delivery_scheduler=_NoopDeliveryScheduler(),
        scan_scheduler=_NoopScanScheduler(),
        flow_scheduler=flow_scheduler or _RecordingFlowScheduler(),
        model_loader=model_loader,
        codex_update_checker=codex_update_checker,
        mcp_manager=mcp_manager,
        skill_manager=skill_manager,
    )


def _client(service: DashboardService) -> TestClient:
    return TestClient(create_app(service))


def _static_client(service: DashboardService, static_dir: Path) -> TestClient:
    return TestClient(create_dashboard_app(service, static_dir=static_dir))


def test_skill_api_uses_workspace_scope_and_rejects_foreign_origin(tmp_path: Path) -> None:
    class FakeManager(CodexSkillManager):
        def __init__(self) -> None:
            self.calls: list[tuple[object, ...]] = []

        async def inventory(self, workspace: Path, workspace_id: UUID) -> SkillInventory:
            self.calls.append(("list", workspace, workspace_id))
            return SkillInventory(
                (
                    WorkspaceSkill(
                        "id", "jira", "Jira help", "/user/jira/SKILL.md", "user", True, True
                    ),
                ),
                0,
            )

        async def set_enabled(
            self, workspace: Path, workspace_id: UUID, skill_id: str, enabled: bool
        ) -> None:
            self.calls.append(("set", workspace, workspace_id, skill_id, enabled))

    manager = FakeManager()
    service = _service(tmp_path, skill_manager=manager)
    client = _client(service)
    client.base_url = "http://127.0.0.1:15778"
    workspace = tmp_path / "workspace"
    workspace_id = client.post(
        "/api/workspaces/initialize", json={"path": str(workspace), "repositories": []}
    ).json()["workspace_id"]
    url = f"/api/workspaces/{workspace_id}/skills"
    response = client.get(url)
    assert response.status_code == 200
    assert response.json()["skills"][0]["name"] == "jira"
    assert response.headers["cache-control"] == "no-store"
    assert client.put(f"{url}/id", json={"enabled": False}).status_code == 204
    assert manager.calls[-1] == ("set", workspace, UUID(workspace_id), "id", False)
    assert (
        client.put(
            f"{url}/id", json={"enabled": True}, headers={"Origin": "https://evil.example"}
        ).status_code
        == 403
    )


def _planning_manager(tmp_path: Path) -> CodexSkillManager:
    story = "lumon-story-planning"
    technical = "lumon-technical-planning"
    root = tmp_path / "skills"
    state = tmp_path / "user-state"

    class Manager(CodexSkillManager):
        async def inventory(self, workspace: Path, workspace_id: UUID) -> SkillInventory:
            disabled = self.settings.load(workspace_id)
            skills: list[WorkspaceSkill] = []
            for name in (story, technical):
                path = str(root / name / "SKILL.md")
                skills.append(
                    WorkspaceSkill(f"id-{name}", name, "", path, "user", path not in disabled, True)
                )
            return SkillInventory(tuple(skills), 0)

    return Manager(binary="fake-codex", settings=WorkspaceSkillSettings(state))


def test_planning_schedule_is_opt_in_and_stops_with_the_skill(tmp_path: Path) -> None:
    scheduler = _RecordingFlowScheduler()
    service = _service(
        tmp_path, skill_manager=_planning_manager(tmp_path), flow_scheduler=scheduler
    )
    client = _client(service)
    workspace_id = client.post(
        "/api/workspaces/initialize",
        json={"path": str(tmp_path / "workspace"), "repositories": []},
    ).json()["workspace_id"]
    base = f"/api/workspaces/{workspace_id}"
    plans = f"{base}/flows"

    def documents() -> list[dict[str, object]]:
        return [
            client.get(f"{plans}/{item['flow_id']}").json() for item in client.get(plans).json()
        ]

    story, technical = documents()
    assert isinstance(story["flow_id"], str)
    assert not story["schedule_enabled"] and not technical["schedule_enabled"]
    assert not scheduler.calls
    url = f"{base}/flows/{story['flow_id']}/schedule"
    cron = "0 9 * * 1-5"
    payload = {"enabled": True, "schedule_expression": cron}
    assert (
        client.put(url, json=payload, headers={"Origin": "https://evil.example"}).status_code == 403
    )
    response = client.put(url, json=payload)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["schedule_enabled"]
    assert scheduler.calls == [FlowScheduleSettings(story["flow_id"], True, cron)]
    saved, unchanged = documents()
    assert saved["schedule_enabled"] and saved["schedule_expression"] == cron
    assert unchanged == technical
    assert client.get(f"{base}/overview").json()["workflow_schedules"] == [
        {"flow_id": story["flow_id"], "name": "Story Planning", **payload}
    ]
    assert client.put(url, json={**payload, "schedule_expression": "bad"}).is_error
    assert documents()[0] == saved
    switch = f"{base}/skills/id-{story['flow_id']}"
    assert client.put(switch, json={"enabled": False}).status_code == 204
    assert not scheduler.calls[-1].enabled
    assert client.put(url, json=payload).is_error
    assert client.put(switch, json={"enabled": True}).status_code == 204
    restored = documents()[0]
    assert not restored["schedule_enabled"] and restored["schedule_expression"] == cron
    assert restored["path"] == "lumon/flows/lumon-story-planning.md"


def test_planning_schedule_is_restored_if_disabling_skill_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _planning_manager(tmp_path)
    scheduler = _RecordingFlowScheduler()
    client = _client(_service(tmp_path, skill_manager=manager, flow_scheduler=scheduler))
    workspace_id = client.post(
        "/api/workspaces/initialize",
        json={"path": str(tmp_path / "workspace"), "repositories": []},
    ).json()["workspace_id"]
    base = f"/api/workspaces/{workspace_id}"
    plan = client.get(f"{base}/flows/lumon-technical-planning").json()
    schedule = FlowScheduleSettings(plan["flow_id"], True, "0 7 * * *")
    response = client.put(
        f"{base}/flows/{plan['flow_id']}/schedule",
        json={"enabled": True, "schedule_expression": schedule.schedule_expression},
    )
    assert response.status_code == 200

    def fail_save(*_: object) -> None:
        raise PreflightError("Cannot save Skill settings.")

    monkeypatch.setattr(manager.settings, "set_enabled", fail_save)
    response = client.put(f"{base}/skills/id-{plan['flow_id']}", json={"enabled": False})
    assert response.is_error
    assert scheduler.calls == [schedule, replace(schedule, enabled=False), schedule]
    restored = client.get(f"{base}/flows/lumon-technical-planning").json()
    assert restored["enabled"] and restored["schedule_enabled"]


def test_planning_workflows_edit_and_delete_independently_of_skills_and_capabilities(
    tmp_path: Path,
) -> None:
    story = "lumon-story-planning"
    technical = "lumon-technical-planning"
    root = tmp_path / "skills"
    state = tmp_path / "user-state"
    client = _client(_service(tmp_path, skill_manager=_planning_manager(tmp_path)))
    client.base_url = "http://127.0.0.1:15778"

    def initialize(workspace: Path) -> str:
        response = client.post(
            "/api/workspaces/initialize", json={"path": str(workspace), "repositories": []}
        )
        return str(response.json()["workspace_id"])

    workspace = tmp_path / "workspace"
    workspace_id = initialize(workspace)
    other_id = initialize(tmp_path / "other")
    base = f"/api/workspaces/{workspace_id}"
    url = f"{base}/flows"
    capability = f"{base}/capabilities"
    assert client.post(capability, json={"content": _capability_content(story)}).status_code == 201
    before = client.get(capability).json()
    entries = client.get(url).json()
    assert [item["flow_id"] for item in entries] == [story, technical]
    skill = root / story / "SKILL.md"
    original = skill.read_bytes()
    document = client.get(f"{url}/{story}").json()
    assert document["path"] == f"lumon/flows/{story}.md"
    assert document["content"] == (workspace / document["path"]).read_text()
    edited = document["content"].replace("enabled = true", "enabled = false") + "\nCustom step."
    response = client.put(f"{url}/{story}", json={"content": edited})
    assert response.status_code == 200
    assert client.get(f"{url}/{story}").json()["content"] == edited
    assert not client.get(url).json()[0]["enabled"]
    assert client.get(f"{base}/skills").json()["skills"][0]["enabled"]
    assert client.get(f"/api/workspaces/{other_id}/flows/{story}").json()["enabled"]
    briefs = planning_briefs(
        FlowCatalog(workspace).discover(),
        skills_root=root,
        state_root=state,
        workspace_id=UUID(workspace_id),
    )
    assert [brief.flow_id for brief in briefs] == [technical]
    assert client.delete(f"{url}/{story}").is_success
    assert [item["flow_id"] for item in client.get(url).json()] == [technical]
    assert client.get(f"{url}/{story}").status_code >= 400
    assert skill.read_bytes() == original
    assert client.get(capability).json() == before


def test_planning_migration_keeps_old_schedule_and_respects_renames(tmp_path: Path) -> None:
    scheduler = _RecordingFlowScheduler()
    service = _service(
        tmp_path, skill_manager=_planning_manager(tmp_path), flow_scheduler=scheduler
    )
    client = _client(service)
    workspace = tmp_path / "older"
    workspace_id = UUID(
        client.post(
            "/api/workspaces/initialize", json={"path": str(workspace), "repositories": []}
        ).json()["workspace_id"]
    )
    name = "lumon-story-planning"
    catalog = FlowCatalog(workspace)
    catalog.delete(name)
    catalog.delete("lumon-technical-planning")
    (catalog.layout.flows_dir / ".planning-workflows-v1").unlink()
    schedule = FlowScheduleSettings(name, True, "0 10 * * *", skill_backed=True)
    settings = service.settings_store.load(workspace_id)
    service.settings_store.save(replace(settings, flow_schedules=(schedule,)))
    base = f"/api/workspaces/{workspace_id}"
    assert len(client.get(f"{base}/flows").json()) == 2
    url = f"{base}/flows/{name}"
    doc = client.get(url).json()
    assert doc["schedule_enabled"]
    assert doc["schedule_expression"] == schedule.schedule_expression
    assert not scheduler.calls
    renamed = doc["content"].replace(f'id = "{name}"', 'id = "design-story"')
    response = client.put(url, json={"content": renamed})
    assert response.json()["schedule_enabled"]
    assert response.json()["path"] == "lumon/flows/design-story.md"
    assert not scheduler.calls[-1].skill_backed
    assert len(client.get(f"{base}/flows").json()) == 2
    assert client.put(f"{base}/skills/id-{name}", json={"enabled": False}).is_success
    assert scheduler.calls[-1].flow_id == "design-story"
    assert not scheduler.calls[-1].enabled


def test_mcp_api_is_scoped_and_rejects_foreign_origins(tmp_path: Path) -> None:
    class FakeManager(CodexMcpManager):
        def __init__(self) -> None:
            self.calls: list[tuple[object, ...]] = []

        async def list_servers(self, workspace: Path) -> McpInventory:
            self.calls.append(("list", workspace))
            return McpInventory(
                (
                    McpServer("figma", True, "http", "unknown", "user", True),
                    McpServer(
                        "lumon_github_example",
                        True,
                        "stdio",
                        "unsupported",
                        "workspace",
                        False,
                        workspace_host="team.ghe.com",
                    ),
                ),
                "v1",
            )

        async def discover(self, workspace: Path, name: str) -> McpDiscovery:
            self.calls.append(("discover", workspace, name))
            return McpDiscovery("oAuth", None, ("read_design",), False, 1)

        async def add(
            self, workspace: Path, server: McpNewServer, *, expected_version: str | None
        ) -> None:
            self.calls.append(("add", workspace, server.name, expected_version))

        async def set_enabled(
            self, workspace: Path, name: str, enabled: bool, *, expected_version: str | None
        ) -> None:
            self.calls.append(("set", workspace, name, enabled, expected_version))

        async def remove(self, workspace: Path, name: str, *, expected_version: str | None) -> None:
            self.calls.append(("remove", workspace, name, expected_version))

    manager = FakeManager()
    service = _service(tmp_path, mcp_manager=manager)
    client = _client(service)
    client.base_url = "http://127.0.0.1:15778"
    workspace = tmp_path / "mcp-workspace"
    workspace_id = client.post(
        "/api/workspaces/initialize", json={"path": str(workspace), "repositories": []}
    ).json()["workspace_id"]
    url = f"/api/workspaces/{workspace_id}/mcp"
    response = client.get(url)
    assert response.status_code == 200
    assert response.json()["servers"][0]["name"] == "figma"
    assert response.json()["servers"][1]["source"] == "workspace"
    assert response.json()["servers"][1]["workspace_host"] == "team.ghe.com"
    assert response.json()["servers"][1]["manageable"] is False
    assert response.headers["cache-control"] == "no-store"
    assert (
        client.post(f"{url}/figma/discover", headers={"Origin": "https://evil.example"}).status_code
        == 403
    )
    assert (
        client.put(
            f"{url}/figma",
            headers={"Origin": "https://evil.example"},
            json={"enabled": False, "expected_version": "v1"},
        ).status_code
        == 403
    )
    assert not any(call[0] in {"discover", "set"} for call in manager.calls)
    assert client.post(
        f"{url}/figma/discover", headers={"Origin": "http://127.0.0.1:15778"}
    ).json()["tools"] == ["read_design"]
    assert (
        client.put(f"{url}/figma", json={"enabled": False, "expected_version": "v1"}).status_code
        == 204
    )
    assert ("set", workspace, "figma", False, "v1") in manager.calls
    assert (
        client.post(
            url,
            json={
                "name": "docs",
                "transport": "http",
                "url": "https://example.com/mcp",
                "expected_version": "v1",
            },
        ).status_code
        == 204
    )
    assert ("add", workspace, "docs", "v1") in manager.calls
    assert client.post(f"{url}/figma/remove", json={"expected_version": "v1"}).status_code == 204
    assert ("remove", workspace, "figma", "v1") in manager.calls


def test_empty_registry_exposes_onboarding_state(tmp_path: Path) -> None:
    client = _client(_service(tmp_path))

    assert client.get("/api/health").json()["ok"] is True
    assert client.get("/api/bootstrap").json() == {
        "version": __version__,
        "workspace_count": 0,
        "has_workspaces": False,
    }
    assert client.get("/api/workspaces").json() == []


@pytest.mark.parametrize("chat_type", ["p2p", "group"])
def test_chat_history_http_contract_is_read_only_and_workspace_scoped(
    tmp_path: Path, chat_type: str
) -> None:
    service = _service(tmp_path)
    _, registration = service.initialize_workspace(tmp_path / "workspace", None, ())
    workspace_id = registration.workspace_id
    client = _client(service)
    base = f"/api/workspaces/{workspace_id}/conversations"
    assert client.get(base).json() == {"items": [], "total": 0}
    assert not (service.registry.layout.root / "agent.sqlite3").exists()
    store = AgentSessionStore(service.registry.layout.root)
    message = InboundMessage(
        event_id="event-one",
        message_id="message-one",
        chat_id="chat-one",
        chat_type=chat_type,
        text="password=secret-test-value",
        sender_id="user-one",
        sender_type="user",
    )
    session = store.get_or_create_session(message)
    assert store.claim_event(message.event_id, message)
    store.record_message(
        Message(
            conversation_key=message.conversation_key,
            direction="inbound",
            text=message.text,
            created_at="2026-09-30T04:00:00Z",
            message_id=message.message_id,
            session_id=session.session_id,
        )
    )
    store.attach_workspace(message.event_id, workspace_id)
    store.record_result(
        AgentRunResult(
            run_id="failed-run",
            event_id=message.event_id,
            conversation_key=message.conversation_key,
            status="failed",
            started_at="2026-09-30T04:00:00Z",
            ended_at="2026-09-30T04:01:00Z",
            workspace_id=workspace_id,
            session_id=session.session_id,
            error_code="agent_failed",
            prompt_text="PRIVATE RAW PROMPT",
            failure_diagnostic="PRIVATE DIAGNOSTIC",
            trace_url="https://cloud.langfuse.com/project/test-project/traces/" + "a" * 32,
        )
    )
    snapshot = store.path.read_bytes()

    kind = "direct" if chat_type == "p2p" else "group"
    listed = client.get(base, params={"kind": kind, "search": "user-one"})
    assert listed.status_code == 200
    assert listed.headers["cache-control"] == "no-store"
    assert listed.json()["total"] == 1
    assert listed.json()["items"][0]["status"] == "failed"
    assert listed.json()["items"][0]["duration_seconds"] == 60
    assert listed.json()["items"][0]["output_preview"] == ""
    assert listed.json()["items"][0]["chat_name"] is None
    assert listed.json()["items"][0]["sender_name"] is None
    assert listed.json()["items"][0]["trace_url"] == (
        "https://cloud.langfuse.com/project/test-project/traces/" + "a" * 32
    )

    lookups: list[tuple[tuple[str, ...], tuple[str, ...]]] = []

    def resolve_names(
        app_id: str, secret: str, chats: tuple[str, ...], users: tuple[str, ...]
    ) -> FeishuDisplayNames:
        assert app_id == "cli_test" and secret == "test-secret"
        lookups.append((chats, users))
        return FeishuDisplayNames(
            chat_names={"chat-one": "MBPass Engineering"} if chats else {},
            user_names={"user-one": "Alice Li"},
        )

    service.feishu_directory = FeishuDirectory(lookup=resolve_names)
    service.agent_config_store.save(
        AgentConfig(feishu_app_id="cli_test", feishu_app_secret="test-secret")
    )
    named = client.get(base)
    assert named.status_code == 200
    assert named.json()["items"][0]["sender_name"] == "Alice Li"
    assert named.json()["items"][0]["chat_name"] == (
        "MBPass Engineering" if chat_type == "group" else None
    )
    expected_lookup = (("chat-one",) if chat_type == "group" else (), ("user-one",))
    assert lookups == [expected_lookup]
    assert "test-secret" not in named.text
    detail = client.get(f"{base}/failed-run")
    assert detail.status_code == 200
    assert detail.headers["cache-control"] == "no-store"
    assert detail.json() == {
        "run_id": "failed-run",
        "input_text": "password=[REDACTED]",
        "output_text": "",
    }
    assert "PRIVATE" not in detail.text and "secret-test-value" not in detail.text
    assert lookups == [expected_lookup]
    assert client.get(f"{base}/{session.session_id}").status_code == 404
    assert "secret-test-value" not in listed.text
    assert "PRIVATE" not in listed.text
    assert "prompt_text" not in listed.text
    assert "failure_diagnostic" not in listed.text
    assert client.get(f"{base}/{uuid4()}").status_code == 404
    assert client.get(f"/api/workspaces/{uuid4()}/conversations").status_code == 404
    assert client.get(f"/api/workspaces/{uuid4()}/conversations/failed-run").status_code == 404
    assert lookups == [expected_lookup]
    for parameters in (
        {"limit": 0},
        {"limit": 51},
        {"offset": -1},
        {"offset": 10**30},
        {"kind": "invalid"},
        {"search": "x" * 201},
    ):
        assert client.get(base, params=parameters).status_code == 422
    assert client.post(base, json={}).status_code == 405
    assert store.path.read_bytes() == snapshot


def test_agent_settings_are_available_with_safe_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    client = _client(_service(tmp_path))

    response = client.get("/api/agent/settings")

    assert response.status_code == 200
    assert response.json() == {
        "daemon_pid": None,
        "daemon_running": False,
        "enabled": False,
        "default_workspace_id": None,
        "agent_provider": "codex",
        "agent_model": "gpt-5.6-luna",
        "agent_reasoning_effort": "max",
        "scenario_overrides": {},
        "feishu_app_id": "",
        "feishu_app_configured": False,
        "feishu_app_secret_masked": None,
        "observability": {
            "enabled": False,
            "provider": "langfuse",
            "base_url": "https://cloud.langfuse.com",
            "sample_rate": 1.0,
            "public_key_configured": False,
            "secret_key_configured": False,
            "public_key_masked": None,
            "secret_key_masked": None,
        },
    }


def test_agent_settings_masks_environment_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-environment-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-environment-test")

    response = _client(_service(tmp_path)).get("/api/agent/settings")

    assert response.status_code == 200
    assert response.json()["observability"]["public_key_masked"] == "pk-l**************test"
    assert response.json()["observability"]["secret_key_masked"] == "sk-l**************test"
    assert "pk-lf-environment-test" not in response.text
    assert "sk-lf-environment-test" not in response.text


def test_agent_model_catalog_is_read_only_and_not_cached(tmp_path: Path) -> None:
    async def models() -> tuple[CodexModel, ...]:
        return (CodexModel("future-model", "Future model", "Description", "none", ("none", "max")),)

    service = _service(tmp_path, model_loader=models)
    service.agent_config_store.save(
        AgentConfig(feishu_app_id="cli_test", feishu_app_secret="secret-value")
    )
    config_snapshot = service.agent_config_store.path.read_bytes()
    client = _client(service)
    response = client.get("/api/agent/models")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == [
        {
            "model": "future-model",
            "display_name": "Future model",
            "description": "Description",
            "default_reasoning_effort": "none",
            "supported_reasoning_efforts": ["none", "max"],
        }
    ]
    assert "secret-value" not in response.text
    assert service.agent_config_store.path.read_bytes() == config_snapshot
    assert service.registry.list() == ()
    assert client.post("/api/agent/models", json={}).status_code == 405


def test_codex_update_notice_is_read_only_and_manual_refresh_bypasses_cache(tmp_path: Path) -> None:
    latest_calls: list[str] = []

    def latest() -> str:
        latest_calls.append("latest")
        return "0.160.0"

    checker = CodexCliUpdateChecker(
        binary="/test/codex", version_reader=lambda _: "0.156.1", latest_reader=latest
    )
    service = _service(tmp_path, codex_update_checker=checker)
    service.agent_config_store.save(
        AgentConfig(feishu_app_id="cli_test", feishu_app_secret="secret-value")
    )
    config_snapshot = service.agent_config_store.path.read_bytes()
    client = _client(service)
    response = client.get("/api/agent/codex-status")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "status": "update_available",
        "binary_path": "/test/codex",
        "installed_version": "0.156.1",
        "latest_version": "0.160.0",
    }
    assert "secret-value" not in response.text
    assert client.get("/api/agent/codex-status").status_code == 200
    assert len(latest_calls) == 1
    assert client.get("/api/agent/codex-status?refresh=true").status_code == 200
    assert len(latest_calls) == 2
    assert client.post("/api/agent/codex-status", json={}).status_code == 405
    assert service.agent_config_store.path.read_bytes() == config_snapshot
    assert service.registry.list() == ()


def test_codex_update_failure_does_not_block_models_or_settings(tmp_path: Path) -> None:
    def latest() -> str:
        raise TimeoutError("secret-value")

    async def models() -> tuple[CodexModel, ...]:
        return ()

    checker = CodexCliUpdateChecker(
        binary="/test/codex", version_reader=lambda _: "0.156.1", latest_reader=latest
    )
    client = _client(_service(tmp_path, codex_update_checker=checker, model_loader=models))
    response = client.get("/api/agent/codex-status")
    assert response.status_code == 200
    assert response.json()["status"] == "check_failed"
    assert response.json()["latest_version"] is None
    assert "secret-value" not in response.text
    assert client.get("/api/agent/models").json() == []
    assert client.get("/api/agent/settings").json()["agent_model"] == "gpt-5.6-luna"


def test_agent_model_discovery_failure_does_not_break_settings(tmp_path: Path) -> None:
    async def unavailable() -> tuple[CodexModel, ...]:
        raise AgentRuntimeError("Codex model discovery timed out. Try refreshing again.")

    service = _service(tmp_path, model_loader=unavailable)
    client = _client(service)
    response = client.get("/api/agent/models")
    assert response.status_code == 400
    assert "timed out" in response.json()["error"]["message"]
    assert client.get("/api/agent/settings").json()["agent_model"] == "gpt-5.6-luna"
    assert not service.agent_config_store.path.exists()


@pytest.mark.parametrize("effort", ["none", "adaptive", "unsafe token"])
def test_agent_settings_supports_provider_efforts_but_rejects_invalid_tokens(
    tmp_path: Path, effort: str
) -> None:
    service = _service(tmp_path)
    client = _client(service)
    response = client.put(
        "/api/agent/settings",
        json={
            "enabled": False,
            "default_workspace_id": None,
            "agent_model": "future-model",
            "agent_reasoning_effort": effort,
            "feishu_app_id": "cli_test",
            "feishu_app_secret": "secret-value",
            "observability": {
                "enabled": False,
                "base_url": "https://cloud.langfuse.com",
                "sample_rate": 1,
            },
        },
    )
    if effort == "unsafe token":
        assert response.status_code == 422
        assert not service.agent_config_store.path.exists()
    else:
        assert response.status_code == 200
        assert service.agent_config_store.load().agent_reasoning_effort == effort
        assert "secret-value" not in response.text


def test_agent_scenario_settings_round_trip_and_legacy_edits(tmp_path: Path) -> None:
    service = _service(tmp_path)
    client = _client(service)
    path = "/api/agent/settings"
    payload = {
        "enabled": True,
        "default_workspace_id": None,
        "agent_model": "shared-model",
        "agent_reasoning_effort": "medium",
        "feishu_app_id": "cli_test",
        "observability": {"enabled": False, "base_url": "https://example.test", "sample_rate": 1},
    }
    overrides = {
        "agent": {"model": "chat", "reasoning_effort": "none"},
        "auto-test": {"reasoning_effort": "high"},
        "workflow": {"model": "flow"},
    }
    response = client.put(
        path, json=payload | {"feishu_app_secret": "fixture", "scenario_overrides": overrides}
    )
    assert response.status_code == 200
    assert response.json() == client.get(path).json()
    assert response.json()["scenario_overrides"]["agent"] == overrides["agent"]
    legacy = client.put(path, json=payload | {"agent_model": "second-model"})
    assert legacy.json()["scenario_overrides"] == response.json()["scenario_overrides"]
    config = service.agent_config_store.load()
    assert config.for_scenario("auto-test").agent_model == "second-model"
    assert config.for_scenario("auto-test").agent_reasoning_effort == "high"
    assert config.for_scenario("workflow").agent_model == "flow"
    invalid_scenarios: tuple[dict[str, dict[str, str]], ...] = (
        {"unknown": {"model": "new"}},
        {"agent": {}},
        {"auto-test": {"model": "  "}},
        {"auto-delivery": {"reasoning_effort": "unsafe token"}},
        {"workflow": {"model": "x", "extra": "unrecognized"}},
    )
    for invalid in invalid_scenarios:
        rejected = client.put(path, json=payload | {"scenario_overrides": invalid})
        assert rejected.status_code == 422
        assert service.agent_config_store.load() == config
    cleared = client.put(path, json=payload | {"scenario_overrides": {}})
    assert cleared.json()["scenario_overrides"] == {}
    assert not service.agent_config_store.load().scenario_overrides


def test_agent_settings_update_persists_secrets_and_returns_only_masks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LANGFUSE_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_SECRET_KEY", raising=False)
    service = _service(tmp_path)
    client = _client(service)
    workspace_id = client.post(
        "/api/workspaces/initialize",
        json={"path": str(tmp_path / "workspace"), "repositories": []},
    ).json()["workspace_id"]

    response = client.put(
        "/api/agent/settings",
        json={
            "enabled": True,
            "default_workspace_id": None,
            "agent_model": "gpt-5.6-luna",
            "agent_reasoning_effort": "max",
            "feishu_app_id": "cli_test",
            "feishu_app_secret": "feishu-secret-value",
            "observability": {
                "enabled": True,
                "base_url": "https://us.cloud.langfuse.com",
                "sample_rate": 0.25,
                "public_key": "pk-lf-dashboard-test",
                "secret_key": "sk-lf-dashboard-test",
            },
        },
    )

    assert response.status_code == 200
    assert response.json()["default_workspace_id"] == workspace_id
    assert response.json()["observability"] == {
        "enabled": True,
        "provider": "langfuse",
        "base_url": "https://us.cloud.langfuse.com",
        "sample_rate": 0.25,
        "public_key_configured": True,
        "secret_key_configured": True,
        "public_key_masked": "pk-l************test",
        "secret_key_masked": "sk-l************test",
    }
    assert response.json()["feishu_app_secret_masked"] == "feis***********alue"
    assert "feishu-secret-value" not in response.text
    assert "pk-lf-dashboard-test" not in response.text
    assert "sk-lf-dashboard-test" not in response.text

    config = AgentConfigStore(service.agent_config_store.layout.root).load()
    assert config.feishu_app_secret == "feishu-secret-value"
    assert config.observability.public_key == "pk-lf-dashboard-test"
    assert config.observability.secret_key == "sk-lf-dashboard-test"
    assert config.observability.sample_rate == 0.25

    preserved = client.put(
        "/api/agent/settings",
        json={
            "enabled": True,
            "default_workspace_id": workspace_id,
            "agent_model": "gpt-5.6-sol",
            "agent_reasoning_effort": "high",
            "feishu_app_id": "cli_test-updated",
            "observability": {
                "enabled": True,
                "base_url": "https://us.cloud.langfuse.com",
                "sample_rate": 0.5,
            },
        },
    )

    assert preserved.status_code == 200
    updated_config = AgentConfigStore(service.agent_config_store.layout.root).load()
    assert updated_config.feishu_app_secret == "feishu-secret-value"
    assert updated_config.observability.public_key == "pk-lf-dashboard-test"
    assert updated_config.observability.secret_key == "sk-lf-dashboard-test"
    assert updated_config.agent_model == "gpt-5.6-sol"
    assert updated_config.agent_reasoning_effort == "high"


def test_agent_settings_rejects_an_unregistered_default_workspace(tmp_path: Path) -> None:
    client = _client(_service(tmp_path))

    response = client.put(
        "/api/agent/settings",
        json={
            "enabled": False,
            "default_workspace_id": "12345678-1234-5678-1234-567812345678",
            "agent_model": "gpt-5.6-luna",
            "agent_reasoning_effort": "max",
            "feishu_app_id": "cli_test",
            "feishu_app_secret": "secret-value",
            "observability": {
                "enabled": False,
                "base_url": "https://cloud.langfuse.com",
                "sample_rate": 1.0,
            },
        },
    )

    assert response.status_code == 404
    assert "not registered" in response.json()["error"]["message"]


def test_dashboard_initialization_selects_the_sole_workspace_for_agent(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    service.agent_config_store.save(
        AgentConfig(
            enabled=True,
            feishu_app_id="cli_test",
            feishu_app_secret="secret-value",
        )
    )

    _, registration = service.initialize_workspace(tmp_path / "workspace", None, ())

    assert service.agent_config_store.load().default_workspace_id == registration.workspace_id


def test_workspace_folder_picker_returns_selected_path(tmp_path: Path) -> None:
    selected = tmp_path / "selected-workspace"
    selected.mkdir()
    client = _client(_service(tmp_path, folder_picker=lambda: selected))

    response = client.post("/api/workspaces/select-folder")

    assert response.status_code == 200
    assert response.json() == {"path": str(selected), "cancelled": False}


def test_workspace_folder_picker_reports_cancellation(tmp_path: Path) -> None:
    client = _client(_service(tmp_path, folder_picker=lambda: None))

    response = client.post("/api/workspaces/select-folder")

    assert response.status_code == 200
    assert response.json() == {"path": None, "cancelled": True}


def test_initialize_and_read_workspace_overview(tmp_path: Path) -> None:
    service = _service(tmp_path)
    client = _client(service)

    response = client.post(
        "/api/workspaces/initialize",
        json={"path": str(tmp_path / "created-workspace"), "repositories": []},
    )

    assert response.status_code == 201
    workspace_id = response.json()["workspace_id"]
    overview = client.get(f"/api/workspaces/{workspace_id}/overview")
    assert overview.status_code == 200
    assert overview.json()["name"] == "created-workspace"
    assert overview.json()["repositories"] == []
    assert overview.json()["workflow_schedules"] == []


def test_remote_repository_registration_and_scope_are_safe(tmp_path: Path) -> None:
    from lumon.tools.github_mcp_proxy import github_server_name

    service = _service(tmp_path)
    client = _client(service)
    workspace = tmp_path / "remote-workspace"
    repository = {
        "name": "app",
        "full_name": "org/app",
        "clone_url": "https://github.com/org/app.git",
        "branch": "main",
        "mcp_server": github_server_name("github.com"),
        "auto_scan": True,
        "auto_delivery": False,
    }
    created = client.post(
        "/api/workspaces/initialize",
        json={
            "path": str(workspace),
            "remote_repositories": [repository],
        },
    )
    assert created.status_code == 201
    workspace_id = created.json()["workspace_id"]
    assert not (workspace / "repos" / "app").exists()
    overview = client.get(f"/api/workspaces/{workspace_id}/overview").json()
    assert overview["repositories"][0]["remote_only"] is True
    assert overview["repositories"][0]["auto_delivery"] is False
    version = overview["repositories_version"]
    scope = {
        "expected_version": version,
        "repositories": [
            {"name": "app", "auto_scan": False, "auto_delivery": True},
        ],
    }
    saved = client.put(f"/api/workspaces/{workspace_id}/repositories/scope", json=scope)
    assert saved.status_code == 200
    next_version = saved.json()["repositories_version"]
    assert next_version != version
    assert (
        client.put(f"/api/workspaces/{workspace_id}/repositories/scope", json=scope).status_code
        == 409
    )
    updated = client.get(f"/api/workspaces/{workspace_id}/overview").json()
    assert updated["repositories"][0]["auto_scan"] is False
    assert updated["repositories"][0]["auto_delivery"] is True
    assert updated["repositories"][0]["mcp_server"] == repository["mcp_server"]
    assert updated["repositories_version"] == next_version
    scope["expected_version"] = next_version
    scope["repositories"][0]["auto_scan"] = True
    saved_again = client.put(f"/api/workspaces/{workspace_id}/repositories/scope", json=scope)
    assert saved_again.status_code == 200
    updated_again = client.get(f"/api/workspaces/{workspace_id}/overview").json()
    assert updated_again["repositories_version"] == saved_again.json()["repositories_version"]
    assert updated_again["repositories"][0]["auto_scan"] is True
    assert updated_again["repositories"][0]["auto_delivery"] is True
    assert updated_again["repositories"][0]["branch"] == "main"
    config_path = workspace / "lumon" / "workspace.toml"
    config_path.write_text(
        config_path.read_text(encoding="utf-8") + "# Custom comment\n", encoding="utf-8"
    )
    before = config_path.read_bytes()
    current = client.get(f"/api/workspaces/{workspace_id}/overview").json()
    scope["expected_version"] = current["repositories_version"]
    assert (
        client.put(f"/api/workspaces/{workspace_id}/repositories/scope", json=scope).status_code
        == 409
    )
    assert config_path.read_bytes() == before


def test_overview_lists_only_saved_workflow_schedules_without_changing_jobs(
    tmp_path: Path,
) -> None:
    scheduler = _RecordingFlowScheduler()
    service = _service(tmp_path, flow_scheduler=scheduler)
    client = _client(service)
    workspace_id = client.post(
        "/api/workspaces/initialize",
        json={"path": str(tmp_path / "scheduled-workspace"), "repositories": []},
    ).json()["workspace_id"]
    flows_url = f"/api/workspaces/{workspace_id}/flows"
    for flow_id in ("auto-guard", "disabled-schedule", "disabled-workflow", "unscheduled"):
        assert client.post(flows_url, json={"content": _flow_content(flow_id)}).status_code == 201
    for flow_id, enabled in (("auto-guard", True), ("disabled-schedule", False)):
        assert (
            client.put(
                f"{flows_url}/{flow_id}/schedule",
                json={"enabled": enabled, "schedule_expression": "0 10 * * 1-5"},
            ).status_code
            == 200
        )
    assert (
        client.put(
            f"{flows_url}/disabled-workflow",
            json={"content": _flow_content("disabled-workflow", enabled=False)},
        ).status_code
        == 200
    )
    settings = service.settings_store.load(UUID(workspace_id))
    # A workflow can also be disabled by editing its Markdown outside the Dashboard.
    service.settings_store.save(
        replace(
            settings,
            flow_schedules=(
                *settings.flow_schedules,
                FlowScheduleSettings("disabled-workflow", True),
            ),
        )
    )
    profile_snapshot = service.settings_store.raw_snapshot(UUID(workspace_id))
    scheduler_calls = scheduler.calls.copy()

    response = client.get(f"/api/workspaces/{workspace_id}/overview")

    assert response.status_code == 200
    assert response.json()["workflow_schedules"] == [
        {
            "flow_id": "auto-guard",
            "name": "Dashboard flow",
            "enabled": True,
            "schedule_expression": "0 10 * * 1-5",
        },
        {
            "flow_id": "disabled-schedule",
            "name": "Dashboard flow",
            "enabled": False,
            "schedule_expression": "0 10 * * 1-5",
        },
        {
            "flow_id": "disabled-workflow",
            "name": "Dashboard flow",
            "enabled": False,
            "schedule_expression": "0 8 * * *",
        },
    ]
    assert service.settings_store.raw_snapshot(UUID(workspace_id)) == profile_snapshot
    assert scheduler.calls == scheduler_calls
    assert client.delete(f"{flows_url}/auto-guard").status_code == 204
    remaining = client.get(f"/api/workspaces/{workspace_id}/overview").json()["workflow_schedules"]
    assert [item["flow_id"] for item in remaining] == ["disabled-schedule", "disabled-workflow"]


def test_overview_workflow_schedules_are_workspace_scoped_and_skip_invalid_files(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    client = _client(service)
    workspace_ids: list[str] = []
    for name in ("one", "two"):
        target = tmp_path / name
        workspace_id = client.post(
            "/api/workspaces/initialize",
            json={"path": str(target), "repositories": []},
        ).json()["workspace_id"]
        workspace_ids.append(workspace_id)
        content = _flow_content("shared-id").replace("Dashboard flow", name)
        client.post(f"/api/workspaces/{workspace_id}/flows", json={"content": content})
        (target / "lumon" / "flows" / "broken.md").write_text("broken", encoding="utf-8")
        settings = service.settings_store.load(UUID(workspace_id))
        service.settings_store.save(
            replace(
                settings,
                flow_schedules=(
                    FlowScheduleSettings("shared-id", name == "one", "0 10 * * 1-5"),
                    FlowScheduleSettings("broken", True),
                    FlowScheduleSettings("deleted", True),
                ),
            )
        )

    for name, workspace_id in zip(("one", "two"), workspace_ids, strict=True):
        response = client.get(f"/api/workspaces/{workspace_id}/overview")
        assert response.status_code == 200
        assert response.json()["workflow_schedules"] == [
            {
                "flow_id": "shared-id",
                "name": name,
                "enabled": name == "one",
                "schedule_expression": "0 10 * * 1-5",
            }
        ]


def test_dashboard_flow_crud_edits_the_workspace_files_and_reports_validation(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    client = _client(service)
    target = tmp_path / "flow-workspace"
    workspace_id = client.post(
        "/api/workspaces/initialize",
        json={"path": str(target), "repositories": []},
    ).json()["workspace_id"]

    listed = client.get(f"/api/workspaces/{workspace_id}/flows")
    assert listed.status_code == 200
    assert [item["flow_id"] for item in listed.json()] == [
        "lumon-story-planning",
        "lumon-technical-planning",
    ]

    created = client.post(
        f"/api/workspaces/{workspace_id}/flows",
        json={"content": _flow_content()},
    )
    assert created.status_code == 201
    assert created.json()["flow_id"] == "dashboard-flow"
    assert (target / "lumon" / "flows" / "dashboard-flow.md").read_text(
        encoding="utf-8"
    ) == _flow_content()

    updated_content = _flow_content(brief="Updated from the Dashboard.")
    updated = client.put(
        f"/api/workspaces/{workspace_id}/flows/dashboard-flow",
        json={"content": updated_content},
    )
    assert updated.status_code == 200
    assert updated.json()["brief"] == "Updated from the Dashboard."
    assert (target / "lumon" / "flows" / "dashboard-flow.md").read_text(
        encoding="utf-8"
    ) == updated_content

    (target / "lumon" / "flows" / "broken.md").write_text("broken", encoding="utf-8")
    invalid = client.get(f"/api/workspaces/{workspace_id}/flows").json()
    broken = next(item for item in invalid if item["path"] == "lumon/flows/broken.md")
    assert broken["valid"] is False
    assert "frontmatter" in broken["error"]
    broken_document = client.get(f"/api/workspaces/{workspace_id}/flows/broken")
    assert broken_document.status_code == 200
    assert broken_document.json()["valid"] is False
    assert broken_document.json()["content"] == "broken"

    deleted = client.delete(f"/api/workspaces/{workspace_id}/flows/dashboard-flow")
    assert deleted.status_code == 204
    assert not (target / "lumon" / "flows" / "dashboard-flow.md").exists()
    assert client.delete(f"/api/workspaces/{workspace_id}/flows/broken").status_code == 204
    assert not (target / "lumon" / "flows" / "broken.md").exists()

    changed_id = client.put(
        f"/api/workspaces/{workspace_id}/flows/dashboard-flow",
        json={"content": _flow_content("other-id")},
    )
    assert changed_id.status_code == 200
    assert changed_id.json()["flow_id"] == "other-id"
    assert not (target / "lumon" / "flows" / "dashboard-flow.md").exists()
    assert (target / "lumon" / "flows" / "other-id.md").exists()


def test_flow_schedule_is_saved_applied_disabled_with_flow_and_removed_on_delete(
    tmp_path: Path,
) -> None:
    scheduler = _RecordingFlowScheduler()
    service = _service(tmp_path, flow_scheduler=scheduler)
    client = _client(service)
    target = tmp_path / "scheduled-flow-workspace"
    workspace_id = client.post(
        "/api/workspaces/initialize",
        json={"path": str(target), "repositories": []},
    ).json()["workspace_id"]
    flow_path = f"/api/workspaces/{workspace_id}/flows"
    created = client.post(flow_path, json={"content": _flow_content()})
    assert created.status_code == 201
    assert created.json()["schedule_enabled"] is False

    scheduled = client.put(
        f"{flow_path}/dashboard-flow/schedule",
        json={"enabled": True, "schedule_expression": "0 8 * * 1-5"},
    )
    assert scheduled.status_code == 200
    assert scheduled.json()["schedule_enabled"] is True
    assert scheduled.json()["schedule_expression"] == "0 8 * * 1-5"
    assert scheduler.calls[-1].enabled is True
    service.update_settings(
        UUID(workspace_id),
        enabled=False,
        url_provided=False,
        url=None,
    )
    assert service.settings_store.load(UUID(workspace_id)).flow_schedules[0].enabled is True

    disabled_flow = client.put(
        f"{flow_path}/dashboard-flow",
        json={"content": _flow_content(enabled=False)},
    )
    assert disabled_flow.status_code == 200
    assert disabled_flow.json()["schedule_enabled"] is False
    assert scheduler.calls[-1].enabled is False
    assert service.settings_store.load(UUID(workspace_id)).flow_schedules[0].enabled is False

    assert client.delete(f"{flow_path}/dashboard-flow").status_code == 204
    assert service.settings_store.load(UUID(workspace_id)).flow_schedules == ()
    assert scheduler.calls[-1].enabled is False


def test_flow_schedule_rejects_enabled_disabled_flow_and_invalid_cron(tmp_path: Path) -> None:
    service = _service(tmp_path)
    client = _client(service)
    target = tmp_path / "invalid-scheduled-flow-workspace"
    workspace_id = client.post(
        "/api/workspaces/initialize",
        json={"path": str(target), "repositories": []},
    ).json()["workspace_id"]
    flow_path = f"/api/workspaces/{workspace_id}/flows"
    client.post(flow_path, json={"content": _flow_content(enabled=False)})

    disabled = client.put(
        f"{flow_path}/dashboard-flow/schedule",
        json={"enabled": True, "schedule_expression": "0 8 * * *"},
    )
    assert disabled.status_code == 422
    assert "Enable the Flow" in disabled.json()["error"]["message"]

    invalid_cron = client.put(
        f"{flow_path}/dashboard-flow/schedule",
        json={"enabled": False, "schedule_expression": "nope"},
    )
    assert invalid_cron.status_code == 422
    assert service.settings_store.load(UUID(workspace_id)).flow_schedules == ()


def test_dashboard_capability_crud_edits_the_workspace_files_and_supports_disable(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    client = _client(service)
    target = tmp_path / "capability-workspace"
    workspace_id = client.post(
        "/api/workspaces/initialize",
        json={"path": str(target), "repositories": []},
    ).json()["workspace_id"]

    listed = client.get(f"/api/workspaces/{workspace_id}/capabilities")
    assert listed.status_code == 200
    assert listed.json() == []

    created = client.post(
        f"/api/workspaces/{workspace_id}/capabilities",
        json={"content": _capability_content()},
    )
    assert created.status_code == 201
    assert created.json()["capability_id"] == "dashboard-capability"
    assert (target / "lumon" / "capabilities" / "dashboard-capability.md").read_text(
        encoding="utf-8"
    ) == _capability_content()

    disabled_content = _capability_content(enabled=False, brief="Disabled capability.")
    updated = client.put(
        f"/api/workspaces/{workspace_id}/capabilities/dashboard-capability",
        json={"content": disabled_content},
    )
    assert updated.status_code == 200
    assert updated.json()["enabled"] is False
    assert updated.json()["brief"] == "Disabled capability."

    renamed_content = _capability_content("other-capability").replace(
        'name = "Dashboard capability"',
        'name = "Jenkins CLI"',
    )
    changed_id = client.put(
        f"/api/workspaces/{workspace_id}/capabilities/dashboard-capability",
        json={"content": renamed_content},
    )
    assert changed_id.status_code == 200
    assert changed_id.json()["capability_id"] == "other-capability"
    assert changed_id.json()["name"] == "Jenkins CLI"
    assert not (target / "lumon" / "capabilities" / "dashboard-capability.md").exists()
    assert (target / "lumon" / "capabilities" / "other-capability.md").exists()

    deleted = client.delete(f"/api/workspaces/{workspace_id}/capabilities/other-capability")
    assert deleted.status_code == 204
    assert not (target / "lumon" / "capabilities" / "other-capability.md").exists()


def test_settings_update_masks_webhook_and_test_does_not_persist_draft(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    client = _client(service)
    client.post(
        "/api/workspaces/initialize",
        json={"path": str(tmp_path / "workspace"), "repositories": []},
    )
    workspace_id = client.get("/api/workspaces").json()[0]["workspace_id"]
    url = "https://open.feishu.cn/open-apis/bot/v2/hook/private-token"

    saved = client.put(
        f"/api/workspaces/{workspace_id}/settings",
        json={"feishu_webhook": {"enabled": True, "url": url}},
    )
    assert saved.status_code == 200
    assert saved.json()["feishu_webhook"] == {
        "enabled": True,
        "configured": True,
        "masked_url": "https://open.feishu.cn/open-apis/bot/v2/hook/priv*****oken",
    }
    assert saved.json()["auto_delivery"] == {
        "enabled": False,
        "feishu_notifications": True,
        "statuses": None,
        "schedule_expression": "*/5 * * * *",
        "jira_site": "",
        "trigger_jql": "",
        "publish_mode": "local",
        "target_branch": "",
    }
    assert url not in saved.text

    enabled = client.put(
        f"/api/workspaces/{workspace_id}/settings",
        json={
            "feishu_webhook": {"enabled": True},
            "auto_delivery": {
                "enabled": True,
                "schedule_expression": "0 9 * * 1-5",
                "jira_site": "test.atlassian.net",
                "trigger_jql": "project = TEST",
            },
        },
    )
    assert enabled.status_code == 200
    assert enabled.json()["auto_delivery"] == {
        "enabled": True,
        "feishu_notifications": True,
        "statuses": None,
        "schedule_expression": "0 9 * * 1-5",
        "jira_site": "test.atlassian.net",
        "trigger_jql": "project = TEST",
        "publish_mode": "local",
        "target_branch": "",
    }

    jira = {"jira_site": "delivery.atlassian.net", "trigger_jql": "project = DELIVERY"}
    jira_saved = client.put(
        f"/api/workspaces/{workspace_id}/settings", json={"auto_delivery": jira}
    )
    assert jira_saved.status_code == 200
    assert jira_saved.json() == {
        **enabled.json(),
        "jira": {"site": "delivery.atlassian.net", "project": "", "configured": False},
        "auto_delivery": {**enabled.json()["auto_delivery"], **jira},
    }
    invalid = client.put(
        f"/api/workspaces/{workspace_id}/settings", json={"auto_delivery": {"trigger_jql": ""}}
    )
    assert invalid.status_code == 422
    assert client.get(f"/api/workspaces/{workspace_id}/settings").json() == jira_saved.json()

    tested = client.post(
        f"/api/workspaces/{workspace_id}/settings/feishu/test",
        json={"url": url},
    )
    assert tested.status_code == 200
    assert tested.json()["success"] is True
    assert url not in tested.text

    unchanged = client.get(f"/api/workspaces/{workspace_id}/settings")
    assert url not in unchanged.text

    preserved = client.put(
        f"/api/workspaces/{workspace_id}/settings",
        json={"feishu_webhook": {"enabled": False}},
    )
    assert preserved.json()["feishu_webhook"]["configured"] is True
    assert preserved.json()["auto_delivery"]["enabled"] is True
    assert preserved.json()["auto_delivery"]["statuses"] is None

    cleared = client.put(
        f"/api/workspaces/{workspace_id}/settings",
        json={"feishu_webhook": {"enabled": False, "url": ""}},
    )
    assert cleared.json()["feishu_webhook"]["configured"] is False


def test_shared_jira_settings_and_connection_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(tmp_path)
    client = _client(service)
    workspace_id = UUID(
        client.post(
            "/api/workspaces/initialize",
            json={"path": str(tmp_path / "workspace"), "repositories": []},
        ).json()["workspace_id"]
    )
    before = service.settings_store.load(workspace_id)
    delivery_query = 'status = "Ready for Dev"'
    test_query = 'status = "Ready for QA"'
    service.settings_store.save(
        replace(
            before,
            auto_delivery=replace(
                before.auto_delivery, jira_site="dev.atlassian.net", trigger_jql=delivery_query
            ),
            auto_test=before.auto_test.model_copy(
                update={
                    "jira_site": "qa.atlassian.net",
                    "jira_project": "QA",
                    "trigger_jql": test_query,
                }
            ),
        )
    )
    endpoint = f"/api/workspaces/{workspace_id}/settings"
    connection = {"site": "team.atlassian.net", "project": "TEAM"}
    assert client.get(endpoint).json()["jira"] == {"site": "", "project": "", "configured": False}
    snapshot = service.settings_store.raw_snapshot(workspace_id)
    responses = iter(
        (
            (0, b'{"data":[{"key":"TEAM"}]}'),
            (0, b'{"data":[{"key":"OLD"}]}'),
            (1, b'{"error":{"code":"AUTH_INVALID","message":"private details"}}'),
        )
    )

    async def read(
        binary: str,
        namespace: str,
        *arguments: str,
        site: str,
        environment: Mapping[str, str] | None = None,
    ) -> tuple[int, bytes]:
        assert (binary, namespace, *arguments) == ("twg", "space", "get", "TEAM")
        assert site == "team.atlassian.net" and environment is not None
        assert environment["TWG_AGENT_DEFAULTS"] == "1"
        return next(responses)

    monkeypatch.setattr("lumon.tools.twg_jira.run_twg_jira", read)
    probe = endpoint + "/jira/test"
    assert client.post(probe, json={**connection, "project": "TEAM OR OTHER"}).status_code == 422
    assert (
        client.post(probe, json={**connection, "site": "https://team.atlassian.net"}).status_code
        == 422
    )
    assert (
        client.post(
            probe, json=connection, headers={"Origin": "https://unrelated.invalid"}
        ).status_code
        == 403
    )
    assert client.post(probe, json=connection).json()["success"] is True
    assert client.post(probe, json=connection).json()["success"] is False
    rejected = client.post(probe, json=connection).json()
    assert rejected["success"] is False and "AUTH_INVALID" in rejected["detail"]
    assert "private details" not in rejected["detail"]
    assert service.settings_store.raw_snapshot(workspace_id) == snapshot

    saved = client.put(endpoint, json={"jira": connection})
    assert saved.status_code == 200
    assert saved.json()["jira"] == {**connection, "configured": True}
    stored = service.settings_store.load(workspace_id)
    assert (stored.auto_delivery.jira_site, stored.auto_delivery.jira_project) == (
        "team.atlassian.net",
        "TEAM",
    )
    assert (stored.auto_test.jira_site, stored.auto_test.jira_project) == (
        "team.atlassian.net",
        "TEAM",
    )
    assert stored.auto_delivery.trigger_jql == delivery_query
    assert stored.auto_test.trigger_jql == test_query
    assert not stored.auto_delivery.enabled and not stored.auto_test.enabled
    assert (
        client.put(endpoint, json={"auto_delivery": {"jira_site": "old.atlassian.net"}}).status_code
        == 422
    )
    tests = f"/api/workspaces/{workspace_id}/auto-test/settings"
    assert client.put(tests, json={"jira_project": "ANOTHER"}).status_code == 422
    assert client.put(tests, json={"trigger_jql": "status = 100"}).status_code == 200
    assert client.get(endpoint).json()["jira"] == {**connection, "configured": True}


@pytest.mark.parametrize("publish_mode", ["local", "branch", "pr", "direct"])
def test_delivery_query_and_publish_policy_are_saved_without_rescheduling(
    tmp_path: Path, publish_mode: str
) -> None:
    scheduler = _RecordingDeliveryScheduler()
    service = _service(tmp_path)
    service.delivery_scheduler = scheduler
    client = _client(service)
    workspace_id = client.post(
        "/api/workspaces/initialize",
        json={"path": str(tmp_path / "workspace"), "repositories": []},
    ).json()["workspace_id"]
    endpoint = f"/api/workspaces/{workspace_id}/settings"
    before = client.get(endpoint).json()
    delivery = {
        "enabled": False,
        "feishu_notifications": False,
        "statuses": None,
        "schedule_expression": "*/5 * * * *",
        "jira_site": "test.atlassian.net",
        "trigger_jql": "project = TEST AND Flagged = Impediment",
        "publish_mode": publish_mode,
        "target_branch": "release",
    }
    saved = client.put(
        endpoint,
        json={
            "feishu_webhook": {"enabled": False},
            "auto_delivery": delivery,
        },
    )
    assert saved.status_code == 200
    assert saved.json()["auto_delivery"] == delivery
    assert saved.json()["auto_scan"] == before["auto_scan"]
    assert not scheduler.calls

    enabled = client.put(
        endpoint,
        json={
            "feishu_webhook": {"enabled": False},
            "auto_delivery": {"enabled": True},
        },
    )
    assert enabled.status_code == 200 and len(scheduler.calls) == 1
    changed = client.put(
        endpoint,
        json={
            "feishu_webhook": {"enabled": False},
            "auto_delivery": {
                "enabled": True,
                "publish_mode": "local",
                "trigger_jql": "project = TEST",
            },
        },
    )
    assert changed.status_code == 200 and len(scheduler.calls) == 1
    assert changed.json()["auto_delivery"]["target_branch"] == "release"
    assert changed.json()["auto_delivery"]["feishu_notifications"] is False
    assert changed.json()["auto_delivery"]["statuses"] is None
    assert client.get(endpoint).json()["auto_delivery"] == changed.json()["auto_delivery"]

    notifications = client.put(endpoint, json={"auto_delivery": {"feishu_notifications": True}})
    assert notifications.status_code == 200
    expected = changed.json()
    expected["auto_delivery"]["feishu_notifications"] = True
    assert notifications.json() == client.get(endpoint).json() == expected
    assert len(scheduler.calls) == 1


@pytest.mark.parametrize(
    "update",
    [
        {"enabled": True},
        {"enabled": True, "jira_site": "test.atlassian.net"},
        {"enabled": False, "jira_site": "user:password@test.atlassian.net"},
        {"enabled": False, "target_branch": "--force"},
        {"enabled": False, "trigger_jql": "private-query\x00"},
        {"enabled": False, "publish_mode": "merge"},
        {"feishu_notifications": "false"},
    ],
)
def test_invalid_delivery_trigger_policy_does_not_change_settings(
    tmp_path: Path, update: dict[str, object]
) -> None:
    client = _client(_service(tmp_path))
    workspace_id = client.post(
        "/api/workspaces/initialize",
        json={"path": str(tmp_path / "workspace"), "repositories": []},
    ).json()["workspace_id"]
    endpoint = f"/api/workspaces/{workspace_id}/settings"
    before = client.get(endpoint).json()
    invalid = client.put(
        endpoint, json={"feishu_webhook": {"enabled": False}, "auto_delivery": update}
    )
    assert invalid.status_code in {400, 422}
    assert "password" not in invalid.text and "private-query" not in invalid.text
    assert client.get(endpoint).json() == before


def test_workspace_settings_are_isolated_between_workspaces(tmp_path: Path) -> None:
    client = _client(_service(tmp_path))
    first = client.post(
        "/api/workspaces/initialize",
        json={"path": str(tmp_path / "first"), "repositories": []},
    ).json()["workspace_id"]
    second = client.post(
        "/api/workspaces/initialize",
        json={"path": str(tmp_path / "second"), "repositories": []},
    ).json()["workspace_id"]

    client.put(
        f"/api/workspaces/{first}/settings",
        json={
            "feishu_webhook": {
                "enabled": True,
                "url": "https://open.feishu.cn/open-apis/bot/v2/hook/first-token",
            }
        },
    )

    assert (
        client.get(f"/api/workspaces/{first}/settings").json()["feishu_webhook"]["configured"]
        is True
    )
    assert (
        client.get(f"/api/workspaces/{second}/settings").json()["feishu_webhook"]["configured"]
        is False
    )


@pytest.mark.parametrize("automation", ["auto_delivery", "auto_scan"])
def test_settings_updates_do_not_reload_unchanged_automation_schedules(
    tmp_path: Path,
    automation: str,
) -> None:
    delivery_scheduler = _RecordingDeliveryScheduler()
    scan_scheduler = _RecordingScanScheduler()
    service = _service(tmp_path)
    service.delivery_scheduler = delivery_scheduler
    service.scan_scheduler = scan_scheduler
    client = _client(service)
    workspace_id = client.post(
        "/api/workspaces/initialize",
        json={"path": str(tmp_path / "workspace"), "repositories": []},
    ).json()["workspace_id"]
    endpoint = f"/api/workspaces/{workspace_id}/settings"
    required_settings: dict[str, object] = (
        {"lookback_days": 7}
        if automation == "auto_scan"
        else {"jira_site": "test.atlassian.net", "trigger_jql": "project = TEST"}
    )
    saved = client.put(
        endpoint,
        json={
            "feishu_webhook": {"enabled": False},
            automation: {
                "enabled": True,
                "schedule_expression": "0 12 * * 1-5",
                **required_settings,
            },
        },
    )
    assert saved.status_code == 200
    expected_calls = (1, 0) if automation == "auto_delivery" else (0, 1)
    assert (len(delivery_scheduler.calls), len(scan_scheduler.calls)) == expected_calls

    webhook_updates = [
        {"enabled": True, "url": "https://open.feishu.cn/open-apis/bot/v2/hook/test-token"},
        {"enabled": False},
        {"enabled": False, "url": ""},
    ]
    for webhook in webhook_updates:
        updated = client.put(endpoint, json={"feishu_webhook": webhook})
        assert updated.status_code == 200
        assert updated.json()[automation] == saved.json()[automation]
        assert (len(delivery_scheduler.calls), len(scan_scheduler.calls)) == expected_calls

    execution_settings: dict[str, object] = {"publish_mode": "branch"}
    if automation == "auto_scan":
        execution_settings = {
            "lookback_days": 14,
            "create_jira_bugs": True,
            "workflow_description": "Review confirmed bugs only.",
        }
    jira_settings = (
        {"jira": {"site": "test.atlassian.net", "project": "TEST"}}
        if automation == "auto_scan"
        else {}
    )
    updated = client.put(
        endpoint,
        json={
            "feishu_webhook": {"enabled": False},
            **jira_settings,
            automation: {
                "enabled": True,
                "schedule_expression": "0 12 * * 1-5",
                **execution_settings,
            },
        },
    )
    assert updated.status_code == 200
    for setting, expected in execution_settings.items():
        assert updated.json()[automation][setting] == expected
    assert (len(delivery_scheduler.calls), len(scan_scheduler.calls)) == expected_calls


@pytest.mark.parametrize("automation", ["auto_delivery", "auto_scan"])
def test_automation_scheduler_is_updated_and_settings_roll_back_on_failure(
    tmp_path: Path,
    automation: str,
) -> None:
    delivery_scheduler = _RecordingDeliveryScheduler()
    scan_scheduler = _RecordingScanScheduler()
    scheduler = delivery_scheduler if automation == "auto_delivery" else scan_scheduler
    other_scheduler = scan_scheduler if automation == "auto_delivery" else delivery_scheduler
    service = _service(tmp_path)
    service.delivery_scheduler = delivery_scheduler
    service.scan_scheduler = scan_scheduler
    client = _client(service)
    workspace_id = client.post(
        "/api/workspaces/initialize",
        json={"path": str(tmp_path / "workspace"), "repositories": []},
    ).json()["workspace_id"]
    required_settings: dict[str, object] = (
        {"lookback_days": 7}
        if automation == "auto_scan"
        else {
            "jira_site": "test.atlassian.net",
            "trigger_jql": "project = TEST",
        }
    )

    saved = client.put(
        f"/api/workspaces/{workspace_id}/settings",
        json={
            "feishu_webhook": {"enabled": False},
            automation: {
                "enabled": True,
                "schedule_expression": "*/10 * * * *",
                **required_settings,
            },
        },
    )
    assert saved.status_code == 200
    assert scheduler.calls[-1].schedule_expression == "*/10 * * * *"
    assert len(scheduler.calls) == 1
    assert not other_scheduler.calls

    rescheduled = client.put(
        f"/api/workspaces/{workspace_id}/settings",
        json={
            "feishu_webhook": {"enabled": False},
            automation: {
                "enabled": True,
                "schedule_expression": "*/15 * * * *",
                **required_settings,
            },
        },
    )
    assert rescheduled.status_code == 200
    assert scheduler.calls[-1].schedule_expression == "*/15 * * * *"
    assert len(scheduler.calls) == 2
    assert not other_scheduler.calls

    snapshot = service.settings_store.raw_snapshot(UUID(workspace_id))

    scheduler.fail = True
    failed = client.put(
        f"/api/workspaces/{workspace_id}/settings",
        json={
            "feishu_webhook": {"enabled": False},
            automation: {
                "enabled": False,
                "schedule_expression": "*/30 * * * *",
                **required_settings,
            },
        },
    )
    assert failed.status_code == 409
    assert len(scheduler.calls) == 3
    assert not other_scheduler.calls
    assert service.settings_store.raw_snapshot(UUID(workspace_id)) == snapshot

    scheduler.fail = False
    disabled = client.put(
        f"/api/workspaces/{workspace_id}/settings",
        json={
            "feishu_webhook": {"enabled": False},
            automation: {"enabled": False, **required_settings},
        },
    )
    assert disabled.status_code == 200
    assert scheduler.calls[-1].enabled is False
    assert len(scheduler.calls) == 4
    assert not other_scheduler.calls


def test_auto_scan_settings_and_history_are_available_from_dashboard(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    client = _client(service)
    workspace_id = client.post(
        "/api/workspaces/initialize",
        json={"path": str(tmp_path / "workspace"), "repositories": []},
    ).json()["workspace_id"]

    defaults = client.get(f"/api/workspaces/{workspace_id}/settings")
    assert defaults.status_code == 200
    assert defaults.json()["auto_scan"] == {
        "enabled": False,
        "lookback_days": 7,
        "create_jira_bugs": False,
        "schedule_expression": "0 12 * * 1-5",
        "workflow_description": (
            "Review recent repository changes for confirmed production-impacting bugs. "
            "Keep the review evidence-based and report-only."
        ),
    }

    endpoint = f"/api/workspaces/{workspace_id}/settings"
    update = {
        "feishu_webhook": {"enabled": False},
        "auto_scan": {
            "enabled": True,
            "lookback_days": 14,
            "create_jira_bugs": True,
            "schedule_expression": "0 9 * * 1-5",
            "workflow_description": "Review confirmed Bugs.",
        },
    }
    assert client.put(endpoint, json=update).status_code == 422
    saved = client.put(
        endpoint,
        json={
            **update,
            "jira": {"site": "test.atlassian.net", "project": "TEST"},
        },
    )
    assert saved.status_code == 200
    assert saved.json()["auto_scan"] == update["auto_scan"]
    assert client.get(endpoint).json()["auto_scan"]["create_jira_bugs"] is True
    assert (
        client.put(
            endpoint,
            json={
                **update,
                "auto_scan": {**update["auto_scan"], "create_jira_bugs": False},
            },
        ).status_code
        == 200
    )
    assert client.get(endpoint).json()["auto_scan"]["create_jira_bugs"] is False
    assert client.get(f"/api/workspaces/{workspace_id}/scans").json() == []


def test_delivery_statuses_use_workspace_jira_columns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lumon.auto_test.jira_columns import JiraColumn

    async def columns(site: str, project: str) -> tuple[JiraColumn, ...]:
        assert (site, project) == ("test.atlassian.net", "TEST")
        return tuple(
            JiraColumn(label=name, status=name, aliases=())
            for name in ("Active", "Done", "Blocked")
        )

    monkeypatch.setattr("lumon.dashboard.service.jira_columns", columns)
    service = _service(tmp_path)
    client = _client(service)
    workspace_ids = [
        client.post(
            "/api/workspaces/initialize",
            json={
                "path": str(tmp_path / name),
                "repositories": [],
            },
        ).json()["workspace_id"]
        for name in ("first", "second")
    ]
    endpoint = f"/api/workspaces/{workspace_ids[0]}/settings"
    statuses = {"start": "Active", "done": "Done", "blocked": "Blocked"}
    saved = client.put(
        endpoint,
        json={
            "jira": {"site": "test.atlassian.net", "project": "TEST"},
            "auto_delivery": {"statuses": statuses},
        },
    )
    assert saved.status_code == 200
    assert client.get(endpoint).json()["auto_delivery"]["statuses"] == statuses
    assert (
        client.get(f"/api/workspaces/{workspace_ids[1]}/settings").json()["auto_delivery"][
            "statuses"
        ]
        is None
    )
    for invalid in (
        {"trigger_hooks": ["legacy"]},
        {"statuses": {**statuses, "start": "Unknown"}},
        {"statuses": {**statuses, "done": "active"}},
    ):
        assert client.put(endpoint, json={"auto_delivery": invalid}).status_code == 422
    assert client.get(endpoint).json()["auto_delivery"]["statuses"] == statuses
    cleared = client.put(endpoint, json={"auto_delivery": {"statuses": None}})
    assert cleared.json()["auto_delivery"]["statuses"] is None
    assert client.put(endpoint, json={"auto_delivery": {"statuses": statuses}}).status_code == 200
    changed = client.put(
        endpoint, json={"jira": {"site": "test.atlassian.net", "project": "OTHER"}}
    )
    assert changed.json()["auto_delivery"]["statuses"] is None


@pytest.mark.parametrize(
    ("kind", "media_type", "disposition", "content"),
    [
        ("html", "text/html", "inline", b"<h1>Scan report</h1>"),
        ("pdf", "application/pdf", "attachment", b"%PDF-1.4 test report"),
    ],
)
def test_scan_reports_display_html_inline_and_download_pdf(
    tmp_path: Path, kind: str, media_type: str, disposition: str, content: bytes
) -> None:
    client = _client(_service(tmp_path))
    workspace = tmp_path / "workspace"
    workspace_id = client.post(
        "/api/workspaces/initialize",
        json={"path": str(workspace), "repositories": []},
    ).json()["workspace_id"]
    run = ScanRun.start("scan-report", 7)
    run = replace(
        run,
        state=ScanState.COMPLETED,
        phase="completed",
        finished_at=run.started_at,
        html_path="report.html",
        pdf_path="report.pdf",
    )
    store = ScanRunStore()
    store.save(workspace, run)
    filename = f"report.{kind}"
    (store.path_for(workspace, run.run_id) / filename).write_bytes(content)

    response = client.get(f"/api/workspaces/{workspace_id}/scans/{run.run_id}/artifacts/{kind}")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith(media_type)
    assert response.headers["content-disposition"] == f'{disposition}; filename="{filename}"'
    assert response.content == content


def test_dashboard_exposes_resolved_history_with_recheck_evidence(tmp_path: Path) -> None:
    client = _client(_service(tmp_path))
    workspace = tmp_path / "workspace"
    workspace_id = client.post(
        "/api/workspaces/initialize", json={"path": str(workspace), "repositories": []}
    ).json()["workspace_id"]
    finding = ScanFinding.from_payload({"title": "Confirmed issue", "repository": "app"}, 0)
    assert finding is not None
    original = replace(
        ScanRun.start("discovery", 7), state=ScanState.COMPLETED_WITH_FINDINGS, findings=(finding,)
    )
    review = ScanIssueReview(
        "app",
        finding.issue_id,
        IssueReviewStatus.RESOLVED,
        "src/app.py:10 now prevents the original trigger; static review.",
        "master",
        "a" * 40,
        True,
    )
    checked = replace(
        ScanRun.start("recheck", 7), state=ScanState.COMPLETED, issue_reviews=(review,)
    )
    store = ScanRunStore()
    store.save(workspace, original)
    store.save(workspace, checked)
    response = client.get(f"/api/workspaces/{workspace_id}/scans")
    assert response.status_code == 200
    issue = next(run for run in response.json() if run["run_id"] == "discovery")["findings"][0]
    assert issue["issue_status"] == "resolved"
    assert review.evidence in issue["validation"]
    assert review.revision in issue["validation"]
    assert store.load(workspace, original.run_id) == original


def test_dashboard_can_ignore_a_recorded_issue_and_reload_it(tmp_path: Path) -> None:
    service = _service(tmp_path)
    client = _client(service)
    workspace = tmp_path / "workspace"
    workspace_id = client.post(
        "/api/workspaces/initialize", json={"path": str(workspace), "repositories": []}
    ).json()["workspace_id"]
    finding = ScanFinding.from_payload({"title": "Confirmed issue", "repository": "app"}, 0)
    assert finding is not None
    run = replace(
        ScanRun.start("recorded", 7),
        state=ScanState.COMPLETED_WITH_FINDINGS,
        findings=(finding,),
    )
    store = ScanRunStore()
    store.save(workspace, run)
    endpoint = f"/api/workspaces/{workspace_id}/scans/{run.run_id}/findings/0/ignore"
    assert client.post(endpoint).status_code == 422
    assert client.post(endpoint, json={"ignored": "false"}).status_code == 422
    response = client.post(endpoint, json={"ignored": True})
    assert response.status_code == 200
    assert response.json()[0]["findings"][0]["issue_status"] == "ignored"
    assert client.post(endpoint, json={"ignored": True}).json() == response.json()
    assert store.load(workspace, run.run_id) == run
    reloaded = _client(_service(tmp_path))
    assert reloaded.get(f"/api/workspaces/{workspace_id}/scans").json() == response.json()
    assert (
        reloaded.post(
            endpoint, json={"ignored": False}, headers={"Origin": "https://untrusted.example"}
        ).status_code
        == 403
    )
    for _ in range(2):
        restored = reloaded.post(endpoint, json={"ignored": False})
        assert restored.json()[0]["findings"][0]["issue_status"] == "open"
    assert not list((workspace / "lumon/runs/scans/.ignored").glob("*.json"))
    assert store.load(workspace, run.run_id) == run
    assert (
        client.post(
            endpoint.replace("findings/0", "findings/-1"), json={"ignored": True}
        ).status_code
        == 422
    )
    assert (
        client.post(
            endpoint.replace("findings/0", "findings/5"), json={"ignored": True}
        ).status_code
        == 422
    )
    assert (
        client.post(endpoint.replace("recorded", "missing"), json={"ignored": True}).status_code
        == 409
    )
    assert (
        client.post(
            endpoint.replace(str(workspace_id), str(uuid4())), json={"ignored": True}
        ).status_code
        == 404
    )
    other_id = client.post(
        "/api/workspaces/initialize", json={"path": str(tmp_path / "other"), "repositories": []}
    ).json()["workspace_id"]
    assert (
        client.post(
            endpoint.replace(str(workspace_id), str(other_id)), json={"ignored": True}
        ).status_code
        == 409
    )
    assert client.get(f"/api/workspaces/{other_id}/scans").json() == []


def test_scan_history_reconciles_abandoned_runs_without_inventing_elapsed_time(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)
    client = _client(service)
    workspace = tmp_path / "workspace"
    workspace_id = client.post(
        "/api/workspaces/initialize",
        json={"path": str(workspace), "repositories": []},
    ).json()["workspace_id"]
    store = ScanRunStore()
    run = ScanRun.start("interrupted-scan", 7)
    store.save(workspace, run)

    response = client.get(f"/api/workspaces/{workspace_id}/scans")

    assert response.status_code == 200
    receipt = response.json()[0]
    assert receipt["state"] == "failed"
    assert receipt["phase"] == "review"
    assert receipt["findings"] == []
    assert receipt["finished_at"] is None
    assert receipt["duration_seconds"] is None
    assert "interrupted" in receipt["failures"][0]
    assert receipt["hook_results"] == []
    assert store.load(workspace, run.run_id).state is ScanState.FAILED
    assert client.get(f"/api/workspaces/{workspace_id}/scans").json() == response.json()


def test_scan_stop_api_is_workspace_scoped_and_reports_the_control_state(tmp_path: Path) -> None:
    service = _service(tmp_path)
    client = _client(service)
    client.base_url = "http://127.0.0.1:15778"
    workspace = tmp_path / "workspace"
    workspace_id = client.post(
        "/api/workspaces/initialize", json={"path": str(workspace), "repositories": []}
    ).json()["workspace_id"]
    other_id = client.post(
        "/api/workspaces/initialize", json={"path": str(tmp_path / "other"), "repositories": []}
    ).json()["workspace_id"]
    run = ScanRun.start("active", 7)
    store = service.scan_service.run_store
    store.initialize_control(workspace, run.run_id)
    store.save(workspace, run)
    lock_path = service.registry.layout.root / "locks" / f"scan-{workspace_id}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    endpoint = f"/api/workspaces/{workspace_id}/scans/{run.run_id}/stop"
    with lock_path.open("a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert client.get(f"/api/workspaces/{workspace_id}/scans").json()[0]["stopping"] is False
        assert client.post(endpoint, headers={"Origin": "https://example.com"}).status_code == 403
        assert client.post(endpoint.replace(workspace_id, other_id)).status_code == 409
        assert client.post(endpoint.replace("active", "missing")).status_code == 409
        assert client.post(endpoint).status_code == 202
        assert client.post(endpoint).status_code == 202
        assert client.get(f"/api/workspaces/{workspace_id}/scans").json()[0]["stopping"] is True
        store.save(workspace, replace(run, state=ScanState.STOPPED, finished_at=run.started_at))
        assert client.post(endpoint).status_code == 409
    assert client.get(f"/api/workspaces/{workspace_id}/scans").json()[0]["state"] == "stopped"


def test_scan_stop_api_rejects_a_worker_without_stop_support(tmp_path: Path) -> None:
    service = _service(tmp_path)
    client = _client(service)
    workspace = tmp_path / "workspace"
    workspace_id = client.post(
        "/api/workspaces/initialize", json={"path": str(workspace), "repositories": []}
    ).json()["workspace_id"]
    service.scan_service.run_store.save(workspace, ScanRun.start("legacy", 7))
    lock_path = service.registry.layout.root / "locks" / f"scan-{workspace_id}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert client.get(f"/api/workspaces/{workspace_id}/scans").json()[0]["stopping"] is None
        response = client.post(f"/api/workspaces/{workspace_id}/scans/legacy/stop")
        assert response.status_code == 409
        assert "does not support stopping" in response.json()["error"]["message"]


def test_register_existing_workspace_returns_registry_item(tmp_path: Path) -> None:
    service = _service(tmp_path)
    target = tmp_path / "workspace"
    service.initializer.initialize(InitRequest(target))
    client = _client(service)

    response = client.post("/api/workspaces/register", json={"path": str(target)})

    assert response.status_code == 201
    assert response.json()["health"] == "ready"


def test_bundled_frontend_is_served_after_build(tmp_path: Path) -> None:
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "index.html").write_text("<h1>Lumon test</h1>", encoding="utf-8")
    client = _static_client(_service(tmp_path), static_dir)

    response = client.get("/")

    assert response.status_code == 200
    assert "Lumon test" in response.text


def test_dashboard_server_is_loopback_only_and_supports_injected_runner() -> None:
    captured: dict[str, object] = {}

    def runner(application: object, **options: object) -> None:
        captured["application"] = application
        captured.update(options)

    server = DashboardServer(
        browser_opener=lambda _: True,
        runner=runner,
    )
    server.run(port=0, open_browser=False)

    assert captured["host"] == "127.0.0.1"
    assert isinstance(captured["port"], int)
    assert int(captured["port"]) > 0


def test_dashboard_server_uses_fixed_default_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ports: list[int] = []
    captured: dict[str, object] = {}

    def select(requested: int) -> int:
        ports.append(requested)
        return requested

    def runner(application: object, **options: object) -> None:
        del application
        captured.update(options)

    monkeypatch.setenv("LUMON_HOME", str(tmp_path / "state"))
    monkeypatch.setattr("lumon.dashboard.server.select_port", select)
    DashboardServer(runner=runner).run(open_browser=False)

    assert ports == [15778]
    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 15778


def test_dashboard_server_selects_requested_workspace_in_browser_url() -> None:
    captured: dict[str, str] = {}

    def browser_opener(url: str) -> bool:
        captured["url"] = url
        return True

    def runner(application: object, **options: object) -> None:
        del application, options

    server = DashboardServer(
        browser_opener=browser_opener,
        runner=runner,
        initial_workspace_id=UUID("12345678-1234-5678-1234-567812345678"),
    )
    server.run(port=0, open_browser=True)

    assert captured["url"].endswith(
        "/?workspace=12345678-1234-5678-1234-567812345678&view=overview"
    )


def test_select_port_rejects_invalid_port() -> None:
    from lumon.errors import PreflightError

    with pytest.raises(PreflightError, match="between 0 and 65535"):
        select_port(-1)


def test_select_port_does_not_switch_when_requested_port_is_occupied() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        occupied_port = listener.getsockname()[1]
        with pytest.raises(PreflightError, match=f"port is unavailable: {occupied_port}"):
            select_port(occupied_port)


def test_auto_test_preflight_and_pilot_launch_use_the_workspace_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(tmp_path)
    client = _client(service)
    workspace = tmp_path / "workspace"
    workspace_id = client.post(
        "/api/workspaces/initialize", json={"path": str(workspace), "repositories": []}
    ).json()["workspace_id"]
    path = f"/api/workspaces/{workspace_id}"
    assert (
        client.put(
            path + "/settings", json={"jira": {"site": "qa.atlassian.net", "project": "QA"}}
        ).status_code
        == 200
    )
    prefix = path + "/auto-test"
    controls = client.get(prefix + "/settings")
    assert controls.status_code == 200 and controls.headers["cache-control"] == "no-store"
    snapshot = service.settings_store.raw_snapshot(UUID(workspace_id))
    requests: list[UUID] = []

    async def preflight(self: AutoTestService, workspace_id: UUID) -> PreflightReport:
        requests.append(workspace_id)
        return PreflightReport(
            ready=False,
            checks=(
                PreflightCheck(name="Codex CLI", status="ready", detail="Codex CLI is signed in."),
                PreflightCheck(
                    name="Repositories",
                    status="blocked",
                    detail="Select registered Workspace repositories.",
                ),
            ),
            qa_variables={"LUMON_QA_USER": True},
        )

    launched: list[tuple[str, ...]] = []

    class Worker:
        async def wait(self) -> int:
            return 0

    async def spawn(*args: str, **kwargs: object) -> Worker:
        launched.append(args)
        return Worker()

    monkeypatch.setattr(AutoTestService, "preflight", preflight)
    monkeypatch.setattr("lumon.dashboard.auto_test_routes.asyncio.create_subprocess_exec", spawn)
    report = client.get(prefix + "/preflight")
    assert report.status_code == 200 and report.headers["cache-control"] == "no-store"
    assert report.json()["qa_variables"] == {"LUMON_QA_USER": True}
    assert [check["name"] for check in report.json()["checks"]] == ["Codex CLI", "Repositories"]
    assert report.json()["checks"][1] == {
        "name": "Repositories",
        "status": "blocked",
        "detail": "Select registered Workspace repositories.",
    }
    assert requests == [UUID(workspace_id)]
    assert client.post(prefix + "/runs", json={"issue_key": "QA-1 --unexpected"}).status_code == 422
    assert client.post(prefix + "/runs", json={"issue_key": "WRONG-10"}).status_code == 422
    assert (
        client.post(
            prefix + "/runs", json={"issue_key": "QA-1", "retest": str(uuid4())}
        ).status_code
        == 422
    )
    assert (
        client.post(
            prefix + "/runs",
            json={"issue_key": "QA-1"},
            headers={"Origin": "https://example.invalid"},
        ).status_code
        == 403
    )
    assert not launched
    assert client.post(prefix + "/runs", json={"issue_key": "QA-1"}).status_code == 202
    assert len(launched) == 1
    assert launched[0][1:] == (
        "-m",
        "lumon",
        "auto-test",
        "poll",
        "--workspace-id",
        workspace_id,
        "--manual",
        "--json",
        "--issue-key",
        "QA-1",
    )
    assert service.settings_store.raw_snapshot(UUID(workspace_id)) == snapshot


def test_auto_test_detail_and_log_support_old_receipts_and_block_unsafe_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(tmp_path)
    client = _client(service)
    workspace_id = UUID(
        client.post(
            "/api/workspaces/initialize",
            json={"path": str(tmp_path / "workspace"), "repositories": []},
        ).json()["workspace_id"]
    )
    store = AutoTestService(service.registry, service.settings_store).store(workspace_id)
    run = AutoTestReceipt(
        workspace_id=workspace_id,
        run_id=uuid4(),
        issue_key="QA-1",
        issue_title="Fixture",
        jira_site="qa.atlassian.net",
    )
    store.save(run)
    path = f"/api/workspaces/{workspace_id}/auto-test/runs/{run.run_id}"
    receipt = store.directory(run.run_id) / "run.json"
    fields = {"current_case_id", "current_step", "total_steps", "blocked_origins", "has_log"}
    receipt.write_text(run.model_dump_json(exclude=fields))
    legacy = client.get(path)
    assert legacy.status_code == 200
    assert [legacy.json()[name] for name in ("current_case_id", "current_step", "total_steps")] == [
        None
    ] * 3
    assert not legacy.json()["has_log"] and not legacy.json()["blocked_origins"]
    assert client.get(path + "/log").text == ""

    case = Case(
        title="Expired survey",
        ac_refs=("AC-1",),
        primary_platform="ios",
        path="Sad",
        preconditions="確認 {{fixture}} 的資格",
        test_data="{{fixture}}",
        steps=(Step(platform="ios", action="打开 {{fixture} 的入口"),),
        expected="Open {{fixture}}",
    )
    reason = "Test data unavailable for {{fixture}}. Lookup failed."
    original = run.model_copy(
        update={
            "detail": reason,
            "report": AcceptanceReport(
                criteria=(), cases=(case, case), gaps=("Missing {{fixture}}",)
            ),
            "results": (
                CaseResult(case_id="TC-001", status="blocked", detail=reason),
                CaseResult(
                    case_id="TC-002",
                    status="review",
                    detail="Test data · isolated iOS API. Simulated data · UI only. Expired",
                ),
            ),
        }
    )
    legacy_receipt = original.model_dump(mode="json", exclude={"pending_evidence"})
    legacy_plan = legacy_receipt.pop("report")
    legacy_plan.pop("legacy_questions")
    legacy_plan["cases"][0]["preparation"] = {"options": [{"kind": "lookup"}]}
    legacy_receipt["plan"] = legacy_plan
    receipt.write_text(json.dumps(legacy_receipt))
    log = store.directory(run.run_id) / "run.log"
    log.write_text(reason)
    detail = client.get(path)
    assert detail.status_code == 200 and "{{fixture" not in detail.text
    assert "確認測試資料的資格" in detail.text and "打开测试数据的入口" in detail.text
    assert [item["simulated"] for item in detail.json()["cases"]] == [False, True]
    assert "{{fixture" not in client.get(path + "/log").text
    assert store.load(run.run_id) == original and log.read_text() == reason
    assert json.loads(receipt.read_text()) == legacy_receipt
    recovered = original.model_copy(
        update={
            "status": "completed",
            "detail": "",
            "results": (
                original.results[0].model_copy(update={"superseded_by": "TC-002"}),
                CaseResult(case_id="TC-002", status="passed", simulated=False, detail="Verified"),
            ),
        }
    )
    store.save(recovered)
    report = client.get(path).json()
    assert report["counts"] == {"passed": 1}
    assert report["cases"][0]["superseded_by"] == "TC-002"
    assert report["cases"][0]["status"] == "blocked"
    history = client.get(f"/api/workspaces/{workspace_id}/auto-test/runs").json()
    assert history["runs"][0]["counts"] == {"passed": 1}
    store.save(
        run.model_copy(
            update={
                "current_case_id": "TC-004",
                "current_step": 2,
                "total_steps": 5,
                "blocked_origins": ("https://outside.example.test",),
            }
        )
    )
    monkeypatch.setenv("LUMON_QA_LOG_USER", "fixture-login-value")
    build_command = "xcodebuild -scheme Fixture -sdk iphonesimulator"
    settings = service.settings_store.load(workspace_id)
    ios = PlatformProfile(
        name="Mobile",
        platform="ios",
        repository="app",
        environments=(PlatformEnvironment(name="QA", kind="test", build_command=build_command),),
    )
    service.settings_store.save(
        replace(settings, auto_test=settings.auto_test.model_copy(update={"platforms": (ios,)}))
    )
    log.write_text(
        "Execution reached step 2\npassword=private-fixture\nfixture-login-value\n"
        f"{build_command}\n"
    )
    active = client.get(path).json()
    assert active["current_case_id"] == "TC-004"
    assert active["current_step"] == 2 and active["total_steps"] == 5
    assert active["blocked_origins"] == ["https://outside.example.test"] and active["has_log"]
    result = client.get(path + "/log")
    assert result.status_code == 200 and result.headers["content-type"].startswith("text/plain")
    assert result.headers["cache-control"] == "no-store"
    assert result.text == "Execution reached step 2\npassword=[REDACTED]\n[REDACTED]\n[REDACTED]\n"
    log.unlink()
    log.symlink_to(receipt)
    assert client.get(path + "/log").is_error
    assert not client.get(path).json()["has_log"]
    store.save(run.model_copy(update={"workspace_id": uuid4()}))
    assert client.get(path + "/log").is_error


def test_dashboard_reports_live_and_stale_daemon_without_modifying_pid(tmp_path: Path) -> None:
    service = _service(tmp_path)
    pid = service.registry.layout.root / "agent.pid"
    pid.parent.mkdir(exist_ok=True)
    client = _client(service)
    pid.write_text(str(os.getpid()))
    live = client.get("/api/agent/settings").json()
    assert live["daemon_running"] and live["daemon_pid"] == os.getpid()
    pid.write_text("2147483647")
    stopped = client.get("/api/agent/settings").json()
    assert not stopped["daemon_running"] and stopped["daemon_pid"] is None
    assert pid.exists()


def test_jql_preview_is_read_only_scoped_and_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _service(tmp_path)
    client = _client(service)
    workspace_id = UUID(
        client.post("/api/workspaces/initialize", json={"path": str(tmp_path / "empty")}).json()[
            "workspace_id"
        ]
    )
    endpoint = f"/api/workspaces/{workspace_id}/settings"
    preview = endpoint + "/jira/preview"
    query = {"jql": 'status = "Ready" OR summary ~ "order by" ORDER BY Rank ASC'}
    assert client.post(preview, json=query).json()["error"] == "configuration"
    assert client.put(
        endpoint, json={"jira": {"site": "team.atlassian.net", "project": "TEAM"}}
    ).is_success
    before = service.settings_store.raw_snapshot(workspace_id)
    replies = iter(
        [
            (
                0,
                b'{"data":{"issues":[{"key":"TEAM-3","summary":"Title token: private",'
                b'"description":"private"}]}}',
            ),
            (0, b'{"data":{"issues":[]}}'),
            (1, b'{"error":{"code":"AUTH_EXPIRED","message":"private"}}'),
            (1, b'{"error":{"code":"FORBIDDEN","message":"private"}}'),
            (1, b'{"error":{"code":"INVALID_JQL","message":"private"}}'),
            (0, b'{"data":{"issues":[{"key":"OTHER-1","summary":"private"}]}}'),
            (0, b"invalid private"),
            (0, b'{"data":{"issues":[],"isLast":false}}'),
        ]
    )

    async def read(
        binary: str, namespace: str, *args: str, site: str, **kwargs: object
    ) -> tuple[int, bytes]:
        assert (binary, namespace, site) == ("twg", "workitem", "team.atlassian.net")
        assert args == (
            "query",
            "--jql",
            '(status = "Ready" OR summary ~ "order by") AND project = TEAM ORDER BY Rank ASC',
            "--fields",
            "summary",
            "--first",
            "5",
        )
        return next(replies)

    monkeypatch.setattr("lumon.tools.jira_delivery.run_twg_jira", read)
    assert (
        client.post(preview, json=query, headers={"Origin": "https://bad.example"}).status_code
        == 403
    )
    for bad in [
        {"jql": ""},
        {"jql": "ORDER BY key"},
        {"jql": "private" * 1400},
        {"jql": "private\0"},
        {**query, "site": "private"},
    ]:
        response = client.post(preview, json=bad)
        assert response.json()["error"] == "syntax" and "private" not in response.text
    response = client.post(preview, json=query)
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["issues"] == [{"key": "TEAM-3", "summary": "Title token: [REDACTED]"}]
    for error in [
        None,
        "login",
        "permission",
        "syntax",
        "unavailable",
        "unavailable",
        "unavailable",
    ]:
        response = client.post(preview, json=query)
        assert response.json() == {"error": error, "issues": []}
        assert "private" not in response.text

    async def five_matches(*args: object, **kwargs: object) -> tuple[int, bytes]:
        matches = [
            {
                "key": f"TEAM-{i}",
                "summary": "user@example.org https://private.example password='private value' "
                + "x" * 200,
            }
            for i in range(1, 6)
        ]
        return 0, json.dumps({"data": {"issues": matches, "isLast": False}}).encode()

    monkeypatch.setattr("lumon.tools.jira_delivery.run_twg_jira", five_matches)
    matches = client.post(preview, json=query).json()["issues"]
    assert [issue["key"] for issue in matches] == [f"TEAM-{i}" for i in range(1, 6)]
    assert all(
        len(issue["summary"]) == 180
        and issue["summary"].startswith("[REDACTED] [REDACTED] password: [REDACTED] xxx")
        for issue in matches
    )

    for failure, kind in [(FileNotFoundError, "missing"), (TimeoutError, "timeout")]:
        monkeypatch.setattr(
            "lumon.tools.jira_delivery.run_twg_jira", AsyncMock(side_effect=failure("private"))
        )
        assert client.post(preview, json=query).json() == {"issues": [], "error": kind}
    assert service.settings_store.raw_snapshot(workspace_id) == before


def test_feishu_access_requires_observed_identity_and_local_approval(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service.agent_config_store.save(
        AgentConfig(feishu_app_id="cli_test", feishu_app_secret="test-secret")
    )
    service.feishu_directory = FeishuDirectory(
        lookup=lambda _app, _secret, _chats, _users: FeishuDisplayNames(
            user_names={"ou_new": "Alex"}
        )
    )
    store = AgentSessionStore(service.agent_config_store.layout.root)
    client = _client(service)
    path = "/api/agent/access"
    headers = {"Origin": "http://localhost", "Host": "localhost"}
    body = {"app_id": "cli_test", "subject_id": "ou_new", "kind": "user", "status": "allowed"}
    assert client.get(path).json()["entries"] == []
    assert client.put(path, json=body, headers=headers).status_code == 409
    message = InboundMessage(
        event_id="evt",
        message_id="msg",
        chat_id="oc_test",
        chat_type="p2p",
        text="never log this",
        sender_id="ou_new",
        sender_type="user",
    )
    assert store.access.admit("cli_test", message) is None
    response = client.get(path)
    assert response.json()["entries"][0]["name"] == "Alex"
    assert "never log this" not in response.text and "test-secret" not in response.text
    assert client.put(path, json=body).status_code == 403
    assert client.put(path, json=body, headers={"Origin": "https://example.com"}).status_code == 403
    assert client.put(path, json={**body, "app_id": "old"}, headers=headers).status_code == 409
    assert client.put(path, json={**body, "status": "owner"}, headers=headers).status_code == 422
    for status in ("ignored", "pending", "allowed", "pending"):
        change = client.put(path, json={**body, "status": status}, headers=headers)
        assert change.status_code == 204
        assert (store.access.admit("cli_test", message) is not None) == (status == "allowed")
        assert client.get(path).json()["entries"][0]["status"] == status
