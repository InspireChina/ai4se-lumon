"""Dashboard use cases over the typed Workspace and profile modules."""

from __future__ import annotations

import asyncio
import hashlib
import os
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from itertools import islice
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

from lumon.agents.agent.access import AccessEntry, AccessKind, AccessStatus
from lumon.agents.agent.config import (
    AgentConfig,
    AgentConfigStore,
    AgentReasoningEffort,
    ObservabilityConfig,
)
from lumon.agents.agent.daemon import live_pid
from lumon.agents.agent.runner import agent_codex_environment
from lumon.agents.agent.session_store import AgentSessionStore
from lumon.auto_test.jira_columns import jira_columns
from lumon.capabilities.catalog import CapabilityCatalog, CapabilityValidationError
from lumon.capabilities.model import CapabilityDefinition
from lumon.dashboard.chat_history import (
    AgentChatHistory,
    ChatInteractionDetail,
    ChatInteractionPage,
    ChatKind,
)
from lumon.dashboard.folder_picker import FolderPicker
from lumon.delivery.control import request_stop
from lumon.delivery.execution import start_resume
from lumon.delivery.model import (
    DeliveryActivity,
    DeliveryPoll,
    DeliveryPollState,
    DeliveryRun,
    DeliveryState,
)
from lumon.delivery.scheduler import (
    DeliveryScheduler,
    LaunchdDeliveryScheduler,
    delivery_receipt_lock,
    execution_lock,
)
from lumon.delivery.service import DeliveryService
from lumon.errors import (
    AgentConfigError,
    InvalidInputError,
    LumonError,
    PreflightError,
    WorkspaceNotFoundError,
)
from lumon.flows.catalog import FlowCatalog, FlowValidationError
from lumon.flows.defaults import ensure_planning_workflows
from lumon.flows.model import FlowDefinition
from lumon.flows.planning import available_skill, resolve_workflow
from lumon.flows.scheduler import FlowScheduler, LaunchdFlowScheduler
from lumon.flows.service import FlowService
from lumon.flows.store import FlowRun
from lumon.scan.model import ScanRun, ScanState
from lumon.scan.scheduler import LaunchdScanScheduler, ScanScheduler
from lumon.scan.service import ScanService
from lumon.scenarios import ScenarioOverrides
from lumon.skills.manager import CodexSkillManager, SkillInventory
from lumon.skills.settings import WorkspaceSkillSettings
from lumon.tools.codex_mcp import CodexMcpManager, McpDiscovery, McpInventory, McpNewServer
from lumon.tools.codex_models import CodexModel, CodexModelCatalog
from lumon.tools.codex_status import CodexCliStatus, CodexCliUpdateChecker
from lumon.tools.feishu_directory import FeishuDirectory
from lumon.tools.feishu_webhook import FeishuWebhookSender, WebhookTestResult, validate_webhook_url
from lumon.tools.github_repositories import GithubRepository, repository_spec
from lumon.tools.jira_delivery import JqlPreview, preview_jql
from lumon.tools.setup import SetupInspector, SetupReport
from lumon.tools.storage import transaction
from lumon.tools.twg_jira import JiraConnectionResult, verify_jira_connection
from lumon.visual import environment
from lumon.workspace.config import WorkspaceConfig, load_workspace_config
from lumon.workspace.initializer import WorkspaceInitializer
from lumon.workspace.layout import WorkspaceLayout
from lumon.workspace.manifest import load_manifest
from lumon.workspace.model import InitRequest, InitResult
from lumon.workspace.registry import WorkspaceRegistration, WorkspaceRegistry
from lumon.workspace.repositories import RepositoryProvisioner, spec_from_url
from lumon.workspace.settings import (
    DEFAULT_FLOW_SCHEDULE,
    AutoDeliverySettings,
    AutoScanSettings,
    DeliveryPublishMode,
    DeliveryStatuses,
    FeishuWebhookSettings,
    FlowScheduleSettings,
    JiraSettings,
    WorkspaceSettings,
    WorkspaceSettingsStore,
    masked_secret,
    masked_webhook_url,
    validate_delivery_jira_site,
    validate_delivery_jql,
    validate_delivery_target_branch,
)

WorkspaceHealth = Literal["ready", "missing", "invalid"]
RepositoryHealth = Literal["ready", "unhealthy"]


def _read_repository_config(path: Path, expected_version: str) -> tuple[bytes, WorkspaceConfig]:
    if path.is_symlink():
        raise PreflightError("Repository configuration must not be a symlink.")
    original = path.read_bytes()
    config = load_workspace_config(path)
    if hashlib.sha256(original).hexdigest() != expected_version:
        raise PreflightError("Repository settings changed. Refresh and try again.")
    if config.as_toml().encode() != original:
        raise PreflightError(
            "Repository configuration has custom formatting; changes were preserved."
        )
    return original, config


def _write_repository_config(path: Path, original: bytes, config: WorkspaceConfig) -> None:
    descriptor, temporary_name = tempfile.mkstemp(prefix=".repositories-", dir=path.parent)
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        config.write(temporary)
        os.chmod(temporary, path.stat().st_mode & 0o777)
        if path.is_symlink() or path.read_bytes() != original:
            raise PreflightError("Repository settings changed. Refresh and try again.")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@dataclass(frozen=True, slots=True)
class WorkspaceListItem:
    """A registry entry plus the current filesystem health of its Workspace."""

    registration: WorkspaceRegistration
    health: WorkspaceHealth
    detail: str


@dataclass(frozen=True, slots=True)
class RepositoryOverview:
    """Safe Repository metadata shown in the Dashboard overview."""

    name: str
    path: Path
    branch: str
    health: RepositoryHealth
    detail: str
    remote_only: bool = False
    mcp_server: str | None = None
    remote_name: str | None = None
    auto_scan: bool = True
    auto_delivery: bool = True


@dataclass(frozen=True, slots=True)
class WorkflowScheduleView:
    """Saved schedule metadata, without a workflow's instructions or credentials."""

    flow_id: str
    name: str
    enabled: bool
    schedule_expression: str


@dataclass(frozen=True, slots=True)
class WorkspaceOverview:
    """The read-only summary of one registered Workspace."""

    workspace_id: UUID
    name: str
    path: Path
    created_at: str
    lumon_version: str
    repositories: tuple[RepositoryOverview, ...]
    repositories_version: str = ""
    workflow_schedules: tuple[WorkflowScheduleView, ...] = ()


@dataclass(frozen=True, slots=True)
class WebhookSettingsView:
    """A display-safe Webhook view that never contains its saved URL."""

    enabled: bool
    configured: bool
    masked_url: str | None


@dataclass(frozen=True, slots=True)
class AutoDeliverySettingsView:
    """Display-safe Auto Delivery permission for one Workspace."""

    enabled: bool
    feishu_notifications: bool
    statuses: DeliveryStatuses | None
    schedule_expression: str
    jira_site: str
    trigger_jql: str
    publish_mode: DeliveryPublishMode
    target_branch: str


@dataclass(frozen=True, slots=True)
class AutoScanSettingsView:
    """Display-safe Auto Scan configuration for one Workspace."""

    enabled: bool
    lookback_days: int
    create_jira_bugs: bool
    schedule_expression: str
    workflow_description: str


@dataclass(frozen=True, slots=True)
class WorkspaceSettingsView:
    """The display-safe settings view for one Workspace."""

    workspace_id: UUID
    feishu_webhook: WebhookSettingsView
    auto_delivery: AutoDeliverySettingsView
    auto_scan: AutoScanSettingsView
    jira: JiraSettings
    jira_configured: bool


@dataclass(frozen=True, slots=True)
class FlowSummaryView:
    """Display-safe metadata for one Workspace flow."""

    flow_id: str
    name: str
    enabled: bool
    brief: str
    path: str
    valid: bool
    error: str | None = None


@dataclass(frozen=True, slots=True)
class FlowDocumentView:
    """One validated flow document returned to the local Dashboard editor."""

    flow_id: str
    name: str
    enabled: bool
    brief: str
    path: str
    valid: bool
    content: str
    schedule_enabled: bool = False
    schedule_expression: str = DEFAULT_FLOW_SCHEDULE
    error: str | None = None


@dataclass(frozen=True, slots=True)
class CapabilitySummaryView:
    """Display-safe metadata for one Workspace capability."""

    capability_id: str
    name: str
    enabled: bool
    brief: str
    path: str
    valid: bool
    error: str | None = None


@dataclass(frozen=True, slots=True)
class CapabilityDocumentView:
    """One validated capability document returned to the local Dashboard editor."""

    capability_id: str
    name: str
    enabled: bool
    brief: str
    path: str
    valid: bool
    content: str
    error: str | None = None


@dataclass(frozen=True, slots=True)
class AgentObservabilitySettingsView:
    """Display-safe Langfuse settings for the local Agent."""

    enabled: bool
    provider: str
    base_url: str
    sample_rate: float
    public_key_configured: bool
    secret_key_configured: bool
    public_key_masked: str | None
    secret_key_masked: str | None


@dataclass(frozen=True, slots=True)
class AgentSettingsView:
    """Display-safe global Agent settings."""

    daemon_pid: int | None

    enabled: bool
    default_workspace_id: UUID | None
    agent_provider: str
    agent_model: str
    agent_reasoning_effort: str
    scenario_overrides: ScenarioOverrides
    feishu_app_id: str
    feishu_app_configured: bool
    feishu_app_secret_masked: str | None
    observability: AgentObservabilitySettingsView


@dataclass(frozen=True, slots=True)
class AgentObservabilitySettingsUpdate:
    """Requested Langfuse settings with optional secret replacements."""

    enabled: bool
    base_url: str
    sample_rate: float
    public_key: str | None = None
    secret_key: str | None = None
    clear_credentials: bool = False


@dataclass(frozen=True, slots=True)
class AgentSettingsUpdate:
    """Requested global Agent settings."""

    enabled: bool
    default_workspace_id: UUID | None
    agent_model: str
    agent_reasoning_effort: AgentReasoningEffort
    feishu_app_id: str
    feishu_app_secret: str | None
    observability: AgentObservabilitySettingsUpdate
    scenario_overrides: ScenarioOverrides | None = None


class DashboardService:
    """Coordinate Dashboard use cases behind a small typed interface."""

    def __init__(
        self,
        state_root: Path | None = None,
        registry: WorkspaceRegistry | None = None,
        settings_store: WorkspaceSettingsStore | None = None,
        initializer: WorkspaceInitializer | None = None,
        webhook_sender: FeishuWebhookSender | None = None,
        repository_provisioner: RepositoryProvisioner | None = None,
        folder_picker: Callable[[], Path | None] | None = None,
        agent_config_store: AgentConfigStore | None = None,
        delivery_scheduler: DeliveryScheduler | None = None,
        scan_scheduler: ScanScheduler | None = None,
        scan_service: ScanService | None = None,
        flow_scheduler: FlowScheduler | None = None,
        feishu_directory: FeishuDirectory | None = None,
        model_loader: Callable[[], Awaitable[tuple[CodexModel, ...]]] | None = None,
        codex_update_checker: CodexCliUpdateChecker | None = None,
        mcp_manager: CodexMcpManager | None = None,
        skill_manager: CodexSkillManager | None = None,
        flow_service: FlowService | None = None,
        setup_inspector: SetupInspector | None = None,
    ) -> None:
        self.registry = registry or WorkspaceRegistry(state_root)
        self.settings_store = settings_store or WorkspaceSettingsStore(
            state_root or self.registry.layout.root
        )
        agent_state_root = state_root or self.registry.layout.root
        self.agent_config_store = agent_config_store or AgentConfigStore(agent_state_root)
        home = self.agent_config_store.codex_home
        environment = agent_codex_environment(home)
        self.setup_inspector = setup_inspector or SetupInspector(codex_home=home)
        self.chat_history = AgentChatHistory(agent_state_root)
        self.feishu_directory = feishu_directory or FeishuDirectory()
        self._model_loader = model_loader or CodexModelCatalog(environment=environment).list_models
        self._codex_update_checker = codex_update_checker or CodexCliUpdateChecker(
            environment=environment
        )
        self._mcp_manager = mcp_manager or CodexMcpManager(environment=environment)
        self._skill_manager = skill_manager or CodexSkillManager(
            environment=environment, settings=WorkspaceSkillSettings(self.registry.layout.root)
        )
        self.initializer = initializer or WorkspaceInitializer(
            registry=self.registry,
            settings_store=self.settings_store,
        )
        self.webhook_sender = webhook_sender or FeishuWebhookSender()
        self.repository_provisioner = repository_provisioner or RepositoryProvisioner()
        self._folder_picker = folder_picker or FolderPicker().choose
        self.delivery_scheduler = delivery_scheduler or LaunchdDeliveryScheduler(
            self.registry.layout.root
        )
        self.scan_scheduler = scan_scheduler or LaunchdScanScheduler(self.registry.layout.root)
        skills_root = self.initializer.skill_installer.skills_root
        self.flow_scheduler = flow_scheduler or LaunchdFlowScheduler(
            self.registry.layout.root, skills_root=skills_root
        )
        self.flow_service = flow_service or FlowService(
            self.registry,
            self.agent_config_store,
            skills_root=skills_root,
            skill_manager=self._skill_manager,
        )
        self.scan_service = scan_service or ScanService(
            state_root=self.registry.layout.root,
            registry=self.registry,
            settings_store=self.settings_store,
            agent_config_store=self.agent_config_store,
        )
        self.delivery_service = DeliveryService(settings_store=self.settings_store)

    def setup_report(self) -> SetupReport:
        """Inspect dependencies without starting services or changing credentials."""
        return self.setup_inspector.inspect()

    def list_workspaces(self) -> tuple[WorkspaceListItem, ...]:
        """Return registered Workspaces without scanning unregistered directories."""

        return tuple(self._health(item) for item in self.registry.list())

    def select_workspace_folder(self) -> Path | None:
        """Open the local folder selector for the Dashboard onboarding flow."""

        return self._folder_picker()

    def register_workspace(self, path: Path) -> WorkspaceRegistration:
        """Validate and register an existing Workspace, creating its profile."""

        canonical = path.expanduser().resolve()
        layout = WorkspaceLayout.from_root(canonical)
        manifest = load_manifest(layout.manifest)
        with self.registry.locked(), self.settings_store.locked(manifest.workspace_id):
            registry_snapshot = self.registry.raw_snapshot()
            profile_snapshot = self.settings_store.raw_snapshot(manifest.workspace_id)
            try:
                registration = self.registry.register(canonical)
                self.settings_store.ensure(manifest.workspace_id)
                return registration
            except (LumonError, OSError):
                self.settings_store.restore_raw(manifest.workspace_id, profile_snapshot)
                self.registry.restore_raw(registry_snapshot)
                raise

    def initialize_workspace(
        self,
        path: Path,
        name: str | None,
        repository_urls: tuple[str, ...],
        remote_repositories: tuple[GithubRepository, ...] = (),
    ) -> tuple[InitResult, WorkspaceRegistration]:
        """Initialize through the CLI domain flow and return the new registry entry."""

        specifications = tuple(spec_from_url(url) for url in repository_urls) + tuple(
            repository_spec(item) for item in remote_repositories
        )
        result = self.initializer.initialize(
            InitRequest(path, name=name, repositories=specifications)
        )
        registration = self.registry.find_by_path(result.workspace)
        if registration is None:
            raise PreflightError(
                f"Workspace was initialized but not registered: {result.workspace}"
            )
        self._set_default_for_sole_workspace()
        return result, registration

    def add_remote_repositories(
        self, workspace_id: UUID, expected_version: str, repositories: tuple[GithubRepository, ...]
    ) -> None:
        registration = self._require(workspace_id)
        if not repositories:
            raise InvalidInputError("Select at least one Repository.")
        specs = tuple(repository_spec(item) for item in repositories)
        path = WorkspaceLayout.from_root(registration.path).workspace_config
        with transaction(path.parent / ".repository-settings.lock"):
            original, config = _read_repository_config(path, expected_version)
            preparations = self.repository_provisioner.prepare(
                registration.path, specs, config.repositories
            )
            additions = {item.record.name: item.record for item in preparations if item.record}
            merged = [additions.pop(item.name, item) for item in config.repositories]
            merged.extend(additions.values())
            _write_repository_config(path, original, replace(config, repositories=tuple(merged)))

    def update_repository_scopes(
        self,
        workspace_id: UUID,
        expected_version: str,
        scopes: tuple[tuple[str, bool, bool], ...],
    ) -> str:
        path = WorkspaceLayout.from_root(self._require(workspace_id).path).workspace_config
        with transaction(path.parent / ".repository-settings.lock"):
            original, config = _read_repository_config(path, expected_version)
            by_name = {name: (scan, delivery) for name, scan, delivery in scopes}
            if len(by_name) != len(scopes) or set(by_name) != {r.name for r in config.repositories}:
                raise InvalidInputError("Repository scope does not match this Workspace.")
            updated = replace(
                config,
                repositories=tuple(
                    replace(
                        item, auto_scan=by_name[item.name][0], auto_delivery=by_name[item.name][1]
                    )
                    for item in config.repositories
                ),
            )
            version = hashlib.sha256(updated.as_toml().encode()).hexdigest()
            _write_repository_config(path, original, updated)
            return version

    def repository_branches(self, workspace_id: UUID, name: str) -> tuple[str, ...]:
        """List branches only for a Repository registered in this Workspace."""

        root = self._require(workspace_id).path
        config = load_workspace_config(WorkspaceLayout.from_root(root).workspace_config)
        record = next((item for item in config.repositories if item.name == name), None)
        if record is None:
            raise InvalidInputError("Repository is not registered in this Workspace.")
        return self.repository_provisioner.list_branches(root, record)

    def update_repository_branch(
        self, workspace_id: UUID, name: str, expected_version: str, branch: str
    ) -> str:
        """Save an existing remote branch for future runs, preserving checkouts and worktrees."""

        branch = validate_delivery_target_branch(branch)
        if not branch:
            raise InvalidInputError("Repository target branch must not be empty.")
        root = self._require(workspace_id).path
        path = WorkspaceLayout.from_root(root).workspace_config
        with transaction(path.parent / ".repository-settings.lock"):
            original, config = _read_repository_config(path, expected_version)
            record = next((item for item in config.repositories if item.name == name), None)
            if record is None:
                raise InvalidInputError("Repository is not registered in this Workspace.")
            if branch == record.branch:
                return expected_version
            if branch not in self.repository_provisioner.list_branches(root, record):
                raise InvalidInputError("Target branch no longer exists. Reload the branch list.")
            updated = replace(
                config,
                repositories=tuple(
                    replace(item, branch=branch) if item.name == name else item
                    for item in config.repositories
                ),
            )
            version = hashlib.sha256(updated.as_toml().encode()).hexdigest()
            _write_repository_config(path, original, updated)
            return version

    def overview(self, workspace_id: UUID) -> WorkspaceOverview:
        """Read identity, Repository health and saved schedules without changing jobs."""

        registration = self._require(workspace_id)
        layout = WorkspaceLayout.from_root(registration.path)
        manifest = load_manifest(layout.manifest)
        config = load_workspace_config(layout.workspace_config)
        repositories: list[RepositoryOverview] = []
        for record in config.repositories:
            ok, detail = self.repository_provisioner.inspect(layout.root, record)
            repositories.append(
                RepositoryOverview(
                    name=record.name,
                    path=layout.root / record.path,
                    branch=record.branch,
                    health="ready" if ok else "unhealthy",
                    detail=detail,
                    remote_only=bool(
                        record.mcp_server and not (layout.root / record.path).exists()
                    ),
                    mcp_server=record.mcp_server,
                    remote_name=urlsplit(record.url).path.strip("/").removesuffix(".git"),
                    auto_scan=record.auto_scan,
                    auto_delivery=record.auto_delivery,
                )
            )
        return WorkspaceOverview(
            workspace_id=manifest.workspace_id,
            name=manifest.name,
            path=layout.root,
            created_at=manifest.created_at,
            lumon_version=manifest.lumon_version,
            repositories=tuple(repositories),
            repositories_version=hashlib.sha256(layout.workspace_config.read_bytes()).hexdigest(),
            workflow_schedules=_workflow_schedules(
                layout.root,
                self.settings_store.load(workspace_id).flow_schedules,
                self.initializer.skill_installer.skills_root,
                WorkspaceSkillSettings(self.registry.layout.root),
                workspace_id,
            ),
        )

    def settings(self, workspace_id: UUID) -> WorkspaceSettingsView:
        """Read display-safe settings for one registered Workspace."""

        self._require(workspace_id)
        settings = self.settings_store.load(workspace_id)
        return _settings_view(settings)

    def visual_environment(
        self, workspace_id: UUID, *, refresh: bool = False
    ) -> environment.EnvironmentSnapshot:
        """Read host prerequisites separately from project or application verification."""
        self._require(workspace_id)
        return environment.get_environment(refresh=refresh)

    def scans(self, workspace_id: UUID) -> tuple[ScanRun, ...]:
        """Return recent Auto Scan receipts for one Workspace."""

        registration = self._require(workspace_id)
        runs = self.scan_service.list_runs(registration.path)
        return self.scan_service.run_store.with_ignored_findings(registration.path, runs)

    def retry_scan_publish(self, workspace_id: UUID, run_id: str) -> ScanRun:
        self._require(workspace_id)
        self.scan_service.retry_publish(workspace_id, run_id)
        return next(run for run in self.scans(workspace_id) if run.run_id == run_id)

    def stop_scan(self, workspace_id: UUID, run_id: str) -> None:
        """Request cancellation from the scan worker for this Workspace."""

        self._require(workspace_id)
        self.scan_service.request_stop(workspace_id, run_id)

    def scan_stopping(self, workspace_id: UUID, run: ScanRun) -> bool | None:
        if run.state != ScanState.RUNNING:
            return None
        workspace = self._require(workspace_id).path
        return self.scan_service.run_store.stop_requested(workspace, run.run_id)

    def ignore_scan_finding(
        self, workspace_id: UUID, run_id: str, finding_index: int, *, ignored: bool = True
    ) -> tuple[ScanRun, ...]:
        """Save a Workspace-local ignore choice and return refreshed history."""

        workspace = self._require(workspace_id).path
        store = self.scan_service.run_store
        if ignored:
            store.ignore_finding(workspace, run_id, finding_index)
        else:
            store.unignore_finding(workspace, run_id, finding_index)
        return self.scans(workspace_id)

    def deliveries(
        self, workspace_id: UUID, *, include_polls: bool = True
    ) -> tuple[tuple[DeliveryRun, ...], tuple[DeliveryPoll, ...]]:
        """Read Story history and scheduled checks without disrupting active work."""

        workspace = self._require(workspace_id).path
        store = self.delivery_service.run_store
        if include_polls:
            runs, polls = store.history(workspace)
        else:
            # Show Stories first. Only a complete refresh may recover interrupted polls.
            runs, polls = store.list(workspace), ()
        if any(
            poll.workspace_id == workspace_id and poll.state == DeliveryPollState.RUNNING
            for poll in polls
        ):
            with execution_lock(self.registry.layout.root, workspace_id, skip_if_busy=True) as fd:
                with delivery_receipt_lock(
                    self.registry.layout.root, workspace_id, skip_if_busy=True
                ) as acquired:
                    if fd is not None and acquired:
                        self.delivery_service.recover_interrupted_polls(workspace, workspace_id)
            if fd is not None and acquired:
                runs, polls = store.history(workspace)
        visible_runs = (
            run
            for run in runs
            if run.workspace_id in {None, workspace_id}
            and not store.history_deleted(workspace, run.run_id)
        )
        workspace_polls = (poll for poll in polls if poll.workspace_id == workspace_id)
        return tuple(islice(visible_runs, 50)), tuple(islice(workspace_polls, 50))

    def resume_delivery(self, workspace_id: UUID, run_id: str, *, attempt: int) -> None:
        start_resume(
            state_root=self.registry.layout.root,
            workspace=self._require(workspace_id).path,
            workspace_id=workspace_id,
            run_id=run_id,
            attempt=attempt,
        )

    def stop_delivery(self, workspace_id: UUID, run_id: str, *, attempt: int) -> None:
        with delivery_receipt_lock(self.registry.layout.root, workspace_id, wait=True):
            request_stop(
                self.delivery_service.run_store,
                self._require(workspace_id).path,
                workspace_id,
                run_id,
                attempt=attempt,
            )

    def delivery_stopping(self, workspace_id: UUID, run: DeliveryRun) -> bool | None:
        if not run.poll_id or run.state != DeliveryState.RUNNING:
            return None
        return self.delivery_service.run_store.stop_requested(
            self._require(workspace_id).path, run.poll_id
        )

    def delete_delivery_history(self, workspace_id: UUID, run_id: str) -> None:
        """Soft-delete one finished Story history entry, never an active delivery."""

        workspace = self._require(workspace_id).path
        with delivery_receipt_lock(self.registry.layout.root, workspace_id):
            store = self.delivery_service.run_store
            run = store.load(workspace, run_id)
            if run.workspace_id not in {None, workspace_id}:
                raise PreflightError("Delivery record does not belong to this Workspace.")
            if run.poll_id:
                poll = store.load_poll(workspace, run.poll_id)
                if poll.state == DeliveryPollState.RUNNING:
                    raise PreflightError("An active Delivery poll cannot be changed.")
            store.delete_history(workspace, run_id)

    def delivery_activity(self, workspace_id: UUID, run_id: str) -> tuple[DeliveryActivity, ...]:
        """Read summaries only for a recorded run in the selected Workspace."""

        workspace = self._require(workspace_id).path
        store = self.delivery_service.run_store
        directory = store.path_for(workspace, run_id)
        if (directory / "poll.json").is_file():
            owner = store.load_poll(workspace, run_id).workspace_id
        else:
            owner = store.load(workspace, run_id).workspace_id
        if owner not in {None, workspace_id}:
            raise PreflightError("Delivery record does not belong to this Workspace.")
        return store.activity(workspace, run_id)

    def chat_conversations(
        self,
        workspace_id: UUID,
        *,
        kind: ChatKind = "all",
        search: str = "",
        limit: int = 20,
        offset: int = 0,
    ) -> ChatInteractionPage:
        """List locally recorded Agent executions for a registered Workspace."""

        self._require(workspace_id)
        page = self.chat_history.conversations(
            workspace_id, kind=kind, search=search, limit=limit, offset=offset
        )
        if not page.items:
            return page
        try:
            config = self.agent_config_store.load()
        except AgentConfigError:
            return page
        groups = tuple(
            item.chat_id
            for item in page.items
            if item.chat_type.casefold() not in {"p2p", "private", "dm"}
        )
        names = self.feishu_directory.resolve(
            config, groups, tuple(item.sender_id for item in page.items)
        )
        return replace(
            page,
            items=tuple(
                replace(
                    item,
                    chat_name=names.chat_names.get(item.chat_id),
                    sender_name=names.user_names.get(item.sender_id),
                )
                for item in page.items
            ),
        )

    def chat_interaction(self, workspace_id: UUID, run_id: str) -> ChatInteractionDetail | None:
        """Read one execution's message pair without loading prompts or telemetry."""

        self._require(workspace_id)
        return self.chat_history.interaction(workspace_id, run_id)

    def start_scan(self, workspace_id: UUID) -> ScanRun:
        """Start a manual Auto Scan even when its schedule is disabled."""

        return self.scan_service.start(self._require(workspace_id).path, workspace_id)

    def scan_artifact(self, workspace_id: UUID, run_id: str, kind: str) -> Path:
        """Return a safe report artifact path for the local Dashboard."""

        registration = self._require(workspace_id)
        return self.scan_service.artifact_path(registration.path, run_id, kind)

    def flows(self, workspace_id: UUID) -> tuple[FlowSummaryView, ...]:
        """List valid and invalid flow files for one Workspace."""

        registration = self._require(workspace_id)
        ensure_planning_workflows(registration.path, workspace_id=workspace_id)
        catalog = FlowCatalog(registration.path)
        snapshot = catalog.discover()
        summaries = [_flow_summary(item) for item in snapshot.definitions]
        summaries.extend(
            FlowSummaryView(
                flow_id=item.path.stem,
                name=item.path.name,
                enabled=False,
                brief="",
                path=_relative_flow_path(registration.path, item.path),
                valid=False,
                error=item.message,
            )
            for item in snapshot.diagnostics
        )
        return tuple(summaries)

    def run_flow(self, workspace_id: UUID, flow_id: str) -> FlowRun:
        return self.flow_service.start(self._require(workspace_id).path, workspace_id, flow_id)

    def latest_flow_run(self, workspace_id: UUID, flow_id: str) -> FlowRun | None:
        return self.flow_service.latest(self._require(workspace_id).path, workspace_id, flow_id)

    def flow(self, workspace_id: UUID, flow_id: str) -> FlowDocumentView:
        """Read one flow for the Dashboard editor, including invalid source."""

        registration = self._require(workspace_id)
        catalog = FlowCatalog(registration.path)
        try:
            return self._flow_document(catalog.read(flow_id), workspace_id)
        except FlowValidationError as validation_error:
            try:
                path, content = catalog.read_raw(flow_id)
            except FlowValidationError:
                raise validation_error from None
            return FlowDocumentView(
                flow_id=flow_id,
                name=path.stem,
                enabled=False,
                brief="",
                path=path.as_posix(),
                valid=False,
                content=content,
                error=str(validation_error),
            )

    def create_flow(self, workspace_id: UUID, content: str) -> FlowDocumentView:
        """Create a flow file from Dashboard-provided Markdown."""

        registration = self._require(workspace_id)
        definition = FlowCatalog(registration.path).create(content)
        return self._flow_document(definition, workspace_id)

    def update_flow(self, workspace_id: UUID, flow_id: str, content: str) -> FlowDocumentView:
        """Replace one flow while keeping its stable ID and file path."""

        registration = self._require(workspace_id)
        catalog = FlowCatalog(registration.path)
        with self.settings_store.locked(workspace_id):
            try:
                previous = catalog.read(flow_id)
            except FlowValidationError:
                previous = None
            settings = self.settings_store.load(workspace_id)
            previous_schedule = (
                _flow_schedule(settings.flow_schedules, flow_id) if previous is not None else None
            )
            if previous_schedule and previous_schedule.skill_backed:
                if previous and previous.planning_skill == flow_id:
                    previous_schedule = replace(previous_schedule, skill_backed=False)
                else:
                    previous_schedule = None
            snapshot = self.settings_store.raw_snapshot(workspace_id)
            definition = catalog.save(content, expected_id=flow_id)
            destination_schedule = _flow_schedule(settings.flow_schedules, definition.flow_id)
            schedules = tuple(
                item
                for item in settings.flow_schedules
                if item.flow_id not in {flow_id, definition.flow_id}
            )
            next_schedule: FlowScheduleSettings | None = previous_schedule
            if previous_schedule is not None:
                next_schedule = replace(
                    previous_schedule,
                    flow_id=definition.flow_id,
                    enabled=(
                        previous_schedule.enabled
                        and definition.enabled
                        and previous is not None
                        and previous.planning_skill == definition.planning_skill
                    ),
                )
                schedules = (*schedules, next_schedule)
            updated_settings = replace(settings, flow_schedules=schedules)
            try:
                self.settings_store.save(updated_settings)
                if definition.flow_id != flow_id:
                    self.flow_scheduler.apply(
                        registration.path,
                        workspace_id,
                        FlowScheduleSettings(flow_id, enabled=False),
                    )
                if (
                    next_schedule is not None
                    or destination_schedule is not None
                    or definition.flow_id != flow_id
                    or not definition.enabled
                ):
                    self.flow_scheduler.apply(
                        registration.path,
                        workspace_id,
                        next_schedule or FlowScheduleSettings(definition.flow_id, enabled=False),
                    )
            except LumonError:
                self.settings_store.restore_raw(workspace_id, snapshot)
                if definition.flow_id != flow_id:
                    self.flow_scheduler.apply(
                        registration.path,
                        workspace_id,
                        FlowScheduleSettings(definition.flow_id, enabled=False),
                    )
                if previous is not None:
                    _restore_flow(catalog, previous, definition.flow_id)
                    _restore_flow_schedule(
                        self.flow_scheduler,
                        registration.path,
                        workspace_id,
                        flow_id,
                        previous_schedule,
                    )
                else:
                    catalog.delete(definition.flow_id)
                raise
            return self._flow_document(definition, workspace_id)

    async def update_flow_schedule(
        self,
        workspace_id: UUID,
        flow_id: str,
        enabled: bool,
        schedule_expression: str,
    ) -> FlowDocumentView:
        """Save and apply one Flow's machine-local schedule."""

        registration = self._require(workspace_id)
        if enabled:
            definition = await resolve_workflow(
                registration.path,
                workspace_id,
                flow_id,
                skills_root=self.initializer.skill_installer.skills_root,
                state_root=self.registry.layout.root,
                manager=self._skill_manager,
            )
            if not definition.enabled:
                raise InvalidInputError("Enable the Flow before scheduling it.")
        else:
            definition = FlowCatalog(registration.path).read(flow_id)
        schedule = FlowScheduleSettings(flow_id, enabled, schedule_expression)
        self._apply_flow_schedule(registration, schedule)
        return replace(
            _flow_document(definition),
            schedule_enabled=enabled,
            schedule_expression=schedule_expression,
        )

    def _apply_flow_schedule(
        self, registration: WorkspaceRegistration, schedule: FlowScheduleSettings
    ) -> None:
        workspace_id = registration.workspace_id
        flow_id = schedule.flow_id
        with self.settings_store.locked(workspace_id):
            current_settings = self.settings_store.load(workspace_id)
            current_schedule = _flow_schedule(current_settings.flow_schedules, flow_id)
            schedules = tuple(
                item for item in current_settings.flow_schedules if item.flow_id != flow_id
            )
            updated_settings = replace(current_settings, flow_schedules=(*schedules, schedule))
            snapshot = self.settings_store.raw_snapshot(workspace_id)
            try:
                self.settings_store.save(updated_settings)
                self.flow_scheduler.apply(registration.path, workspace_id, schedule)
            except LumonError:
                self.settings_store.restore_raw(workspace_id, snapshot)
                _restore_flow_schedule(
                    self.flow_scheduler,
                    registration.path,
                    workspace_id,
                    flow_id,
                    current_schedule,
                )
                raise

    def delete_flow(self, workspace_id: UUID, flow_id: str) -> None:
        """Delete one user-authored flow file."""

        registration = self._require(workspace_id)
        catalog = FlowCatalog(registration.path)
        with self.settings_store.locked(workspace_id):
            current_settings = self.settings_store.load(workspace_id)
            current_schedule = _flow_schedule(current_settings.flow_schedules, flow_id)
            snapshot = self.settings_store.raw_snapshot(workspace_id)
            try:
                self.flow_scheduler.apply(
                    registration.path,
                    workspace_id,
                    FlowScheduleSettings(flow_id, enabled=False),
                )
                self.settings_store.save(
                    replace(
                        current_settings,
                        flow_schedules=tuple(
                            item
                            for item in current_settings.flow_schedules
                            if item.flow_id != flow_id
                        ),
                    )
                )
                catalog.delete(flow_id)
            except LumonError:
                self.settings_store.restore_raw(workspace_id, snapshot)
                _restore_flow_schedule(
                    self.flow_scheduler,
                    registration.path,
                    workspace_id,
                    flow_id,
                    current_schedule,
                )
                raise

    def _flow_document(self, definition: FlowDefinition, workspace_id: UUID) -> FlowDocumentView:
        schedule = _flow_schedule(
            self.settings_store.load(workspace_id).flow_schedules,
            definition.flow_id,
        )
        document = _flow_document(definition)
        if schedule is None or (
            schedule.skill_backed and definition.planning_skill != definition.flow_id
        ):
            return document
        return replace(
            document,
            schedule_enabled=schedule.enabled,
            schedule_expression=schedule.schedule_expression,
        )

    def capabilities(self, workspace_id: UUID) -> tuple[CapabilitySummaryView, ...]:
        """List valid and invalid capability files for one Workspace."""

        registration = self._require(workspace_id)
        catalog = CapabilityCatalog(registration.path)
        snapshot = catalog.discover()
        summaries = [_capability_summary(item) for item in snapshot.definitions]
        summaries.extend(
            CapabilitySummaryView(
                capability_id=item.path.stem,
                name=item.path.name,
                enabled=False,
                brief="",
                path=_relative_capability_path(registration.path, item.path),
                valid=False,
                error=item.message,
            )
            for item in snapshot.diagnostics
        )
        return tuple(summaries)

    def capability(
        self,
        workspace_id: UUID,
        capability_id: str,
    ) -> CapabilityDocumentView:
        """Read one capability for the Dashboard editor, including invalid source."""

        registration = self._require(workspace_id)
        catalog = CapabilityCatalog(registration.path)
        try:
            return _capability_document(catalog.read(capability_id))
        except CapabilityValidationError as validation_error:
            try:
                path, content = catalog.read_raw(capability_id)
            except CapabilityValidationError:
                raise validation_error from None
            return CapabilityDocumentView(
                capability_id=capability_id,
                name=path.stem,
                enabled=False,
                brief="",
                path=path.as_posix(),
                valid=False,
                content=content,
                error=str(validation_error),
            )

    def create_capability(
        self,
        workspace_id: UUID,
        content: str,
    ) -> CapabilityDocumentView:
        """Create a capability file from Dashboard-provided Markdown."""

        registration = self._require(workspace_id)
        definition = CapabilityCatalog(registration.path).create(content)
        return _capability_document(definition)

    def update_capability(
        self,
        workspace_id: UUID,
        capability_id: str,
        content: str,
    ) -> CapabilityDocumentView:
        """Replace one capability while keeping its stable ID and file path."""

        registration = self._require(workspace_id)
        definition = CapabilityCatalog(registration.path).save(
            content,
            expected_id=capability_id,
        )
        return _capability_document(definition)

    def delete_capability(self, workspace_id: UUID, capability_id: str) -> None:
        """Delete one user-authored capability file."""

        registration = self._require(workspace_id)
        CapabilityCatalog(registration.path).delete(capability_id)

    def agent_access(self) -> tuple[str, tuple[AccessEntry, ...]]:
        config = self.agent_config_store.load_or_default()
        app_id = config.feishu_app_id
        if not app_id:
            return "", ()
        entries = AgentSessionStore(self.agent_config_store.layout.root).access.entries(app_id)
        names = self.feishu_directory.resolve(
            config,
            tuple(entry.subject_id for entry in entries if entry.kind == "group"),
            tuple(entry.subject_id for entry in entries if entry.kind == "user"),
        )
        return app_id, tuple(
            replace(
                entry,
                name=(names.user_names if entry.kind == "user" else names.chat_names).get(
                    entry.subject_id
                ),
            )
            for entry in entries
        )

    def set_agent_access(
        self, app_id: str, kind: AccessKind, subject_id: str, status: AccessStatus
    ) -> bool:
        if not app_id or app_id != self.agent_config_store.load().feishu_app_id:
            return False
        access = AgentSessionStore(self.agent_config_store.layout.root).access
        return access.update(app_id, kind, subject_id, status)

    def agent_settings(self) -> AgentSettingsView:
        """Read display-safe global Agent settings."""

        return _agent_settings_view(
            self.agent_config_store.load_or_default(), self.agent_config_store.layout.root
        )

    async def agent_models(self) -> tuple[CodexModel, ...]:
        """Discover choices without changing saved Agent settings or running jobs."""

        return await self._model_loader()

    async def codex_cli_status(self, *, refresh: bool = False) -> CodexCliStatus:
        """Check for CLI updates without changing settings, executables, or schedules."""

        return await self._codex_update_checker.check(refresh=refresh)

    async def mcp_servers(self, workspace_id: UUID) -> McpInventory:
        return await self._mcp_manager.list_servers(self._require(workspace_id).path)

    async def skills(self, workspace_id: UUID) -> SkillInventory:
        return await self._skill_manager.inventory(self._require(workspace_id).path, workspace_id)

    async def _active_skill_schedules(
        self, workspace_id: UUID, skill_id: str
    ) -> tuple[FlowScheduleSettings, ...]:
        schedules = self.settings_store.load(workspace_id).flow_schedules
        if not any(item.enabled for item in schedules):
            return ()
        root = self.initializer.skill_installer.skills_root
        catalog = FlowCatalog(self._require(workspace_id).path).discover()
        dependencies = {flow.flow_id: flow.planning_skill for flow in catalog.definitions}
        inventory = await self.skills(workspace_id)
        for skill in inventory.skills:
            if skill.id == skill_id and skill.path == str(root / skill.name / "SKILL.md"):
                return tuple(
                    item
                    for item in schedules
                    if item.enabled
                    and (item.flow_id if item.skill_backed else dependencies.get(item.flow_id))
                    == skill.name
                )
        return ()

    async def set_skill_enabled(self, workspace_id: UUID, skill_id: str, enabled: bool) -> None:
        registration = self._require(workspace_id)
        paused: list[FlowScheduleSettings] = []
        try:
            if not enabled:
                for schedule in await self._active_skill_schedules(workspace_id, skill_id):
                    self._apply_flow_schedule(registration, replace(schedule, enabled=False))
                    paused.append(schedule)
            await self._skill_manager.set_enabled(
                registration.path, workspace_id, skill_id, enabled
            )
        except LumonError:
            for schedule in paused:
                self._apply_flow_schedule(registration, schedule)
            raise

    async def discover_mcp(self, workspace_id: UUID, name: str) -> McpDiscovery:
        return await self._mcp_manager.discover(self._require(workspace_id).path, name)

    async def add_mcp(self, workspace_id: UUID, server: McpNewServer, version: str | None) -> None:
        await self._mcp_manager.add(
            self._require(workspace_id).path, server, expected_version=version
        )

    async def set_mcp_enabled(
        self, workspace_id: UUID, name: str, enabled: bool, version: str | None
    ) -> None:
        await self._mcp_manager.set_enabled(
            self._require(workspace_id).path, name, enabled, expected_version=version
        )

    async def remove_mcp(self, workspace_id: UUID, name: str, version: str | None) -> None:
        await self._mcp_manager.remove(
            self._require(workspace_id).path, name, expected_version=version
        )

    def update_agent_settings(self, update: AgentSettingsUpdate) -> AgentSettingsView:
        """Validate and persist global Agent settings."""

        current = self.agent_config_store.load_or_default()
        default_workspace_id = self._resolve_default_workspace_id(update.default_workspace_id)

        current_observability = current.observability
        next_observability = AgentObservabilitySettingsUpdate(
            enabled=update.observability.enabled,
            base_url=update.observability.base_url.strip(),
            sample_rate=update.observability.sample_rate,
            public_key=update.observability.public_key,
            secret_key=update.observability.secret_key,
            clear_credentials=update.observability.clear_credentials,
        )
        config = AgentConfig(
            enabled=update.enabled,
            default_workspace_id=default_workspace_id,
            agent_provider=current.agent_provider,
            agent_model=update.agent_model.strip(),
            agent_reasoning_effort=update.agent_reasoning_effort,
            scenario_overrides=(
                current.scenario_overrides
                if update.scenario_overrides is None
                else update.scenario_overrides
            ),
            feishu_app_id=update.feishu_app_id.strip(),
            feishu_app_secret=_updated_secret(
                current.feishu_app_secret,
                update.feishu_app_secret,
            ),
            observability=ObservabilityConfig(
                enabled=next_observability.enabled,
                provider=current_observability.provider,
                base_url=next_observability.base_url,
                sample_rate=next_observability.sample_rate,
                public_key=_updated_secret(
                    current_observability.public_key,
                    next_observability.public_key,
                    next_observability.clear_credentials,
                ),
                secret_key=_updated_secret(
                    current_observability.secret_key,
                    next_observability.secret_key,
                    next_observability.clear_credentials,
                ),
            ),
        )
        self.agent_config_store.save(config)
        return _agent_settings_view(config, self.agent_config_store.layout.root)

    def update_settings(
        self,
        workspace_id: UUID,
        enabled: bool | None,
        url_provided: bool,
        url: str | None,
        auto_delivery_enabled: bool | None = None,
        auto_delivery_feishu_notifications: bool | None = None,
        auto_delivery_statuses: DeliveryStatuses | None = None,
        statuses_provided: bool = False,
        auto_delivery_schedule_expression: str | None = None,
        auto_delivery_jira_site: str | None = None,
        auto_delivery_trigger_jql: str | None = None,
        auto_delivery_publish_mode: DeliveryPublishMode | None = None,
        auto_delivery_target_branch: str | None = None,
        auto_scan_enabled: bool | None = None,
        auto_scan_lookback_days: int | None = None,
        auto_scan_create_jira_bugs: bool | None = None,
        auto_scan_schedule_expression: str | None = None,
        auto_scan_workflow_description: str | None = None,
        jira: JiraSettings | None = None,
    ) -> WorkspaceSettingsView:
        """Update typed settings while retaining or clearing URL explicitly."""

        registration = self._require(workspace_id)
        current = self.settings_store.load(workspace_id)
        shared_jira = jira if jira is not None else current.jira
        if (
            shared_jira is not None
            and auto_delivery_jira_site is not None
            and validate_delivery_jira_site(auto_delivery_jira_site) != shared_jira.site
        ):
            raise InvalidInputError("Change the shared Jira site in the Jira panel.")
        next_url = current.feishu_webhook.url
        if url_provided:
            next_url = url.strip() if url and url.strip() else None
            if next_url:
                validate_webhook_url(next_url)
        statuses = current.auto_delivery.statuses if shared_jira == current.jira else None
        if statuses_provided:
            statuses = auto_delivery_statuses
        updated = WorkspaceSettings(
            workspace_id=workspace_id,
            feishu_webhook=FeishuWebhookSettings(
                enabled=current.feishu_webhook.enabled if enabled is None else enabled, url=next_url
            ),
            auto_delivery=AutoDeliverySettings(
                enabled=(
                    current.auto_delivery.enabled
                    if auto_delivery_enabled is None
                    else auto_delivery_enabled
                ),
                feishu_notifications=(
                    current.auto_delivery.feishu_notifications
                    if auto_delivery_feishu_notifications is None
                    else auto_delivery_feishu_notifications
                ),
                statuses=statuses,
                schedule_expression=(
                    current.auto_delivery.schedule_expression
                    if auto_delivery_schedule_expression is None
                    else auto_delivery_schedule_expression
                ),
                jira_site=(
                    current.auto_delivery.jira_site
                    if auto_delivery_jira_site is None
                    else validate_delivery_jira_site(auto_delivery_jira_site)
                ),
                trigger_jql=(
                    current.auto_delivery.trigger_jql
                    if auto_delivery_trigger_jql is None
                    else validate_delivery_jql(auto_delivery_trigger_jql)
                ),
                publish_mode=(
                    current.auto_delivery.publish_mode
                    if auto_delivery_publish_mode is None
                    else auto_delivery_publish_mode
                ),
                target_branch=(
                    current.auto_delivery.target_branch
                    if auto_delivery_target_branch is None
                    else validate_delivery_target_branch(auto_delivery_target_branch)
                ),
            ),
            auto_scan=AutoScanSettings(
                enabled=(
                    current.auto_scan.enabled if auto_scan_enabled is None else auto_scan_enabled
                ),
                lookback_days=(
                    current.auto_scan.lookback_days
                    if auto_scan_lookback_days is None
                    else auto_scan_lookback_days
                ),
                create_jira_bugs=(
                    current.auto_scan.create_jira_bugs
                    if auto_scan_create_jira_bugs is None
                    else auto_scan_create_jira_bugs
                ),
                jira_board_id=(
                    current.auto_scan.jira_board_id if shared_jira == current.jira else None
                ),
                schedule_expression=(
                    current.auto_scan.schedule_expression
                    if auto_scan_schedule_expression is None
                    else auto_scan_schedule_expression
                ),
                workflow_description=(
                    current.auto_scan.workflow_description
                    if auto_scan_workflow_description is None
                    else auto_scan_workflow_description
                ),
            ),
            flow_schedules=current.flow_schedules,
            auto_test=current.auto_test,
        )
        if shared_jira is not None:
            updated = updated.with_jira(shared_jira)
        updating_delivery_trigger = (
            auto_delivery_enabled is True
            or auto_delivery_jira_site is not None
            or auto_delivery_trigger_jql is not None
        )
        if (
            updating_delivery_trigger
            and updated.auto_delivery.enabled
            and (not updated.auto_delivery.jira_site or not updated.auto_delivery.trigger_jql)
        ):
            raise InvalidInputError(
                "Configure Auto Delivery's Jira site and trigger JQL before enabling it."
            )
        delivery = updated.auto_delivery
        if delivery.statuses and (
            delivery.statuses != current.auto_delivery.statuses
            or shared_jira != current.jira
            or (delivery.enabled and not current.auto_delivery.enabled)
        ):
            options = asyncio.run(jira_columns(delivery.jira_site, delivery.jira_project))
            if not set(delivery.statuses.targets).issubset({option.status for option in options}):
                raise InvalidInputError("Select a current Jira board column for each status.")
        with self.settings_store.locked(workspace_id):
            if self.settings_store.load(workspace_id) != current:
                raise PreflightError("Workspace settings changed. Reload before saving.")
            snapshot = self.settings_store.raw_snapshot(workspace_id)
            try:
                self.settings_store.save(updated)
                # Reloading launchd jobs terminates active runs; only timing changes require it.
                if (
                    current.auto_delivery.enabled != updated.auto_delivery.enabled
                    or current.auto_delivery.schedule_expression
                    != updated.auto_delivery.schedule_expression
                ):
                    self.delivery_scheduler.apply(
                        registration.path,
                        workspace_id,
                        updated.auto_delivery,
                    )
                if (
                    current.auto_scan.enabled != updated.auto_scan.enabled
                    or current.auto_scan.schedule_expression
                    != updated.auto_scan.schedule_expression
                ):
                    self.scan_scheduler.apply(registration.path, workspace_id, updated.auto_scan)
            except LumonError:
                self.settings_store.restore_raw(workspace_id, snapshot)
                raise
            return _settings_view(updated)

    async def preview_jira_query(self, workspace_id: UUID, draft: str) -> JqlPreview:
        self._require(workspace_id)
        jira = self.settings_store.load(workspace_id).jira
        if jira is None:
            return JqlPreview(error="configuration")
        return await preview_jql(jira, draft)

    async def test_jira_connection(
        self, workspace_id: UUID, jira: JiraSettings
    ) -> JiraConnectionResult:
        self._require(workspace_id)
        return await verify_jira_connection(jira)

    def test_feishu_webhook(
        self,
        workspace_id: UUID,
        url_provided: bool,
        url: str | None,
    ) -> WebhookTestResult:
        """Test a saved or draft URL without persisting or returning it."""

        self._require(workspace_id)
        saved = self.settings_store.load(workspace_id).feishu_webhook.url
        candidate = (url.strip() if url and url.strip() else None) if url_provided else saved
        if not candidate:
            raise PreflightError("Feishu Webhook URL is not configured.")
        return self.webhook_sender.send_test(candidate)

    def _require(self, workspace_id: UUID) -> WorkspaceRegistration:
        registration = self.registry.find(workspace_id)
        if registration is None:
            raise WorkspaceNotFoundError(f"Workspace is not registered: {workspace_id}")
        return registration

    def _resolve_default_workspace_id(self, requested: UUID | None) -> UUID | None:
        if requested is not None:
            self._require(requested)
            return requested
        registrations = self.registry.list()
        if len(registrations) == 1:
            return registrations[0].workspace_id
        return None

    def _set_default_for_sole_workspace(self) -> None:
        registrations = self.registry.list()
        if len(registrations) != 1:
            return
        try:
            config = self.agent_config_store.load()
        except AgentConfigError:
            return
        workspace_id = registrations[0].workspace_id
        if config.default_workspace_id == workspace_id:
            return
        self.agent_config_store.save(replace(config, default_workspace_id=workspace_id))

    def _health(self, registration: WorkspaceRegistration) -> WorkspaceListItem:
        if not registration.path.is_dir():
            return WorkspaceListItem(registration, "missing", "Workspace directory is missing.")
        layout = WorkspaceLayout.from_root(registration.path)
        try:
            manifest = load_manifest(layout.manifest)
            if manifest.workspace_id != registration.workspace_id:
                raise PreflightError("Workspace manifest ID differs from the registry.")
        except Exception as exc:
            return WorkspaceListItem(registration, "invalid", str(exc))
        return WorkspaceListItem(registration, "ready", "Workspace is available.")


def _settings_view(settings: WorkspaceSettings) -> WorkspaceSettingsView:
    webhook = settings.feishu_webhook
    jira = settings.jira
    if jira is None:
        legacy_sites = {settings.auto_delivery.jira_site, settings.auto_test.jira_site} - {""}
        jira = (
            JiraSettings(next(iter(legacy_sites)), settings.auto_test.jira_project)
            if len(legacy_sites) == 1
            else JiraSettings("", "")
        )
    return WorkspaceSettingsView(
        workspace_id=settings.workspace_id,
        feishu_webhook=WebhookSettingsView(
            enabled=webhook.enabled,
            configured=bool(webhook.url),
            masked_url=masked_webhook_url(webhook.url),
        ),
        auto_delivery=AutoDeliverySettingsView(
            enabled=settings.auto_delivery.enabled,
            feishu_notifications=settings.auto_delivery.feishu_notifications,
            statuses=settings.auto_delivery.statuses,
            schedule_expression=settings.auto_delivery.schedule_expression,
            jira_site=settings.auto_delivery.jira_site,
            trigger_jql=settings.auto_delivery.trigger_jql,
            publish_mode=settings.auto_delivery.publish_mode,
            target_branch=settings.auto_delivery.target_branch,
        ),
        auto_scan=AutoScanSettingsView(
            enabled=settings.auto_scan.enabled,
            lookback_days=settings.auto_scan.lookback_days,
            create_jira_bugs=settings.auto_scan.create_jira_bugs,
            schedule_expression=settings.auto_scan.schedule_expression,
            workflow_description=settings.auto_scan.workflow_description,
        ),
        jira=jira,
        jira_configured=settings.jira is not None,
    )


def _flow_summary(definition: FlowDefinition) -> FlowSummaryView:
    return FlowSummaryView(
        flow_id=definition.flow_id,
        name=definition.name,
        enabled=definition.enabled,
        brief=definition.brief,
        path=definition.path.as_posix(),
        valid=True,
    )


def _flow_document(definition: FlowDefinition) -> FlowDocumentView:
    summary = _flow_summary(definition)
    return FlowDocumentView(
        flow_id=summary.flow_id,
        name=summary.name,
        enabled=summary.enabled,
        brief=summary.brief,
        path=summary.path,
        valid=True,
        content=definition.content,
    )


def _workflow_schedules(
    workspace: Path,
    schedules: tuple[FlowScheduleSettings, ...],
    skills_root: Path,
    skills: WorkspaceSkillSettings,
    workspace_id: UUID,
) -> tuple[WorkflowScheduleView, ...]:
    if not schedules:
        return ()
    schedules_by_id = {schedule.flow_id: schedule for schedule in schedules}
    summaries: list[WorkflowScheduleView] = []
    if any(item.skill_backed for item in schedules):
        ensure_planning_workflows(workspace, workspace_id=workspace_id)
    catalog = FlowCatalog(workspace).discover()
    disabled: frozenset[str] = (
        skills.load(workspace_id)
        if any(flow.planning_skill for flow in catalog.definitions)
        else frozenset()
    )
    for definition in catalog.definitions:
        schedule = schedules_by_id.get(definition.flow_id)
        if schedule is None or (
            schedule.skill_backed and definition.planning_skill != definition.flow_id
        ):
            continue
        ready = not definition.planning_skill or available_skill(
            skills_root / definition.planning_skill / "SKILL.md", disabled
        )
        summaries.append(
            WorkflowScheduleView(
                flow_id=definition.flow_id,
                name=definition.name,
                enabled=schedule.enabled and definition.enabled and ready,
                schedule_expression=schedule.schedule_expression,
            )
        )
    return tuple(summaries)


def _flow_schedule(
    schedules: tuple[FlowScheduleSettings, ...], flow_id: str
) -> FlowScheduleSettings | None:
    return next((schedule for schedule in schedules if schedule.flow_id == flow_id), None)


def _restore_flow(
    catalog: FlowCatalog,
    previous: FlowDefinition,
    current_flow_id: str,
) -> None:
    catalog.save(previous.content, expected_id=current_flow_id)


def _restore_flow_schedule(
    scheduler: FlowScheduler,
    workspace: Path,
    workspace_id: UUID,
    flow_id: str,
    previous: FlowScheduleSettings | None,
) -> None:
    schedule = previous or FlowScheduleSettings(flow_id, enabled=False)
    scheduler.apply(workspace, workspace_id, schedule)


def _capability_summary(definition: CapabilityDefinition) -> CapabilitySummaryView:
    return CapabilitySummaryView(
        capability_id=definition.capability_id,
        name=definition.name,
        enabled=definition.enabled,
        brief=definition.brief,
        path=definition.path.as_posix(),
        valid=True,
    )


def _capability_document(definition: CapabilityDefinition) -> CapabilityDocumentView:
    summary = _capability_summary(definition)
    return CapabilityDocumentView(
        capability_id=summary.capability_id,
        name=summary.name,
        enabled=summary.enabled,
        brief=summary.brief,
        path=summary.path,
        valid=True,
        content=definition.content,
    )


def _relative_flow_path(workspace: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(workspace.expanduser().resolve()).as_posix()
    except ValueError:
        return path.name


def _relative_capability_path(workspace: Path, path: Path) -> str:
    try:
        return path.resolve().relative_to(workspace.expanduser().resolve()).as_posix()
    except ValueError:
        return path.name


def _agent_settings_view(config: AgentConfig, root: Path) -> AgentSettingsView:
    observability = config.observability
    feishu_app_secret = _configured_credential(config.feishu_app_secret)
    public_key = _configured_credential(observability.public_key, "LANGFUSE_PUBLIC_KEY")
    secret_key = _configured_credential(observability.secret_key, "LANGFUSE_SECRET_KEY")
    return AgentSettingsView(
        daemon_pid=live_pid(root),
        enabled=config.enabled,
        default_workspace_id=config.default_workspace_id,
        agent_provider=config.agent_provider,
        agent_model=config.agent_model,
        agent_reasoning_effort=config.agent_reasoning_effort,
        scenario_overrides=config.scenario_overrides,
        feishu_app_id=config.feishu_app_id,
        feishu_app_configured=feishu_app_secret is not None,
        feishu_app_secret_masked=masked_secret(feishu_app_secret),
        observability=AgentObservabilitySettingsView(
            enabled=observability.enabled,
            provider=observability.provider,
            base_url=observability.base_url,
            sample_rate=observability.sample_rate,
            public_key_configured=public_key is not None,
            secret_key_configured=secret_key is not None,
            public_key_masked=masked_secret(public_key),
            secret_key_masked=masked_secret(secret_key),
        ),
    )


def _configured_credential(value: str, environment_name: str | None = None) -> str | None:
    if value.strip():
        return value
    if environment_name is None:
        return None
    environment_value = os.environ.get(environment_name, "")
    return environment_value if environment_value.strip() else None


def _updated_secret(current: str, replacement: str | None, clear: bool = False) -> str:
    if clear:
        return ""
    if replacement is None or not replacement.strip():
        return current
    return replacement.strip()
