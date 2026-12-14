"""Execute an exact saved Workflow independently of its scheduling policy."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from uuid import UUID

from lumon.agents.agent.config import AgentConfigStore
from lumon.agents.agent.model import AgentResult
from lumon.agents.agent.runner import AgentRunner, create_agent_runner
from lumon.agents.agent.workspace_context import WorkspaceContextBuilder
from lumon.errors import AgentRuntimeError, PreflightError
from lumon.flows.planning import resolve_workflow
from lumon.flows.scheduler import flow_lock
from lumon.skills.installer import SkillInstaller
from lumon.skills.manager import CodexSkillManager
from lumon.skills.settings import WorkspaceSkillSettings
from lumon.tools.safety import sanitize_output
from lumon.usage import record_usage
from lumon.workspace.registry import WorkspaceRegistry


class FlowService:
    """Share prompt construction and overlap protection between manual and scheduled runs."""

    def __init__(
        self,
        registry: WorkspaceRegistry | None = None,
        agent_config_store: AgentConfigStore | None = None,
        runner: AgentRunner | None = None,
        *,
        skills_root: Path | None = None,
        skill_manager: CodexSkillManager | None = None,
    ) -> None:
        self.registry = registry or WorkspaceRegistry()
        self.agent_config_store = agent_config_store or AgentConfigStore(self.registry.layout.root)
        self.runner = runner
        self.skills_root = skills_root or SkillInstaller().skills_root
        self.skill_manager = skill_manager or CodexSkillManager(
            settings=WorkspaceSkillSettings(self.registry.layout.root)
        )

    async def run(
        self, workspace_id: UUID, flow_id: str, *, skill_backed: bool | None = None
    ) -> AgentResult:
        """Run saved instructions without changing or requiring an enabled schedule."""

        registration = self.registry.find(workspace_id)
        if registration is None:
            raise PreflightError("The Workspace is not registered.")
        flow, planning = await resolve_workflow(
            registration.path,
            workspace_id,
            flow_id,
            skills_root=self.skills_root,
            state_root=self.registry.layout.root,
            manager=self.skill_manager,
            skill_backed=skill_backed,
        )
        if not flow.enabled:
            raise PreflightError("Enable this Workflow before running it.")
        config = self.agent_config_store.load().for_scenario("workflow")
        if not config.enabled:
            raise PreflightError("The Lumon Agent is disabled.")
        builder = WorkspaceContextBuilder(
            replace(config, default_workspace_id=workspace_id), self.registry
        )
        context = builder.resolve_workspace()
        message = f"Run the Workspace Flow '{flow.flow_id}' now."
        if planning:
            message += (
                " This is an unattended draft only. Use only a planning task explicitly "
                "assigned to this workflow in the workspace instructions. If none is "
                "specified, report missing input and stop. Do not infer a task from chat "
                "history or the backlog. Never write to Jira, send messages, change code "
                "or start delivery. Return the full Markdown draft for human approval."
            )
        prompt = builder.build_prompt(context, (), message, scheduled_flow=flow)
        runner = self.runner or create_agent_runner(config)
        with flow_lock(self.registry.layout.root, workspace_id, flow_id):
            with record_usage(
                self.registry.layout.root,
                workspace_id,
                "workflow",
                flow_id=flow_id,
                model=config.agent_model,
                effort=config.agent_reasoning_effort,
            ) as usage:
                result = await runner.run(context.path, prompt)
                usage.status = result.status
        if result.status != "succeeded":
            diagnostic = sanitize_output(result.failure_diagnostic or "Workflow did not complete.")
            raise AgentRuntimeError(diagnostic)
        return result
