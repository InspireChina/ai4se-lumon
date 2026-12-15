"""Install the user-level scheduler for Workspace Auto Delivery polls."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Protocol
from uuid import UUID

from lumon.errors import PreflightError
from lumon.tools.launchd import install_job, remove_job
from lumon.tools.launchd import launchd_path as launchd_path
from lumon.tools.launchd import launchd_timing as launchd_timing
from lumon.tools.storage import file_lock, transaction
from lumon.workspace.registry import UserStateLayout
from lumon.workspace.settings import AutoDeliverySettings


@contextmanager
def execution_lock(
    state_root: Path,
    workspace_id: UUID,
    *,
    skip_if_busy: bool = False,
    inherited: int | None = None,
) -> Generator[int | None]:
    path = state_root / "locks" / f"delivery-execution-{workspace_id}.lock"
    with file_lock(path, wait=False, inherited=inherited) as fd:
        if fd is None and not skip_if_busy:
            raise PreflightError("Another Auto Delivery poll is already running.")
        yield fd


@asynccontextmanager
async def delivery_lock(
    state_root: Path, workspace_id: UUID, *, inherited: int | None = None
) -> AsyncGenerator[None]:
    """Wait for recovery, then leave the receipt lock available to CLI children."""
    with execution_lock(state_root, workspace_id, inherited=inherited):
        while True:
            with delivery_receipt_lock(state_root, workspace_id, skip_if_busy=True) as acquired:
                if acquired:
                    break
            await asyncio.sleep(0.05)
        yield


@contextmanager
def delivery_receipt_lock(
    state_root: Path, workspace_id: UUID, *, skip_if_busy: bool = False, wait: bool = False
) -> Generator[bool]:
    path = state_root / "locks" / f"delivery-{workspace_id}.lock"
    with transaction(path, wait=wait) as acquired:
        if not acquired and not skip_if_busy:
            raise PreflightError("Another Auto Delivery poll is already running.")
        yield acquired


class DeliveryScheduler(Protocol):
    """OS scheduling boundary used by Dashboard settings."""

    def apply(
        self,
        workspace: Path,
        workspace_id: UUID,
        settings: AutoDeliverySettings,
    ) -> None:
        """Install, update, or remove one Workspace schedule."""


class LaunchdDeliveryScheduler:
    """Manage one owner-level macOS LaunchAgent per Workspace."""

    def __init__(self, state_root: Path | None = None) -> None:
        self.state_root = UserStateLayout.from_root(state_root).root

    def apply(
        self,
        workspace: Path,
        workspace_id: UUID,
        settings: AutoDeliverySettings,
    ) -> None:
        """Write and load the current schedule, or remove it when disabled."""

        if not settings.enabled:
            self.remove(workspace_id)
            return
        install_job(
            self.plist_path(workspace_id),
            command="delivery",
            workspace=workspace,
            workspace_id=workspace_id,
            state_root=self.state_root,
            expression=settings.schedule_expression,
            label="Auto Delivery",
        )

    def remove(self, workspace_id: UUID) -> None:
        remove_job(self.plist_path(workspace_id))

    def plist_path(self, workspace_id: UUID) -> Path:
        """Return the stable LaunchAgent path for one Workspace."""

        return Path.home() / "Library" / "LaunchAgents" / f"com.lumon.delivery.{workspace_id}.plist"
