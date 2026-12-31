"""Typed HTTP request and response models for the local Dashboard."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from lumon.agents.agent.access import AccessKind, AccessStatus
from lumon.delivery.model import (
    DeliveryPollState,
    DeliveryRecovery,
    DeliveryStageTiming,
    DeliveryState,
)
from lumon.flows.store import FlowRun
from lumon.scan.model import IssueStatus, ScanJiraResult, ScanStageTiming
from lumon.scenarios import AGENT_REASONING_EFFORT_PATTERN, ScenarioOverrides
from lumon.tools.codex_status import CodexCliUpdateStatus
from lumon.tools.github_auth import DependencyState
from lumon.tools.github_mcp_proxy import github_endpoint
from lumon.workspace.settings import DeliveryPublishMode, DeliveryStatuses


class StrictModel(BaseModel):
    """Reject accidental fields at the HTTP seam."""

    model_config = ConfigDict(extra="forbid")


class HealthResponse(StrictModel):
    """Dashboard health response."""

    ok: bool
    version: str


class BootstrapResponse(StrictModel):
    """Small payload used to select the initial Dashboard state."""

    version: str
    workspace_count: int
    has_workspaces: bool


class DependencyCheckResponse(StrictModel):
    name: str
    state: DependencyState
    action: str | None
    documentation_url: str | None
    required: bool = True


class SetupResponse(StrictModel):
    checks: list[DependencyCheckResponse]
    hosts: list[str]
    ready: bool
    all_ready: bool
    agent_configured: bool


class AgentObservabilityResponse(StrictModel):
    """Display-safe Langfuse settings for the global Agent."""

    enabled: bool
    provider: str
    base_url: str
    sample_rate: float
    public_key_configured: bool
    secret_key_configured: bool
    public_key_masked: str | None
    secret_key_masked: str | None


class AgentAccessUpdate(StrictModel):
    app_id: str = Field(min_length=1)
    subject_id: str = Field(min_length=1)
    kind: AccessKind
    status: AccessStatus


class AgentAccessEntry(StrictModel):
    subject_id: str
    kind: AccessKind
    status: AccessStatus
    last_seen: datetime
    name: str | None


class AgentAccessResponse(StrictModel):
    app_id: str
    entries: list[AgentAccessEntry]


class AgentSettingsResponse(StrictModel):
    """Display-safe global Agent settings."""

    daemon_pid: int | None
    daemon_running: bool

    enabled: bool
    default_workspace_id: UUID | None
    agent_provider: str
    agent_model: str
    agent_reasoning_effort: str
    scenario_overrides: ScenarioOverrides
    feishu_app_id: str
    feishu_app_configured: bool
    feishu_app_secret_masked: str | None
    observability: AgentObservabilityResponse


class AgentModelResponse(StrictModel):
    """Model metadata exposed by the local Codex catalog."""

    model: str
    display_name: str
    description: str
    default_reasoning_effort: str
    supported_reasoning_efforts: list[str]


class CodexCliStatusResponse(StrictModel):
    """Read-only update metadata for Lumon's active Codex CLI."""

    status: CodexCliUpdateStatus
    binary_path: str
    installed_version: str | None
    latest_version: str | None


class McpServerResponse(StrictModel):
    name: str
    enabled: bool
    transport: Literal["stdio", "http", "unknown"]
    auth_status: str
    source: Literal["user", "project", "other", "workspace"]
    manageable: bool
    description_kind: Literal["figma", "codex_app", "computer_use", "cua_repl", "node_repl"] | None
    workspace_host: str | None = None


class McpInventoryResponse(StrictModel):
    servers: list[McpServerResponse]
    user_version: str | None


class McpDiscoveryResponse(StrictModel):
    auth_status: str
    runtime_status: str | None
    tools: list[str]
    failed: bool
    total_tools: int
    description: str | None


class McpCreateRequest(StrictModel):
    name: str = Field(min_length=1, max_length=64)
    transport: Literal["stdio", "http"]
    command: str | None = Field(default=None, max_length=4096)
    args: list[str] = Field(default_factory=list, max_length=64)
    url: str | None = Field(default=None, max_length=4096)
    bearer_token_env_var: str | None = Field(default=None, max_length=128)
    expected_version: str | None = Field(default=None, max_length=256)


class McpUpdateRequest(StrictModel):
    enabled: bool
    expected_version: str | None = Field(default=None, max_length=256)


class McpRemoveRequest(StrictModel):
    expected_version: str | None = Field(default=None, max_length=256)


class SkillResponse(StrictModel):
    id: str
    name: str
    description: str
    path: str
    source: str
    enabled: bool
    codex_enabled: bool


class SkillInventoryResponse(StrictModel):
    skills: list[SkillResponse]
    error_count: int


class SkillUpdateRequest(StrictModel):
    enabled: bool


class AgentObservabilityUpdate(StrictModel):
    """Langfuse settings with optional credential replacements."""

    enabled: bool
    base_url: str = Field(min_length=1)
    sample_rate: float = Field(ge=0.0, le=1.0)
    public_key: str | None = None
    secret_key: str | None = None
    clear_credentials: bool = False


class AgentSettingsUpdate(StrictModel):
    """Global Agent settings submitted by the Dashboard."""

    enabled: bool
    default_workspace_id: UUID | None
    agent_model: str = Field(min_length=1)
    agent_reasoning_effort: str = Field(pattern=AGENT_REASONING_EFFORT_PATTERN, max_length=32)
    scenario_overrides: ScenarioOverrides | None = None
    feishu_app_id: str = Field(min_length=1)
    feishu_app_secret: str | None = None
    observability: AgentObservabilityUpdate


class RegisterWorkspaceRequest(StrictModel):
    """Request to add an already initialized Workspace."""

    path: str = Field(min_length=1)


class WorkspaceExportSelection(StrictModel):
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()


class WorkspaceExportPreview(WorkspaceExportSelection):
    output: str | None = Field(default=None, min_length=1)


class WorkspaceExportRequest(WorkspaceExportSelection):
    output: str = Field(min_length=1)


class WorkspaceFolderSelectionResponse(StrictModel):
    """Result of opening the local native Workspace folder selector."""

    path: Path | None
    cancelled: bool


class RemoteRepositoryInput(StrictModel):
    name: str = Field(min_length=1, max_length=128)
    full_name: str = Field(min_length=3, max_length=256)
    clone_url: str = Field(min_length=1, max_length=1024)
    branch: str = Field(min_length=1, max_length=256)
    mcp_server: str = Field(min_length=1, max_length=64)
    auto_scan: bool = True
    auto_delivery: bool = True


class RepositorySearchRequest(StrictModel):
    host: str = Field(min_length=1, max_length=253)
    query: str = Field(default="", max_length=256)
    page: int = Field(default=1, ge=1, strict=True)
    organization: str = Field(default="", pattern=r"^(?:[A-Za-z0-9][A-Za-z0-9_.-]{0,127})?$")

    @field_validator("host")
    @classmethod
    def validate_host(cls, host: str) -> str:
        github_endpoint(host)
        return host


class RepositoryBranchesRequest(StrictModel):
    host: str = Field(min_length=1, max_length=253)
    repository: str = Field(pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", max_length=256)
    page: int = Field(default=1, ge=1, strict=True)

    @field_validator("host")
    @classmethod
    def validate_host(cls, host: str) -> str:
        github_endpoint(host)
        return host


class RemoteRepositoriesRequest(StrictModel):
    expected_version: str = Field(pattern=r"^[0-9a-f]{64}$")
    repositories: list[RemoteRepositoryInput] = Field(min_length=1, max_length=200)


class RepositoryScopeInput(StrictModel):
    name: str
    auto_scan: bool
    auto_delivery: bool


class RepositoryScopesRequest(StrictModel):
    expected_version: str = Field(pattern=r"^[0-9a-f]{64}$")
    repositories: list[RepositoryScopeInput] = Field(max_length=200)


class RepositoryVersionResponse(StrictModel):
    repositories_version: str


class RepositoryBranchRequest(StrictModel):
    expected_version: str = Field(pattern=r"^[0-9a-f]{64}$")
    branch: str = Field(min_length=1, max_length=256)


class InitializeWorkspaceRequest(StrictModel):
    """Request to create a Workspace through the existing initializer."""

    path: str = Field(min_length=1)
    name: str | None = None
    repositories: list[str] = Field(default_factory=list)
    remote_repositories: list[RemoteRepositoryInput] = Field(
        default_factory=list[RemoteRepositoryInput], max_length=200
    )


class WorkspaceResponse(StrictModel):
    """A registered Workspace and its filesystem health."""

    workspace_id: UUID
    name: str
    path: Path
    registered_at: str
    health: str
    detail: str


class RepositoryOverviewResponse(StrictModel):
    """Safe Repository metadata for the overview page."""

    name: str
    path: Path
    branch: str
    health: str
    detail: str
    remote_only: bool = False
    mcp_server: str | None = None
    remote_name: str | None = None
    auto_scan: bool = True
    auto_delivery: bool = True


class WorkflowScheduleResponse(StrictModel):
    """Display-safe saved workflow schedule for the Overview automation panel."""

    flow_id: str
    name: str
    enabled: bool
    schedule_expression: str


class WorkspaceOverviewResponse(StrictModel):
    """Workspace identity, Repository health and saved workflow schedules."""

    workspace_id: UUID
    name: str
    path: Path
    created_at: str
    lumon_version: str
    repositories: list[RepositoryOverviewResponse]
    repositories_version: str = ""
    workflow_schedules: list[WorkflowScheduleResponse] = Field(
        default_factory=list[WorkflowScheduleResponse]
    )


class FeishuWebhookResponse(StrictModel):
    """Display-safe Feishu Webhook settings."""

    enabled: bool
    configured: bool
    masked_url: str | None


class AutoDeliveryResponse(StrictModel):
    """Display-safe Auto Delivery settings."""

    enabled: bool
    feishu_notifications: bool
    statuses: DeliveryStatuses | None
    schedule_expression: str
    jira_site: str
    trigger_jql: str
    publish_mode: DeliveryPublishMode
    target_branch: str


class DeliveryRunResponse(StrictModel):
    """A safe Story receipt with human-readable timing in the client."""

    run_id: str
    story_key: str
    story_title: str
    state: DeliveryState
    phase: str
    started_at: datetime
    finished_at: datetime | None
    jira_url: str | None
    repository: str | None
    branch: str | None
    pull_request_url: str | None
    verification_summary: str | None
    detail: str | None
    reason: str | None
    poll_id: str | None
    duration_seconds: int | None
    attempt: int = 1
    attempt_started_at: datetime | None = None
    stage_timings: tuple[DeliveryStageTiming, ...] = ()
    recovery: DeliveryRecovery | None = None
    checkpoint: str | None = None
    stopping: bool | None = None


class DeliveryControlRequest(StrictModel):
    attempt: int = Field(ge=1)


class DeliveryPollResponse(StrictModel):
    run_id: str
    state: DeliveryPollState
    phase: str
    started_at: datetime
    finished_at: datetime | None
    detail: str
    duration_seconds: int | None


class DeliveryHistoryResponse(StrictModel):
    runs: list[DeliveryRunResponse]
    polls: list[DeliveryPollResponse]


class DeliveryActivityResponse(StrictModel):
    at: datetime
    phase: str
    detail: str
    command: str | None = None
    operation_id: str | None = None
    exit_code: int | None = None


class AutoScanResponse(StrictModel):
    """Display-safe Auto Scan settings."""

    enabled: bool
    lookback_days: int
    create_jira_bugs: bool
    schedule_expression: str
    workflow_description: str


class JqlPreviewRequest(StrictModel):
    jql: str = Field(max_length=8000)


class JiraSettingsRequest(StrictModel):
    site: str = Field(max_length=253)
    project: str = Field(max_length=64)


class JiraSettingsResponse(JiraSettingsRequest):
    configured: bool


class JiraTestResponse(StrictModel):
    success: bool
    detail: str


class WorkspaceSettingsResponse(StrictModel):
    """Display-safe Workspace settings."""

    workspace_id: UUID
    feishu_webhook: FeishuWebhookResponse
    auto_delivery: AutoDeliveryResponse
    auto_scan: AutoScanResponse
    jira: JiraSettingsResponse


class FeishuWebhookUpdate(StrictModel):
    """Partial update for Feishu Webhook settings."""

    enabled: bool
    url: str | None = None


class AutoDeliveryUpdate(StrictModel):
    """Workspace Auto Delivery permission update."""

    enabled: bool | None = None
    feishu_notifications: bool | None = Field(default=None, strict=True)
    statuses: DeliveryStatuses | None = None
    schedule_expression: str | None = None
    jira_site: str | None = Field(default=None, max_length=253)
    trigger_jql: str | None = Field(default=None, max_length=8_000)
    publish_mode: DeliveryPublishMode | None = None
    target_branch: str | None = Field(default=None, max_length=256)


class AutoScanUpdate(StrictModel):
    """Workspace Auto Scan configuration update."""

    enabled: bool
    lookback_days: int = Field(ge=1, le=365)
    create_jira_bugs: bool | None = None
    schedule_expression: str | None = None
    workflow_description: str | None = Field(default=None, max_length=8_000)


class WorkspaceSettingsUpdate(StrictModel):
    """Typed settings update without a generic key-value escape hatch."""

    feishu_webhook: FeishuWebhookUpdate | None = None
    auto_delivery: AutoDeliveryUpdate | None = None
    auto_scan: AutoScanUpdate | None = None
    jira: JiraSettingsRequest | None = None


class ScanFindingIgnoreRequest(StrictModel):
    """Require an explicit JSON write intent for local issue triage."""

    ignored: bool = Field(strict=True)


class ScanFindingResponse(StrictModel):
    """One safe finding returned in Auto Scan history."""

    title: str
    severity: str
    repository: str
    impact: str
    trigger: str
    file: str
    line_range: str
    code_snippet: str
    suggestion: str
    root_cause: str
    validation: str
    issue_id: str
    issue_status: IssueStatus
    jira_result: ScanJiraResult | None
    pr_url: str | None


class ScanRunResponse(StrictModel):
    """One Auto Scan history row."""

    run_id: str
    state: str
    phase: str
    started_at: str
    finished_at: str | None
    stage_timings: tuple[ScanStageTiming, ...]
    lookback_days: int
    repositories_scanned: int
    repositories_failed: int
    findings: list[ScanFindingResponse]
    failures: list[str]
    hook_results: list[str]
    jira_results: list[ScanJiraResult]
    can_retry_publish: bool
    html_available: bool
    pdf_available: bool
    duration_seconds: int | None
    stopping: bool | None = None


class FlowSummaryResponse(StrictModel):
    """Display-safe metadata for one Workspace flow."""

    flow_id: str
    name: str
    enabled: bool
    brief: str
    path: str
    valid: bool
    error: str | None = None


class FlowDocumentResponse(FlowSummaryResponse):
    """One flow document returned to the Dashboard editor."""

    content: str
    schedule_enabled: bool
    schedule_expression: str


class FlowContentRequest(StrictModel):
    """Markdown content submitted for flow creation or replacement."""

    content: str = Field(min_length=1)


FlowRunResponse = FlowRun


class FlowScheduleUpdate(StrictModel):
    """Machine-local schedule for one exact Flow."""

    enabled: bool
    schedule_expression: str = Field(min_length=1, max_length=128)


class CapabilitySummaryResponse(StrictModel):
    """Display-safe metadata for one Workspace capability."""

    capability_id: str
    name: str
    enabled: bool
    brief: str
    path: str
    valid: bool
    error: str | None = None


class CapabilityDocumentResponse(CapabilitySummaryResponse):
    """One capability document returned to the Dashboard editor."""

    content: str


class CapabilityContentRequest(StrictModel):
    """Markdown content submitted for capability creation or replacement."""

    content: str = Field(min_length=1)


class FeishuWebhookTestRequest(StrictModel):
    """Optional draft URL for a non-persisting Webhook test."""

    url: str | None = None


class RepositoryResultResponse(StrictModel):
    """One Repository outcome returned by initialization."""

    name: str
    path: Path
    status: str
    branch: str | None


class InitializeWorkspaceResponse(StrictModel):
    """Initialization outcome plus its new registry identity."""

    status: str
    workspace: Path
    workspace_id: UUID
    repositories: list[RepositoryResultResponse]


class WebhookTestResponse(StrictModel):
    """Safe result of a Feishu Webhook test."""

    success: bool
    detail: str
