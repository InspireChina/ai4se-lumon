"""Install the user-level macOS schedule for Auto Scan polls."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol
from uuid import UUID

from lumon.tools.launchd import install_job, remove_job
from lumon.workspace.registry import UserStateLayout
from lumon.workspace.settings import AutoScanSettings


class ScanScheduler(Protocol):
    """OS scheduling boundary used by Dashboard Auto Scan settings."""

    def apply(self, workspace: Path, workspace_id: UUID, settings: AutoScanSettings) -> None:
        """Install, update, or remove one Workspace schedule."""


class LaunchdScanScheduler:
    """Manage one owner-level macOS LaunchAgent per Workspace."""

    def __init__(self, state_root: Path | None = None) -> None:
        self.state_root = UserStateLayout.from_root(state_root).root

    def apply(self, workspace: Path, workspace_id: UUID, settings: AutoScanSettings) -> None:
        """Write and load the current schedule, or remove it when disabled."""

        if not settings.enabled:
            self.remove(workspace_id)
            return
        install_job(
            self.plist_path(workspace_id),
            command="scan",
            workspace=workspace,
            workspace_id=workspace_id,
            state_root=self.state_root,
            expression=settings.schedule_expression,
            label="Auto Scan",
        )

    def remove(self, workspace_id: UUID) -> None:
        remove_job(self.plist_path(workspace_id))

    def plist_path(self, workspace_id: UUID) -> Path:
        """Return the stable LaunchAgent path for one Workspace."""

        return Path.home() / "Library" / "LaunchAgents" / f"com.lumon.scan.{workspace_id}.plist"
