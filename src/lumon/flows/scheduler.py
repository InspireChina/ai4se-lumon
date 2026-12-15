"""Install one user-level macOS schedule for a specific Workspace flow."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Protocol
from uuid import UUID

from lumon.errors import PreflightError
from lumon.flows.catalog import validate_flow_id
from lumon.flows.planning import scheduled_definition
from lumon.skills.installer import SkillInstaller
from lumon.tools.launchd import install_job, remove_job
from lumon.tools.storage import file_lock
from lumon.workspace.registry import UserStateLayout
from lumon.workspace.settings import FlowScheduleSettings


def flow_lock_path(state_root: Path, workspace_id: UUID, flow_id: str) -> Path:
    validate_flow_id(flow_id)
    return state_root / "locks" / f"flow-{workspace_id}-{flow_id}.lock"


@contextmanager
def flow_lock(
    state_root: Path, workspace_id: UUID, flow_id: str, *, inherited: int | None = None
) -> Generator[int]:
    path = flow_lock_path(state_root, workspace_id, flow_id)
    with file_lock(path, wait=False, inherited=inherited) as fd:
        if fd is None:
            raise PreflightError("This Workflow already has a run in progress.")
        yield fd


class FlowScheduler(Protocol):
    """Operating-system scheduling boundary for one Flow."""

    def apply(
        self,
        workspace: Path,
        workspace_id: UUID,
        schedule: FlowScheduleSettings,
    ) -> None:
        """Install, update, or remove one Flow schedule."""


class LaunchdFlowScheduler:
    """Manage one owner-level LaunchAgent per scheduled Workspace Flow."""

    def __init__(
        self,
        state_root: Path | None = None,
        launch_agents_dir: Path | None = None,
        *,
        skills_root: Path | None = None,
    ) -> None:
        self.state_root = UserStateLayout.from_root(state_root).root
        self.skills_root = skills_root or SkillInstaller().skills_root
        self.launch_agents_dir = launch_agents_dir or (Path.home() / "Library" / "LaunchAgents")

    def apply(
        self,
        workspace: Path,
        workspace_id: UUID,
        schedule: FlowScheduleSettings,
    ) -> None:
        """Install the Flow's schedule only when both it and its Flow are enabled."""

        if not schedule.enabled:
            self.remove(workspace_id, schedule.flow_id)
            return

        definition = scheduled_definition(
            workspace,
            workspace_id,
            schedule.flow_id,
            skill_backed=schedule.skill_backed,
            skills_root=self.skills_root,
            state_root=self.state_root,
        )
        if not definition.enabled:
            self.remove(workspace_id, schedule.flow_id)
            return
        install_job(
            self.plist_path(workspace_id, schedule.flow_id),
            command="flow",
            workspace=workspace,
            workspace_id=workspace_id,
            state_root=self.state_root,
            expression=schedule.schedule_expression,
            label="Flow",
            flow_id=schedule.flow_id,
        )

    def remove(self, workspace_id: UUID, flow_id: str) -> None:
        remove_job(self.plist_path(workspace_id, flow_id))

    def remove_all(self, workspace_id: UUID) -> None:
        # Include orphaned jobs even if the schedule has already left the profile.
        for path in self.launch_agents_dir.glob(f"com.lumon.flow.{workspace_id}.*.plist"):
            remove_job(path)

    def plist_path(self, workspace_id: UUID, flow_id: str) -> Path:
        """Return a stable LaunchAgent path for one Flow schedule."""

        return self.launch_agents_dir / f"{self._label(workspace_id, flow_id)}.plist"

    def _label(self, workspace_id: UUID, flow_id: str) -> str:
        return f"com.lumon.flow.{workspace_id}.{flow_id}"
