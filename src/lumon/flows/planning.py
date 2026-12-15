"""Resolve installed planning Skills for the workflow scheduler and Dashboard."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

from lumon.agents.agent.planning import installed_planning_skills
from lumon.errors import PreflightError
from lumon.flows.catalog import FlowCatalog, FlowValidationError
from lumon.flows.model import FlowDefinition
from lumon.skills.manager import CodexSkillManager
from lumon.skills.settings import WorkspaceSkillSettings

PLANNING_NAMES = {
    "lumon-story-planning": "Story Planning",
    "lumon-technical-planning": "Technical Planning",
}


def planning_preview(path: Path) -> str | None:
    """Keep the switch available even when instructions cannot be previewed."""
    if path.is_symlink() or path.parent.is_symlink():
        return None
    try:
        with path.open(encoding="utf-8") as source:
            content = source.read(256_001)
    except (OSError, UnicodeError):
        return None
    return content if len(content) <= 256_000 else None


def scheduled_definition(
    workspace: Path,
    workspace_id: UUID,
    flow_id: str,
    *,
    skill_backed: bool,
    skills_root: Path,
    state_root: Path,
) -> FlowDefinition:
    """Never let an override inherit a different workflow's installed schedule."""
    catalog = FlowCatalog(workspace)
    if not skill_backed:
        return catalog.read(flow_id)
    path = installed_planning_skills(catalog.discover(), skills_root).get(flow_id)
    if path is None:
        raise FlowValidationError("The scheduled planning Skill is no longer available.")
    content = planning_preview(path)
    if not content:
        raise FlowValidationError("Planning instructions are unavailable.")
    disabled = WorkspaceSkillSettings(state_root).load(workspace_id)
    return FlowDefinition(
        flow_id=flow_id,
        name=PLANNING_NAMES[flow_id],
        enabled=str(path) not in disabled,
        brief="",
        path=path,
        content=content,
        body=content,
    )


def local_workflow(
    workspace: Path,
    workspace_id: UUID,
    flow_id: str,
    *,
    skills_root: Path,
    state_root: Path,
    skill_backed: bool | None = None,
) -> tuple[FlowDefinition, bool]:
    if skill_backed is None:
        skill_backed = flow_id in PLANNING_NAMES and flow_id in installed_planning_skills(
            FlowCatalog(workspace).discover(), skills_root
        )
    definition = scheduled_definition(
        workspace,
        workspace_id,
        flow_id,
        skill_backed=skill_backed,
        skills_root=skills_root,
        state_root=state_root,
    )
    return definition, skill_backed


async def resolve_workflow(
    workspace: Path,
    workspace_id: UUID,
    flow_id: str,
    *,
    skills_root: Path,
    state_root: Path,
    manager: CodexSkillManager,
    skill_backed: bool | None = None,
) -> tuple[FlowDefinition, bool]:
    definition, skill_backed = local_workflow(
        workspace,
        workspace_id,
        flow_id,
        skills_root=skills_root,
        state_root=state_root,
        skill_backed=skill_backed,
    )
    if skill_backed and definition.enabled:
        inventory = await manager.inventory(workspace, workspace_id)
        if not any(
            item.enabled
            and item.codex_enabled
            and item.name == flow_id
            and item.path == str(definition.path)
            for item in inventory.skills
        ):
            raise PreflightError("Enable the planning Skill in Codex before running it.")
    return definition, skill_backed
