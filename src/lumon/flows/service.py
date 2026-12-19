"""Execute an exact saved Workflow independently of its scheduling policy."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from uuid import UUID

from lumon.agents.agent.config import AgentConfigStore
from lumon.agents.agent.model import AgentResult
from lumon.agents.agent.runner import AgentRunner, agent_codex_environment, create_agent_runner
from lumon.agents.agent.workspace_context import WorkspaceContextBuilder
from lumon.errors import AgentRuntimeError, LumonError, PreflightError
from lumon.flows.planning import resolve_workflow, scheduled_definition
from lumon.flows.scheduler import flow_lock, flow_lock_path
from lumon.flows.store import FlowRun, FlowRunStore
from lumon.observability import redact_text
from lumon.skills.installer import SkillInstaller
from lumon.skills.manager import CodexSkillManager
from lumon.skills.settings import WorkspaceSkillSettings
from lumon.tools.safety import sanitize_output
from lumon.tools.storage import file_lock
from lumon.tools.worker import start_worker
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
            environment=agent_codex_environment(self.agent_config_store.codex_home),
            settings=WorkspaceSkillSettings(self.registry.layout.root),
        )

    def start(self, workspace: Path, workspace_id: UUID, flow_id: str) -> FlowRun:
        root = self.registry.layout.root
        flow = scheduled_definition(
            workspace,
            workspace_id,
            flow_id,
            skills_root=self.skills_root,
            state_root=root,
            skill_backed=False,
        )
        if not flow.enabled:
            raise PreflightError("Enable this Workflow before running it.")
        if not self.agent_config_store.load().enabled:
            raise PreflightError("The Lumon Agent is disabled.")
        with flow_lock(root, workspace_id, flow_id) as fd:
            store = FlowRunStore(workspace, flow_id)
            run = store.start()
            try:
                start_worker(
                    "flow",
                    state_root=root,
                    workspace=workspace,
                    workspace_id=workspace_id,
                    run_id=run.run_id,
                    lock_fd=fd,
                    options=("--flow-id", flow_id),
                )
            except PreflightError as exc:
                store.finish(run, diagnostic=str(exc))
                raise
            return run

    def latest(self, workspace: Path, workspace_id: UUID, flow_id: str) -> FlowRun | None:
        store = FlowRunStore(workspace, flow_id)
        run = store.latest()
        if run is None or run.status != "running":
            return run
        path = flow_lock_path(self.registry.layout.root, workspace_id, flow_id)
        with file_lock(path, wait=False) as fd:
            current = store.latest()
            if fd is not None and current is not None and current.status == "running":
                return store.finish(current, diagnostic="Workflow worker exited before completion.")
            return current

    async def run(
        self,
        workspace_id: UUID,
        flow_id: str,
        *,
        skill_backed: bool | None = None,
        run_id: str | None = None,
        lock_fd: int | None = None,
    ) -> AgentResult:
        registration = self.registry.find(workspace_id)
        if registration is None:
            raise PreflightError("The Workspace is not registered.")
        workspace = registration.path
        with flow_lock(self.registry.layout.root, workspace_id, flow_id, inherited=lock_fd):
            store = FlowRunStore(workspace, flow_id)
            run = store.start() if run_id is None else store.latest()
            if run is None or (run_id and run.run_id != run_id) or run.status != "running":
                raise PreflightError("This Workflow run is no longer active.")
            try:
                result = await self._execute(
                    workspace, workspace_id, flow_id, skill_backed, run.run_id
                )
            except (asyncio.CancelledError, KeyboardInterrupt):
                store.finish(run, diagnostic="Workflow interrupted.")
                raise
            except LumonError as exc:
                store.finish(run, diagnostic=str(exc) or "Workflow failed.")
                raise
            except Exception as exc:
                store.finish(run, diagnostic="Unexpected Workflow execution failure.")
                raise AgentRuntimeError("Unexpected Workflow execution failure.") from exc
            store.finish(run, output=result.final_text or "")
            return result

    async def _execute(
        self,
        workspace: Path,
        workspace_id: UUID,
        flow_id: str,
        skill_backed: bool | None,
        run_id: str,
    ) -> AgentResult:
        flow = await resolve_workflow(
            workspace,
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
        if flow.planning_skill:
            message += (
                f" Read the enabled {flow.planning_skill} Skill for this workflow."
                " This is an unattended draft only. Use only a planning task explicitly "
                "assigned to this workflow in the workspace instructions. If none is "
                "specified, report missing input and stop. Do not infer a task from chat "
                "history or the backlog. Never write to Jira, send messages, change code "
                "or start delivery. Return the full Markdown draft for human approval."
            )
        prompt = builder.build_prompt(context, (), message, scheduled_flow=flow)
        runner = self.runner or create_agent_runner(
            config, codex_home=self.agent_config_store.codex_home, ephemeral=True
        )
        with record_usage(
            self.registry.layout.root,
            workspace_id,
            "workflow",
            flow_id=flow_id,
            run_id=run_id,
            model=config.agent_model,
            effort=config.agent_reasoning_effort,
        ) as usage:
            result = await runner.run(context.path, prompt)
            usage.status = result.status
        secrets = (
            config.feishu_app_secret,
            config.observability.secret_key,
            config.observability.public_key,
            prompt,
        )
        if result.status != "succeeded":
            detail = result.failure_diagnostic or "Workflow did not complete."
            raise AgentRuntimeError(sanitize_output(redact_text(detail, secrets)))
        return replace(
            result, final_text=sanitize_output(redact_text(result.final_text or "", secrets))
        )
