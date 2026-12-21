"""Install a Workspace Auto Test poll in the macOS user scheduler."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

from lumon.auto_test.config import AutoTestSettings
from lumon.tools.launchd import install_job, remove_job


class AutoTestScheduler:
    def __init__(self, state_root: Path) -> None:
        self.state_root = state_root

    def apply(self, workspace_id: UUID, workspace: Path, settings: AutoTestSettings) -> None:
        if not settings.enabled:
            self.remove(workspace_id)
            return
        install_job(
            self.plist(workspace_id),
            command="auto-test",
            workspace=workspace,
            workspace_id=workspace_id,
            state_root=self.state_root,
            expression=settings.schedule_expression,
            label="Auto Test",
        )

    def remove(self, workspace_id: UUID) -> None:
        remove_job(self.plist(workspace_id))

    @staticmethod
    def plist(workspace_id: UUID) -> Path:
        return Path.home() / "Library" / "LaunchAgents" / f"com.lumon.test.{workspace_id}.plist"
