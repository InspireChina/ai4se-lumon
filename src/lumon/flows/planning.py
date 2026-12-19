"""Resolve Workspace workflows and validate optional planning Skill dependencies."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

from lumon.errors import PreflightError
from lumon.flows.catalog import FlowCatalog, FlowValidationError
from lumon.flows.defaults import ensure_planning_workflows
from lumon.flows.model import PLANNING_SKILLS, FlowDefinition
from lumon.skills.manager import CodexSkillManager
from lumon.skills.settings import WorkspaceSkillSettings


def available_skill(path: Path, disabled: frozenset[str]) -> bool:
    return (
        not path.is_symlink()
        and not path.parent.is_symlink()
        and path.is_file()
        and str(path) not in disabled
        and str(path.resolve()) not in disabled
    )


def scheduled_definition(
    workspace: Path,
    workspace_id: UUID,
    flow_id: str,
    *,
    skill_backed: bool,
    skills_root: Path,
    state_root: Path,
) -> FlowDefinition:
    """Old Skill schedules may only run the matching planning workflow."""
    if flow_id in PLANNING_SKILLS:
        ensure_planning_workflows(workspace, workspace_id=workspace_id)
    definition = FlowCatalog(workspace).read(flow_id)
    if skill_backed and definition.planning_skill != flow_id:
        raise FlowValidationError("The original planning workflow is no longer available.")
    if definition.enabled and definition.planning_skill:
        path = skills_root / definition.planning_skill / "SKILL.md"
        if not available_skill(path, WorkspaceSkillSettings(state_root).load(workspace_id)):
            raise PreflightError(f"Install and enable the {definition.planning_skill} Skill first.")
    return definition


async def resolve_workflow(
    workspace: Path,
    workspace_id: UUID,
    flow_id: str,
    *,
    skills_root: Path,
    state_root: Path,
    manager: CodexSkillManager,
    skill_backed: bool | None = None,
) -> FlowDefinition:
    definition = scheduled_definition(
        workspace,
        workspace_id,
        flow_id,
        skills_root=skills_root,
        state_root=state_root,
        skill_backed=bool(skill_backed),
    )
    if definition.planning_skill and definition.enabled:
        inventory = await manager.inventory(workspace, workspace_id)
        path = skills_root / definition.planning_skill / "SKILL.md"
        if not any(
            item.enabled
            and item.codex_enabled
            and item.name == definition.planning_skill
            and item.path == str(path)
            for item in inventory.skills
        ):
            raise PreflightError("Enable the planning Skill in Codex before running it.")
    return definition
