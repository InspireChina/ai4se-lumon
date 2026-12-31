"""FastAPI routes for the local Lumon Dashboard."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, cast
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import (
    APIRouter,
    FastAPI,
    HTTPException,
    Query,
    Request,
    Response,
)
from fastapi import (
    Path as PathParameter,
)
from fastapi.responses import FileResponse, JSONResponse
from pydantic import ValidationError

from lumon import __version__
from lumon.dashboard.chat_history import ChatInteractionDetail, ChatInteractionPage, ChatKind
from lumon.dashboard.schemas import (
    AgentAccessEntry,
    AgentAccessResponse,
    AgentAccessUpdate,
    AgentModelResponse,
    AgentObservabilityResponse,
    AgentSettingsResponse,
    AgentSettingsUpdate,
    AutoDeliveryResponse,
    AutoScanResponse,
    BootstrapResponse,
    CapabilityContentRequest,
    CapabilityDocumentResponse,
    CapabilitySummaryResponse,
    CodexCliStatusResponse,
    DeliveryActivityResponse,
    DeliveryControlRequest,
    DeliveryHistoryResponse,
    DeliveryPollResponse,
    DeliveryRunResponse,
    DependencyCheckResponse,
    FeishuWebhookResponse,
    FeishuWebhookTestRequest,
    FlowContentRequest,
    FlowDocumentResponse,
    FlowRunResponse,
    FlowScheduleUpdate,
    FlowSummaryResponse,
    HealthResponse,
    InitializeWorkspaceRequest,
    InitializeWorkspaceResponse,
    JiraSettingsRequest,
    JiraSettingsResponse,
    JiraTestResponse,
    JqlPreviewRequest,
    McpCreateRequest,
    McpDiscoveryResponse,
    McpInventoryResponse,
    McpRemoveRequest,
    McpServerResponse,
    McpUpdateRequest,
    RegisterWorkspaceRequest,
    RemoteRepositoriesRequest,
    RemoteRepositoryInput,
    RepositoryBranchesRequest,
    RepositoryBranchRequest,
    RepositoryOverviewResponse,
    RepositoryResultResponse,
    RepositoryScopesRequest,
    RepositorySearchRequest,
    RepositoryVersionResponse,
    ScanFindingIgnoreRequest,
    ScanFindingResponse,
    ScanRunResponse,
    SetupResponse,
    SkillInventoryResponse,
    SkillResponse,
    SkillUpdateRequest,
    WebhookTestResponse,
    WorkflowScheduleResponse,
    WorkspaceExportPreview,
    WorkspaceExportRequest,
    WorkspaceExportSelection,
    WorkspaceFolderSelectionResponse,
    WorkspaceOverviewResponse,
    WorkspaceResponse,
    WorkspaceSettingsResponse,
    WorkspaceSettingsUpdate,
)
from lumon.dashboard.service import (
    AgentObservabilitySettingsUpdate,
    AgentSettingsView,
    CapabilityDocumentView,
    CapabilitySummaryView,
    DashboardService,
    FlowDocumentView,
    FlowSummaryView,
    WorkspaceListItem,
    WorkspaceSettingsView,
)
from lumon.dashboard.service import (
    AgentSettingsUpdate as AgentSettingsUpdateRequest,
)
from lumon.errors import InvalidInputError, LumonError, PreflightError, WorkspaceNotFoundError
from lumon.scan.model import ScanFinding, ScanRun
from lumon.tools.codex_mcp import McpNewServer
from lumon.tools.github_repositories import (
    GithubRepository,
    authenticated_hosts,
    repository_organizations,
    search_repositories,
)
from lumon.tools.github_repositories import repository_branches as source_repository_branches
from lumon.tools.jira_delivery import JqlPreview
from lumon.usage import UsagePage, usage_page
from lumon.visual.environment import EnvironmentSnapshot
from lumon.workspace.export_files import ExportReport, WorkspaceExport
from lumon.workspace.settings import validate_jira_settings

# Route functions are consumed by FastAPI's runtime decorators.
# pyright cannot observe that registration and reports them as unused otherwise.
# pyright: reportUnusedFunction=false


def create_app(service: DashboardService | None = None) -> FastAPI:
    """Create a fresh FastAPI application with an isolated Dashboard service."""

    dashboard_service = service or DashboardService()
    from lumon.auto_test.service import AutoTestService
    from lumon.dashboard.auto_test_routes import add_auto_test_routes

    app = FastAPI(title="Lumon Dashboard", version=__version__)
    app.state.dashboard_service = dashboard_service
    router = APIRouter(prefix="/api")

    @router.get("/health", response_model=HealthResponse)
    def health() -> HealthResponse:
        return HealthResponse(ok=True, version=__version__)

    @router.get("/bootstrap", response_model=BootstrapResponse)
    def bootstrap(request: Request) -> BootstrapResponse:
        workspaces = _service(request).list_workspaces()
        return BootstrapResponse(
            version=__version__,
            workspace_count=len(workspaces),
            has_workspaces=bool(workspaces),
        )

    @router.get("/repository-sources", response_model=list[str])
    def repository_sources(request: Request) -> list[str]:
        _require_local_origin(request)
        return list(authenticated_hosts())

    @router.get("/setup", response_model=SetupResponse)
    def setup(request: Request, response: Response) -> SetupResponse:
        _require_local_origin(request)
        response.headers["Cache-Control"] = "no-store"
        service = _service(request)
        report = service.setup_report()
        agent = service.agent_settings()
        return SetupResponse(
            checks=[
                DependencyCheckResponse.model_validate(item, from_attributes=True)
                for item in report.checks
            ],
            hosts=list(report.hosts),
            ready=report.ready,
            all_ready=report.all_ready,
            agent_configured=bool(agent.feishu_app_id and agent.feishu_app_configured),
        )

    @router.post("/repository-sources/organizations", response_model=list[str])
    def organizations(request: Request, payload: RepositorySearchRequest) -> list[str]:
        _require_local_origin(request)
        return list(repository_organizations(payload.host, page=payload.page))

    @router.post("/repository-sources/branches", response_model=list[str])
    def source_branches(request: Request, payload: RepositoryBranchesRequest) -> list[str]:
        _require_local_origin(request)
        return list(source_repository_branches(payload.host, payload.repository, page=payload.page))

    @router.post("/repository-sources/search", response_model=list[RemoteRepositoryInput])
    def search_repository_sources(
        request: Request, payload: RepositorySearchRequest
    ) -> list[RemoteRepositoryInput]:
        _require_local_origin(request)
        return [
            RemoteRepositoryInput(
                name=item.name,
                full_name=item.full_name,
                clone_url=item.clone_url,
                branch=item.branch,
                mcp_server=item.mcp_server,
            )
            for item in search_repositories(
                payload.host,
                payload.query,
                page=payload.page,
                **({"organization": payload.organization} if payload.organization else {}),
            )
        ]

    @router.get("/agent/access", response_model=AgentAccessResponse)
    def agent_access(request: Request, response: Response) -> AgentAccessResponse:
        _require_local_origin(request)
        response.headers["Cache-Control"] = "no-store"
        app_id, entries = _service(request).agent_access()
        return AgentAccessResponse(
            app_id=app_id,
            entries=[
                AgentAccessEntry.model_validate(entry, from_attributes=True) for entry in entries
            ],
        )

    @router.put("/agent/access", status_code=204)
    def set_agent_access(request: Request, payload: AgentAccessUpdate) -> Response:
        if not request.headers.get("origin"):
            raise HTTPException(status_code=403, detail="Local dashboard origin required")
        _require_local_origin(request)
        if not _service(request).set_agent_access(
            payload.app_id, payload.kind, payload.subject_id, payload.status
        ):
            raise HTTPException(status_code=409, detail="Refresh the access list")
        return Response(status_code=204)

    @router.get("/agent/settings", response_model=AgentSettingsResponse)
    def agent_settings(request: Request, response: Response) -> AgentSettingsResponse:
        response.headers["Cache-Control"] = "no-store"
        return _agent_settings_response(_service(request).agent_settings())

    @router.put("/agent/settings", response_model=AgentSettingsResponse)
    def update_agent_settings(
        request: Request, payload: AgentSettingsUpdate
    ) -> AgentSettingsResponse:
        observability = payload.observability
        settings = _service(request).update_agent_settings(
            AgentSettingsUpdateRequest(
                enabled=payload.enabled,
                default_workspace_id=payload.default_workspace_id,
                agent_model=payload.agent_model,
                agent_reasoning_effort=payload.agent_reasoning_effort,
                scenario_overrides=payload.scenario_overrides,
                feishu_app_id=payload.feishu_app_id,
                feishu_app_secret=payload.feishu_app_secret,
                observability=AgentObservabilitySettingsUpdate(
                    enabled=observability.enabled,
                    base_url=observability.base_url,
                    sample_rate=observability.sample_rate,
                    public_key=observability.public_key,
                    secret_key=observability.secret_key,
                    clear_credentials=observability.clear_credentials,
                ),
            )
        )
        return _agent_settings_response(settings)

    @router.get("/agent/models", response_model=list[AgentModelResponse])
    async def agent_models(request: Request, response: Response) -> list[AgentModelResponse]:
        response.headers["Cache-Control"] = "no-store"
        models = await _service(request).agent_models()
        return [
            AgentModelResponse(
                model=model.model,
                display_name=model.display_name,
                description=model.description,
                default_reasoning_effort=model.default_reasoning_effort,
                supported_reasoning_efforts=list(model.supported_reasoning_efforts),
            )
            for model in models
        ]

    @router.get("/agent/codex-status", response_model=CodexCliStatusResponse)
    async def codex_cli_status(
        request: Request, response: Response, refresh: bool = False
    ) -> CodexCliStatusResponse:
        response.headers["Cache-Control"] = "no-store"
        status = await _service(request).codex_cli_status(refresh=refresh)
        return CodexCliStatusResponse(
            status=status.status,
            binary_path=status.binary_path,
            installed_version=status.installed_version,
            latest_version=status.latest_version,
        )

    @router.get("/workspaces", response_model=list[WorkspaceResponse])
    def list_workspaces(request: Request) -> list[WorkspaceResponse]:
        return [_workspace_response(item) for item in _service(request).list_workspaces()]

    def export_snapshot(
        request: Request, workspace_id: UUID, selection: WorkspaceExportSelection
    ) -> WorkspaceExport:
        _require_local_origin(request)
        return _service(request).workspace_export(
            workspace_id, include=selection.include, exclude=selection.exclude
        )

    @router.post("/workspaces/{workspace_id}/export/preview")
    def preview_workspace_export(
        request: Request, workspace_id: UUID, payload: WorkspaceExportPreview
    ) -> ExportReport:
        output = Path(payload.output) if payload.output else None
        return export_snapshot(request, workspace_id, payload).publish(output=output, dry_run=True)

    @router.post("/workspaces/{workspace_id}/export")
    def export_workspace(
        request: Request, workspace_id: UUID, payload: WorkspaceExportRequest
    ) -> ExportReport:
        return export_snapshot(request, workspace_id, payload).publish(output=Path(payload.output))

    @router.post("/workspaces/{workspace_id}/export/archive")
    def download_workspace_export(
        request: Request, workspace_id: UUID, payload: WorkspaceExportSelection
    ) -> Response:
        snapshot = export_snapshot(request, workspace_id, payload)
        return Response(
            content=snapshot.archive_bytes(),
            media_type="application/gzip",
            headers={
                "Content-Disposition": 'attachment; filename="workspace.tar.gz"',
                "Cache-Control": "no-store",
            },
        )

    @router.get("/workspaces/{workspace_id}/mcp", response_model=McpInventoryResponse)
    async def mcp_inventory(
        request: Request, response: Response, workspace_id: UUID
    ) -> McpInventoryResponse:
        response.headers["Cache-Control"] = "no-store"
        inventory = await _service(request).mcp_servers(workspace_id)
        return McpInventoryResponse(
            servers=[
                McpServerResponse.model_validate(server, from_attributes=True)
                for server in inventory.servers
            ],
            user_version=inventory.user_version,
        )

    @router.get("/workspaces/{workspace_id}/skills", response_model=SkillInventoryResponse)
    async def skill_inventory(
        request: Request, response: Response, workspace_id: UUID
    ) -> SkillInventoryResponse:
        _require_local_origin(request)
        response.headers["Cache-Control"] = "no-store"
        inventory = await _service(request).skills(workspace_id)
        return SkillInventoryResponse(
            skills=[
                SkillResponse.model_validate(skill, from_attributes=True)
                for skill in inventory.skills
            ],
            error_count=inventory.error_count,
        )

    @router.put("/workspaces/{workspace_id}/skills/{skill_id}", status_code=204)
    async def update_skill(
        request: Request, workspace_id: UUID, skill_id: str, payload: SkillUpdateRequest
    ) -> Response:
        _require_local_origin(request)
        await _service(request).set_skill_enabled(workspace_id, skill_id, payload.enabled)
        return Response(status_code=204)

    @router.post("/workspaces/{workspace_id}/mcp", status_code=204)
    async def add_mcp(request: Request, workspace_id: UUID, payload: McpCreateRequest) -> Response:
        _require_local_origin(request)
        server = McpNewServer(
            payload.name,
            payload.transport,
            payload.command,
            tuple(payload.args),
            payload.url,
            payload.bearer_token_env_var,
        )
        await _service(request).add_mcp(workspace_id, server, payload.expected_version)
        return Response(status_code=204)

    @router.post(
        "/workspaces/{workspace_id}/mcp/{name}/discover", response_model=McpDiscoveryResponse
    )
    async def discover_mcp(request: Request, workspace_id: UUID, name: str) -> McpDiscoveryResponse:
        _require_local_origin(request)
        result = await _service(request).discover_mcp(workspace_id, name)
        return McpDiscoveryResponse(
            auth_status=result.auth_status,
            runtime_status=result.runtime_status,
            tools=list(result.tools),
            failed=result.failed,
            total_tools=result.total_tools,
            description=result.description,
        )

    @router.put("/workspaces/{workspace_id}/mcp/{name}", status_code=204)
    async def update_mcp(
        request: Request, workspace_id: UUID, name: str, payload: McpUpdateRequest
    ) -> Response:
        _require_local_origin(request)
        await _service(request).set_mcp_enabled(
            workspace_id, name, payload.enabled, payload.expected_version
        )
        return Response(status_code=204)

    @router.post("/workspaces/{workspace_id}/mcp/{name}/remove", status_code=204)
    async def remove_mcp(
        request: Request, workspace_id: UUID, name: str, payload: McpRemoveRequest
    ) -> Response:
        _require_local_origin(request)
        await _service(request).remove_mcp(workspace_id, name, payload.expected_version)
        return Response(status_code=204)

    @router.get("/workspaces/{workspace_id}/conversations", response_model=ChatInteractionPage)
    def chat_conversations(
        request: Request,
        response: Response,
        workspace_id: UUID,
        kind: ChatKind = "all",
        search: str = Query(default="", max_length=200),
        limit: int = Query(default=20, ge=1, le=50),
        offset: int = Query(default=0, ge=0, le=2_147_483_647),
    ) -> ChatInteractionPage:
        response.headers["Cache-Control"] = "no-store"
        return _service(request).chat_conversations(
            workspace_id, kind=kind, search=search, limit=limit, offset=offset
        )

    @router.get(
        "/workspaces/{workspace_id}/conversations/{run_id}",
        response_model=ChatInteractionDetail,
        response_model_exclude_none=True,
    )
    def chat_interaction(
        request: Request, response: Response, workspace_id: UUID, run_id: str
    ) -> ChatInteractionDetail:
        response.headers["Cache-Control"] = "no-store"
        detail = _service(request).chat_interaction(workspace_id, run_id)
        if detail is None:
            raise HTTPException(
                status_code=404,
                detail="Conversation message not found.",
                headers={"Cache-Control": "no-store"},
            )
        return detail

    @router.post(
        "/workspaces/{workspace_id}/conversations/{run_id}/resend",
        response_model=ChatInteractionDetail,
    )
    def resend_chat_reply(
        request: Request, response: Response, workspace_id: UUID, run_id: str
    ) -> ChatInteractionDetail:
        _require_local_origin(request)
        response.headers["Cache-Control"] = "no-store"
        return _service(request).resend_chat_reply(workspace_id, run_id)

    @router.post(
        "/workspaces/select-folder",
        response_model=WorkspaceFolderSelectionResponse,
    )
    def select_workspace_folder(request: Request) -> WorkspaceFolderSelectionResponse:
        path = _service(request).select_workspace_folder()
        return WorkspaceFolderSelectionResponse(path=path, cancelled=path is None)

    @router.post("/workspaces/register", response_model=WorkspaceResponse, status_code=201)
    def register_workspace(
        request: Request, payload: RegisterWorkspaceRequest
    ) -> WorkspaceResponse:
        service = _service(request)
        registration = service.register_workspace(_path(payload.path))
        item = next(
            item
            for item in service.list_workspaces()
            if item.registration.workspace_id == registration.workspace_id
        )
        return _workspace_response(item)

    @router.post(
        "/workspaces/initialize",
        response_model=InitializeWorkspaceResponse,
        status_code=201,
    )
    def initialize_workspace(
        request: Request, payload: InitializeWorkspaceRequest
    ) -> InitializeWorkspaceResponse:
        _require_local_origin(request)
        result, registration = _service(request).initialize_workspace(
            _path(payload.path),
            payload.name,
            tuple(payload.repositories),
            tuple(GithubRepository(**item.model_dump()) for item in payload.remote_repositories),
        )
        return InitializeWorkspaceResponse(
            status=result.status,
            workspace=result.workspace,
            workspace_id=registration.workspace_id,
            repositories=[
                RepositoryResultResponse(
                    name=item.name,
                    path=item.path,
                    status=item.status,
                    branch=item.branch,
                )
                for item in result.repositories
            ],
        )

    @router.get("/usage", response_model=UsagePage)
    def token_usage(
        request: Request,
        response: Response,
        start: datetime,
        end: datetime,
        workspace_id: UUID | None = None,
        before: Annotated[int | None, Query(gt=0, lt=2**63)] = None,
    ) -> UsagePage:
        response.headers["Cache-Control"] = "no-store"
        if (
            start.tzinfo is None
            or end.tzinfo is None
            or not (timedelta(0) < end - start <= timedelta(days=367))
        ):
            raise HTTPException(422, "Specify a time zone and a range of up to 366 days.")
        registry = _service(request).registry
        workspaces = {
            registration.workspace_id: registration.name
            for registration in registry.list()
            if workspace_id is None or workspace_id == registration.workspace_id
        }
        if workspace_id is not None and not workspaces:
            raise HTTPException(404, "Workspace is not registered.")
        try:
            return usage_page(registry.layout.root, workspaces, start, end, before)
        except sqlite3.Error as exc:
            raise HTTPException(503, "Usage history is unavailable.") from exc

    @router.get(
        "/workspaces/{workspace_id}/overview",
        response_model=WorkspaceOverviewResponse,
    )
    def workspace_overview(request: Request, workspace_id: UUID) -> WorkspaceOverviewResponse:
        overview = _service(request).overview(workspace_id)
        return WorkspaceOverviewResponse(
            workspace_id=overview.workspace_id,
            name=overview.name,
            path=overview.path,
            created_at=overview.created_at,
            lumon_version=overview.lumon_version,
            repositories=[
                RepositoryOverviewResponse(
                    name=item.name,
                    path=item.path,
                    branch=item.branch,
                    health=item.health,
                    detail=item.detail,
                    remote_only=item.remote_only,
                    mcp_server=item.mcp_server,
                    remote_name=item.remote_name,
                    auto_scan=item.auto_scan,
                    auto_delivery=item.auto_delivery,
                )
                for item in overview.repositories
            ],
            repositories_version=overview.repositories_version,
            workflow_schedules=[
                WorkflowScheduleResponse(
                    flow_id=item.flow_id,
                    name=item.name,
                    enabled=item.enabled,
                    schedule_expression=item.schedule_expression,
                )
                for item in overview.workflow_schedules
            ],
        )

    @router.post("/workspaces/{workspace_id}/repositories", status_code=204)
    def add_remote_repositories(
        request: Request, workspace_id: UUID, payload: RemoteRepositoriesRequest
    ) -> Response:
        _require_local_origin(request)
        _service(request).add_remote_repositories(
            workspace_id,
            payload.expected_version,
            tuple(GithubRepository(**item.model_dump()) for item in payload.repositories),
        )
        return Response(status_code=204)

    @router.put(
        "/workspaces/{workspace_id}/repositories/scope", response_model=RepositoryVersionResponse
    )
    def update_repository_scopes(
        request: Request, workspace_id: UUID, payload: RepositoryScopesRequest
    ) -> RepositoryVersionResponse:
        _require_local_origin(request)
        version = _service(request).update_repository_scopes(
            workspace_id,
            payload.expected_version,
            tuple((item.name, item.auto_scan, item.auto_delivery) for item in payload.repositories),
        )
        return RepositoryVersionResponse(repositories_version=version)

    @router.get("/workspaces/{workspace_id}/repositories/{name}/branches", response_model=list[str])
    def repository_branches(
        request: Request, response: Response, workspace_id: UUID, name: str
    ) -> list[str]:
        response.headers["Cache-Control"] = "no-store"
        return list(_service(request).repository_branches(workspace_id, name))

    @router.put(
        "/workspaces/{workspace_id}/repositories/{name}/branch",
        response_model=RepositoryVersionResponse,
    )
    def update_repository_branch(
        request: Request, workspace_id: UUID, name: str, payload: RepositoryBranchRequest
    ) -> RepositoryVersionResponse:
        _require_local_origin(request)
        version = _service(request).update_repository_branch(
            workspace_id, name, payload.expected_version, payload.branch
        )
        return RepositoryVersionResponse(repositories_version=version)

    @router.get("/workspaces/{workspace_id}/environment", response_model=EnvironmentSnapshot)
    def visual_environment(
        request: Request, workspace_id: UUID, response: Response, refresh: bool = False
    ) -> EnvironmentSnapshot:
        response.headers["Cache-Control"] = "no-store"
        return _service(request).visual_environment(workspace_id, refresh=refresh)

    @router.get(
        "/workspaces/{workspace_id}/settings",
        response_model=WorkspaceSettingsResponse,
    )
    def workspace_settings(request: Request, workspace_id: UUID) -> WorkspaceSettingsResponse:
        return _settings_response(_service(request).settings(workspace_id))

    @router.get("/workspaces/{workspace_id}/deliveries", response_model=DeliveryHistoryResponse)
    def delivery_history(
        request: Request, response: Response, workspace_id: UUID, include_polls: bool = True
    ) -> DeliveryHistoryResponse:
        response.headers["Cache-Control"] = "no-store"
        runs, polls = _service(request).deliveries(workspace_id, include_polls=include_polls)
        return DeliveryHistoryResponse(
            runs=[
                DeliveryRunResponse.model_validate(run, from_attributes=True).model_copy(
                    update={"stopping": _service(request).delivery_stopping(workspace_id, run)}
                )
                for run in runs
            ],
            polls=[
                DeliveryPollResponse.model_validate(poll, from_attributes=True) for poll in polls
            ],
        )

    @router.post("/workspaces/{workspace_id}/deliveries/{run_id}/resume", status_code=202)
    def resume_delivery(
        request: Request, workspace_id: UUID, run_id: str, command: DeliveryControlRequest
    ) -> dict[str, bool]:
        _service(request).resume_delivery(workspace_id, run_id, attempt=command.attempt)
        return {"accepted": True}

    @router.post("/workspaces/{workspace_id}/deliveries/{run_id}/stop", status_code=202)
    def stop_delivery(
        request: Request, workspace_id: UUID, run_id: str, command: DeliveryControlRequest
    ) -> dict[str, bool]:
        _service(request).stop_delivery(workspace_id, run_id, attempt=command.attempt)
        return {"accepted": True}

    @router.delete("/workspaces/{workspace_id}/deliveries/{run_id}", status_code=204)
    def delete_delivery_history(request: Request, workspace_id: UUID, run_id: str) -> None:
        _service(request).delete_delivery_history(workspace_id, run_id)

    @router.get(
        "/workspaces/{workspace_id}/deliveries/{run_id}/activity",
        response_model=list[DeliveryActivityResponse],
    )
    def delivery_activity(
        request: Request, response: Response, workspace_id: UUID, run_id: str
    ) -> list[DeliveryActivityResponse]:
        response.headers["Cache-Control"] = "no-store"
        return [
            DeliveryActivityResponse.model_validate(item, from_attributes=True)
            for item in _service(request).delivery_activity(workspace_id, run_id)
        ]

    @router.get(
        "/workspaces/{workspace_id}/scans",
        response_model=list[ScanRunResponse],
    )
    def list_scans(
        request: Request, workspace_id: UUID, response: Response
    ) -> list[ScanRunResponse]:
        response.headers["Cache-Control"] = "no-store"
        service = _service(request)
        return [
            _scan_response(item, service.scan_stopping(workspace_id, item))
            for item in service.scans(workspace_id)
        ]

    @router.post(
        "/workspaces/{workspace_id}/scans",
        response_model=ScanRunResponse,
        status_code=202,
    )
    def start_scan(request: Request, workspace_id: UUID) -> ScanRunResponse:
        return _scan_response(_service(request).start_scan(workspace_id), False)

    @router.post("/workspaces/{workspace_id}/scans/{run_id}/retry-publish")
    def retry_scan_publish(request: Request, workspace_id: UUID, run_id: str) -> ScanRunResponse:
        _require_local_origin(request)
        return _scan_response(_service(request).retry_scan_publish(workspace_id, run_id))

    @router.post("/workspaces/{workspace_id}/scans/{run_id}/stop", status_code=202)
    def stop_scan(request: Request, workspace_id: UUID, run_id: str) -> dict[str, bool]:
        _require_local_origin(request)
        _service(request).stop_scan(workspace_id, run_id)
        return {"accepted": True}

    @router.post(
        "/workspaces/{workspace_id}/scans/{run_id}/findings/{finding_index}/ignore",
        response_model=list[ScanRunResponse],
    )
    def ignore_scan_finding(
        request: Request,
        workspace_id: UUID,
        run_id: str,
        finding_index: Annotated[int, PathParameter(ge=0)],
        payload: ScanFindingIgnoreRequest,
    ) -> list[ScanRunResponse]:
        _require_local_origin(request)
        service = _service(request)
        runs = service.ignore_scan_finding(
            workspace_id, run_id, finding_index, ignored=payload.ignored
        )
        return [_scan_response(run, service.scan_stopping(workspace_id, run)) for run in runs]

    @router.get("/workspaces/{workspace_id}/scans/{run_id}/artifacts/{kind}")
    def scan_artifact(
        request: Request,
        workspace_id: UUID,
        run_id: str,
        kind: str,
    ) -> FileResponse:
        path = _service(request).scan_artifact(workspace_id, run_id, kind)
        media_type = "application/pdf" if kind == "pdf" else "text/html"
        return FileResponse(
            path,
            media_type=media_type,
            filename=path.name,
            content_disposition_type="inline" if kind == "html" else "attachment",
        )

    @router.get(
        "/workspaces/{workspace_id}/flows",
        response_model=list[FlowSummaryResponse],
    )
    def list_flows(request: Request, workspace_id: UUID) -> list[FlowSummaryResponse]:
        return [_flow_summary_response(item) for item in _service(request).flows(workspace_id)]

    @router.post(
        "/workspaces/{workspace_id}/flows",
        response_model=FlowDocumentResponse,
        status_code=201,
    )
    def create_flow(
        request: Request, workspace_id: UUID, payload: FlowContentRequest
    ) -> FlowDocumentResponse:
        return _flow_document_response(_service(request).create_flow(workspace_id, payload.content))

    @router.get(
        "/workspaces/{workspace_id}/flows/{flow_id}",
        response_model=FlowDocumentResponse,
    )
    def get_flow(request: Request, workspace_id: UUID, flow_id: str) -> FlowDocumentResponse:
        return _flow_document_response(_service(request).flow(workspace_id, flow_id))

    @router.put(
        "/workspaces/{workspace_id}/flows/{flow_id}",
        response_model=FlowDocumentResponse,
    )
    def update_flow(
        request: Request,
        workspace_id: UUID,
        flow_id: str,
        payload: FlowContentRequest,
    ) -> FlowDocumentResponse:
        return _flow_document_response(
            _service(request).update_flow(workspace_id, flow_id, payload.content)
        )

    @router.put(
        "/workspaces/{workspace_id}/flows/{flow_id}/schedule",
        response_model=FlowDocumentResponse,
    )
    async def update_flow_schedule(
        request: Request,
        workspace_id: UUID,
        flow_id: str,
        payload: FlowScheduleUpdate,
        response: Response,
    ) -> FlowDocumentResponse:
        _require_local_origin(request)
        response.headers["Cache-Control"] = "no-store"
        return _flow_document_response(
            await _service(request).update_flow_schedule(
                workspace_id,
                flow_id,
                payload.enabled,
                payload.schedule_expression,
            )
        )

    @router.post("/workspaces/{workspace_id}/flows/{flow_id}/run", status_code=202)
    def run_flow(request: Request, workspace_id: UUID, flow_id: str) -> FlowRunResponse:
        return _service(request).run_flow(workspace_id, flow_id)

    @router.get("/workspaces/{workspace_id}/flows/{flow_id}/runs/latest")
    def latest_flow_run(
        request: Request, workspace_id: UUID, flow_id: str, response: Response
    ) -> FlowRunResponse | None:
        response.headers["Cache-Control"] = "no-store"
        return _service(request).latest_flow_run(workspace_id, flow_id)

    @router.delete("/workspaces/{workspace_id}/flows/{flow_id}", status_code=204)
    def delete_flow(request: Request, workspace_id: UUID, flow_id: str) -> None:
        _service(request).delete_flow(workspace_id, flow_id)

    @router.get(
        "/workspaces/{workspace_id}/capabilities",
        response_model=list[CapabilitySummaryResponse],
    )
    def list_capabilities(
        request: Request,
        workspace_id: UUID,
    ) -> list[CapabilitySummaryResponse]:
        return [
            _capability_summary_response(item)
            for item in _service(request).capabilities(workspace_id)
        ]

    @router.post(
        "/workspaces/{workspace_id}/capabilities",
        response_model=CapabilityDocumentResponse,
        status_code=201,
    )
    def create_capability(
        request: Request,
        workspace_id: UUID,
        payload: CapabilityContentRequest,
    ) -> CapabilityDocumentResponse:
        return _capability_document_response(
            _service(request).create_capability(workspace_id, payload.content)
        )

    @router.get(
        "/workspaces/{workspace_id}/capabilities/{capability_id}",
        response_model=CapabilityDocumentResponse,
    )
    def get_capability(
        request: Request,
        workspace_id: UUID,
        capability_id: str,
    ) -> CapabilityDocumentResponse:
        return _capability_document_response(
            _service(request).capability(workspace_id, capability_id)
        )

    @router.put(
        "/workspaces/{workspace_id}/capabilities/{capability_id}",
        response_model=CapabilityDocumentResponse,
    )
    def update_capability(
        request: Request,
        workspace_id: UUID,
        capability_id: str,
        payload: CapabilityContentRequest,
    ) -> CapabilityDocumentResponse:
        return _capability_document_response(
            _service(request).update_capability(
                workspace_id,
                capability_id,
                payload.content,
            )
        )

    @router.delete(
        "/workspaces/{workspace_id}/capabilities/{capability_id}",
        status_code=204,
    )
    def delete_capability(
        request: Request,
        workspace_id: UUID,
        capability_id: str,
    ) -> None:
        _service(request).delete_capability(workspace_id, capability_id)

    @router.put(
        "/workspaces/{workspace_id}/settings",
        response_model=WorkspaceSettingsResponse,
    )
    def update_workspace_settings(
        request: Request,
        workspace_id: UUID,
        payload: WorkspaceSettingsUpdate,
    ) -> WorkspaceSettingsResponse:
        update = payload.feishu_webhook
        auto_delivery = payload.auto_delivery
        auto_scan = payload.auto_scan
        jira = None
        if payload.jira is not None:
            _require_local_origin(request)
            jira = validate_jira_settings(payload.jira.site, payload.jira.project)
        settings = _service(request).update_settings(
            workspace_id,
            enabled=update.enabled if update is not None else None,
            url_provided=update is not None and "url" in update.model_fields_set,
            url=update.url if update is not None else None,
            auto_delivery_enabled=(auto_delivery.enabled if auto_delivery is not None else None),
            auto_delivery_feishu_notifications=(
                auto_delivery.feishu_notifications if auto_delivery is not None else None
            ),
            auto_delivery_statuses=auto_delivery.statuses if auto_delivery else None,
            statuses_provided=bool(auto_delivery and "statuses" in auto_delivery.model_fields_set),
            auto_delivery_schedule_expression=(
                auto_delivery.schedule_expression if auto_delivery is not None else None
            ),
            auto_delivery_jira_site=(
                auto_delivery.jira_site if auto_delivery is not None else None
            ),
            auto_delivery_trigger_jql=(
                auto_delivery.trigger_jql if auto_delivery is not None else None
            ),
            auto_delivery_publish_mode=(
                auto_delivery.publish_mode if auto_delivery is not None else None
            ),
            auto_delivery_target_branch=(
                auto_delivery.target_branch if auto_delivery is not None else None
            ),
            auto_scan_enabled=(auto_scan.enabled if auto_scan is not None else None),
            auto_scan_lookback_days=(auto_scan.lookback_days if auto_scan is not None else None),
            auto_scan_create_jira_bugs=(
                auto_scan.create_jira_bugs if auto_scan is not None else None
            ),
            auto_scan_schedule_expression=(
                auto_scan.schedule_expression if auto_scan is not None else None
            ),
            auto_scan_workflow_description=(
                auto_scan.workflow_description if auto_scan is not None else None
            ),
            jira=jira,
        )
        return _settings_response(settings)

    @router.post("/workspaces/{workspace_id}/settings/jira/preview")
    async def preview_jira_query(
        request: Request, response: Response, workspace_id: UUID
    ) -> JqlPreview:
        _require_local_origin(request)
        response.headers["Cache-Control"] = "no-store"
        # FastAPI's default validation response echoes the input, which can contain secrets.
        try:
            draft = JqlPreviewRequest.model_validate_json(await request.body())
        except ValidationError:
            return JqlPreview(error="syntax")
        return await _service(request).preview_jira_query(workspace_id, draft.jql)

    @router.post("/workspaces/{workspace_id}/settings/jira/test")
    async def test_jira_connection(
        request: Request, workspace_id: UUID, payload: JiraSettingsRequest
    ) -> JiraTestResponse:
        _require_local_origin(request)
        jira = validate_jira_settings(payload.site, payload.project)
        result = await _service(request).test_jira_connection(workspace_id, jira)
        return JiraTestResponse(success=result.success, detail=result.detail)

    @router.post(
        "/workspaces/{workspace_id}/settings/feishu/test",
        response_model=WebhookTestResponse,
    )
    def test_feishu_webhook(
        request: Request,
        workspace_id: UUID,
        payload: FeishuWebhookTestRequest,
    ) -> WebhookTestResponse:
        result = _service(request).test_feishu_webhook(
            workspace_id,
            url_provided="url" in payload.model_fields_set,
            url=payload.url,
        )
        return WebhookTestResponse(success=result.success, detail=result.detail)

    add_auto_test_routes(
        router,
        AutoTestService(dashboard_service.registry, dashboard_service.settings_store),
        _require_local_origin,
    )
    app.include_router(router)
    app.add_exception_handler(WorkspaceNotFoundError, cast(Any, _not_found_handler))
    app.add_exception_handler(LumonError, cast(Any, _lumon_error_handler))
    return app


def _service(request: Request) -> DashboardService:
    return cast(DashboardService, request.app.state.dashboard_service)


def _path(value: str) -> Path:
    return Path(value).expanduser().resolve()


def _workspace_response(item: WorkspaceListItem) -> WorkspaceResponse:
    registration = item.registration
    return WorkspaceResponse(
        workspace_id=registration.workspace_id,
        name=registration.name,
        path=registration.path,
        registered_at=registration.registered_at,
        health=item.health,
        detail=item.detail,
    )


def _settings_response(settings: WorkspaceSettingsView) -> WorkspaceSettingsResponse:
    webhook = settings.feishu_webhook
    return WorkspaceSettingsResponse(
        workspace_id=settings.workspace_id,
        jira=JiraSettingsResponse(
            site=settings.jira.site,
            project=settings.jira.project,
            configured=settings.jira_configured,
        ),
        feishu_webhook=FeishuWebhookResponse(
            enabled=webhook.enabled,
            configured=webhook.configured,
            masked_url=webhook.masked_url,
        ),
        auto_delivery=AutoDeliveryResponse(
            enabled=settings.auto_delivery.enabled,
            feishu_notifications=settings.auto_delivery.feishu_notifications,
            statuses=settings.auto_delivery.statuses,
            schedule_expression=settings.auto_delivery.schedule_expression,
            jira_site=settings.auto_delivery.jira_site,
            trigger_jql=settings.auto_delivery.trigger_jql,
            publish_mode=settings.auto_delivery.publish_mode,
            target_branch=settings.auto_delivery.target_branch,
        ),
        auto_scan=AutoScanResponse(
            enabled=settings.auto_scan.enabled,
            lookback_days=settings.auto_scan.lookback_days,
            create_jira_bugs=settings.auto_scan.create_jira_bugs,
            schedule_expression=settings.auto_scan.schedule_expression,
            workflow_description=settings.auto_scan.workflow_description,
        ),
    )


def _scan_response(run: ScanRun, stopping: bool | None = None) -> ScanRunResponse:
    return ScanRunResponse(
        run_id=run.run_id,
        state=run.state.value,
        phase=run.phase,
        started_at=run.started_at.isoformat(),
        finished_at=run.finished_at.isoformat() if run.finished_at else None,
        stage_timings=run.stage_timings,
        lookback_days=run.lookback_days,
        repositories_scanned=run.repositories_scanned,
        repositories_failed=run.repositories_failed,
        findings=[_finding_response(finding) for finding in run.findings],
        failures=list(run.failures),
        hook_results=list(run.hook_results),
        jira_results=list(run.jira_results),
        can_retry_publish=bool(run.retryable_findings),
        html_available=run.html_path is not None,
        pdf_available=run.pdf_path is not None,
        duration_seconds=run.duration_seconds,
        stopping=stopping,
    )


def _finding_response(finding: ScanFinding) -> ScanFindingResponse:
    return ScanFindingResponse(
        title=finding.title,
        severity=finding.severity,
        repository=finding.repository,
        impact=finding.impact,
        trigger=finding.trigger,
        file=finding.file,
        line_range=finding.line_range,
        code_snippet=finding.code_snippet,
        suggestion=finding.suggestion,
        root_cause=finding.root_cause,
        validation=finding.validation,
        issue_id=finding.issue_id,
        issue_status=finding.issue_status,
        jira_result=finding.jira_result,
        pr_url=finding.pr_url,
    )


def _flow_summary_response(summary: FlowSummaryView) -> FlowSummaryResponse:
    return FlowSummaryResponse(
        flow_id=summary.flow_id,
        name=summary.name,
        enabled=summary.enabled,
        brief=summary.brief,
        path=summary.path,
        valid=summary.valid,
        error=summary.error,
    )


def _flow_document_response(document: FlowDocumentView) -> FlowDocumentResponse:
    return FlowDocumentResponse(
        flow_id=document.flow_id,
        name=document.name,
        enabled=document.enabled,
        brief=document.brief,
        path=document.path,
        valid=document.valid,
        error=document.error,
        content=document.content,
        schedule_enabled=document.schedule_enabled,
        schedule_expression=document.schedule_expression,
    )


def _capability_summary_response(
    summary: CapabilitySummaryView,
) -> CapabilitySummaryResponse:
    return CapabilitySummaryResponse(
        capability_id=summary.capability_id,
        name=summary.name,
        enabled=summary.enabled,
        brief=summary.brief,
        path=summary.path,
        valid=summary.valid,
        error=summary.error,
    )


def _capability_document_response(
    document: CapabilityDocumentView,
) -> CapabilityDocumentResponse:
    return CapabilityDocumentResponse(
        capability_id=document.capability_id,
        name=document.name,
        enabled=document.enabled,
        brief=document.brief,
        path=document.path,
        valid=document.valid,
        error=document.error,
        content=document.content,
    )


def _agent_settings_response(settings: AgentSettingsView) -> AgentSettingsResponse:
    # The service returns a typed view; keeping the conversion here ensures the
    # HTTP response never grows a path to credential values by accident.
    observability = settings.observability
    return AgentSettingsResponse(
        daemon_running=settings.daemon_pid is not None,
        daemon_pid=settings.daemon_pid,
        enabled=settings.enabled,
        default_workspace_id=settings.default_workspace_id,
        agent_provider=settings.agent_provider,
        agent_model=settings.agent_model,
        agent_reasoning_effort=settings.agent_reasoning_effort,
        scenario_overrides=settings.scenario_overrides,
        feishu_app_id=settings.feishu_app_id,
        feishu_app_configured=settings.feishu_app_configured,
        feishu_app_secret_masked=settings.feishu_app_secret_masked,
        observability=AgentObservabilityResponse(
            enabled=observability.enabled,
            provider=observability.provider,
            base_url=observability.base_url,
            sample_rate=observability.sample_rate,
            public_key_configured=observability.public_key_configured,
            secret_key_configured=observability.secret_key_configured,
            public_key_masked=observability.public_key_masked,
            secret_key_masked=observability.secret_key_masked,
        ),
    )


def _require_local_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if not origin:
        return
    try:
        parsed = urlsplit(origin)
        valid = (
            parsed.scheme == request.url.scheme == "http"
            and parsed.hostname in {"localhost", "127.0.0.1", "::1"}
            and parsed.hostname == request.url.hostname
            and parsed.port == request.url.port
            and not parsed.username
            and not parsed.password
        )
    except ValueError:
        valid = False
    if not valid:
        raise HTTPException(status_code=403, detail="Invalid request origin")


def _error_response(error: LumonError, status_code: int) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={
            "error": {
                "type": type(error).__name__,
                "message": str(error),
            }
        },
    )


async def _not_found_handler(_: Request, error: WorkspaceNotFoundError) -> JSONResponse:
    return _error_response(error, 404)


async def _lumon_error_handler(_: Request, error: LumonError) -> JSONResponse:
    status_code = 422 if isinstance(error, InvalidInputError) else 400
    if isinstance(error, PreflightError):
        status_code = 409
    return _error_response(error, status_code)
