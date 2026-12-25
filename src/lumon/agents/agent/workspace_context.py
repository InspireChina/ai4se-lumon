"""Resolve a Workspace and build the bounded prompt sent to an Agent runner."""

from __future__ import annotations

from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from lumon.agents.agent.config import AgentConfig
from lumon.agents.agent.model import AgentChannelContext, Message, WorkspaceContext
from lumon.agents.agent.prompt import PromptRenderer
from lumon.agents.agent.soul import SoulLoader
from lumon.capabilities.catalog import CapabilityCatalog
from lumon.capabilities.model import CapabilityBrief
from lumon.errors import AgentRuntimeError, PreflightError, WorkspaceNotFoundError
from lumon.flows.catalog import FlowCatalog
from lumon.flows.model import FlowBrief, FlowDefinition
from lumon.workspace.config import load_workspace_config
from lumon.workspace.layout import WorkspaceLayout
from lumon.workspace.manifest import load_manifest
from lumon.workspace.model import RepositoryRecord
from lumon.workspace.registry import WorkspaceRegistration, WorkspaceRegistry
from lumon.workspace.settings import WorkspaceSettingsStore


class WorkspaceContextBuilder:
    """Keep Workspace selection and prompt assembly behind one narrow interface."""

    def __init__(
        self,
        config: AgentConfig,
        registry: WorkspaceRegistry | None = None,
        soul_loader: SoulLoader | None = None,
        prompt_renderer: PromptRenderer | None = None,
    ) -> None:
        self.config = config
        self.registry = registry or WorkspaceRegistry()
        self.soul_loader = soul_loader or SoulLoader()
        self.prompt_renderer = prompt_renderer or PromptRenderer()

    def resolve_workspace(
        self, *, automation: Literal["scan", "delivery"] | None = None, interactive: bool = False
    ) -> WorkspaceContext:
        """Resolve the configured or unique Workspace and validate its identity."""

        registration = self._select_registration()
        layout = WorkspaceLayout.from_root(registration.path)
        if not layout.root.is_dir():
            raise AgentRuntimeError(f"Configured Workspace path is unavailable: {layout.root}")

        try:
            manifest = load_manifest(layout.manifest)
            workspace_config = load_workspace_config(layout.workspace_config)
        except Exception as exc:
            if isinstance(exc, (AgentRuntimeError, WorkspaceNotFoundError)):
                raise
            raise AgentRuntimeError(
                f"Configured Workspace metadata is invalid: {layout.root}"
            ) from exc
        if manifest.workspace_id != registration.workspace_id:
            raise AgentRuntimeError(
                f"Workspace manifest ID does not match the registry: {layout.root}"
            )
        if workspace_config.name != manifest.name:
            raise AgentRuntimeError(
                f"Workspace name differs between manifest and configuration: {layout.root}"
            )

        agents_text = _read_agents(layout.agents_instructions)
        del interactive
        flow_snapshot = FlowCatalog(layout.root).discover()
        flows = flow_snapshot.briefs
        capability_snapshot = CapabilityCatalog(layout.root).discover()
        jira_target = _jira_target(self.registry.layout.root, manifest.workspace_id)
        records = workspace_config.repositories
        if automation == "scan":
            records = tuple(record for record in records if record.auto_scan)
        elif automation == "delivery":
            records = tuple(record for record in records if record.auto_delivery)
        repositories = tuple(_repository_context(record) for record in records)
        return WorkspaceContext(
            workspace_id=manifest.workspace_id,
            name=manifest.name,
            path=layout.root,
            agents_path=layout.agents_instructions,
            manifest_path=layout.manifest,
            workspace_config_path=layout.workspace_config,
            agents_text=agents_text,
            repositories=repositories,
            flow_briefs=flows,
            capability_briefs=capability_snapshot.briefs,
            jira_target=jira_target,
        )

    def build_prompt(
        self,
        context: WorkspaceContext,
        history: tuple[Message, ...],
        user_message: str,
        *,
        channel_context: AgentChannelContext | None = None,
        scheduled_flow: FlowDefinition | None = None,
        include_source_rules: bool | None = None,
    ) -> str:
        """Build a self-contained Agent prompt from identity, rules, and history."""

        return self.prompt_renderer.render(
            context=context,
            history=history,
            soul=self.soul_loader.load(),
            user_message=user_message,
            channel_context=channel_context,
            scheduled_flow=scheduled_flow,
            include_source_rules=include_source_rules,
        )

    def build_resume_prompt(
        self,
        user_message: str,
        *,
        channel_context: AgentChannelContext | None = None,
        repositories: tuple[str, ...] | None = None,
        include_repository_guidance: bool = True,
        repositories_unchanged: bool = False,
        include_source_rules: bool | None = None,
        capability_briefs: tuple[CapabilityBrief, ...] = (),
        flow_briefs: tuple[FlowBrief, ...] = (),
    ) -> str:
        """Build a small prompt for a resumed Session."""

        return self.prompt_renderer.render_resume(
            user_message=user_message,
            channel_context=channel_context,
            include_repository_guidance=include_repository_guidance,
            repositories=repositories,
            repositories_unchanged=repositories_unchanged,
            include_source_rules=include_source_rules,
            capability_briefs=capability_briefs,
            flow_briefs=flow_briefs,
        )

    def _select_registration(self) -> WorkspaceRegistration:
        if self.config.default_workspace_id is not None:
            registration = self.registry.find(self.config.default_workspace_id)
            if registration is None:
                raise WorkspaceNotFoundError(
                    f"Configured default Workspace is not registered: "
                    f"{self.config.default_workspace_id}"
                )
            return registration

        registrations: tuple[WorkspaceRegistration, ...] = self.registry.list()
        if not registrations:
            raise WorkspaceNotFoundError(
                "Agent has no Workspace. Initialize or register one before starting the Agent."
            )
        if len(registrations) > 1:
            raise AgentRuntimeError(
                "Agent has multiple Workspaces but no default_workspace_id is configured."
            )
        return next(iter(registrations))


def _repository_context(record: RepositoryRecord) -> str:
    text = f"{record.name} ({record.path}, branch {record.branch})"
    if record.mcp_server:
        remote = urlsplit(record.url).path.strip("/").removesuffix(".git")
        text += f"; MCP: {record.mcp_server}; remote: {remote}"
    return text


def _jira_target(state_root: Path, workspace_id: object) -> str | None:
    """Expose only the validated Jira site/project, never the rest of Workspace settings."""

    from uuid import UUID

    if not isinstance(workspace_id, UUID):
        return None
    try:
        jira = WorkspaceSettingsStore(state_root).load(workspace_id).jira
    except PreflightError:
        return None
    if jira is None:
        return None
    return f"{jira.site} / {jira.project}"


def _read_agents(path: Path) -> str:
    if not path.exists():
        return "(AGENTS.md is not present.)"
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise AgentRuntimeError(f"Unable to read Workspace instructions: {path}") from exc
