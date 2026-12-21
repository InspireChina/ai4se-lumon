"""Capture exact registered branches and manage their read worktrees."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path

from lumon.auto_test.model import Revision
from lumon.errors import PreflightError
from lumon.workspace.config import load_workspace_config
from lumon.workspace.layout import WorkspaceLayout
from lumon.workspace.model import RepositoryRecord
from lumon.workspace.repository_worktree import (
    PreparedWorktree,
    prepare_worktree,
    registered_repository,
    remove_read_worktree,
)


@dataclass(frozen=True, slots=True)
class Source:
    repository: RepositoryRecord
    worktree: PreparedWorktree

    @property
    def revision(self) -> Revision:
        return Revision(
            repository=self.repository.name, branch=self.worktree.branch, sha=self.worktree.revision
        )

    @property
    def path(self) -> Path:
        return Path(self.worktree.path)


class Sources:
    def __init__(self, workspace: Path, task: str) -> None:
        self.workspace = workspace
        self.task = task
        self.pinned: dict[str, Source] = {}

    def registered(self) -> tuple[RepositoryRecord, ...]:
        return load_workspace_config(
            WorkspaceLayout.from_root(self.workspace).workspace_config
        ).repositories

    @property
    def revisions(self) -> tuple[Revision, ...]:
        return tuple(source.revision for source in self.pinned.values())

    async def pin(self, repository: str) -> Source:
        if repository in self.pinned:
            return self.pinned[repository]
        record = registered_repository(self.workspace, repository)
        task = asyncio.create_task(
            asyncio.to_thread(prepare_worktree, self.workspace, record, self.task, mode="read")
        )
        try:
            prepared = await asyncio.shield(task)
        except asyncio.CancelledError:
            result = (await asyncio.gather(task, return_exceptions=True))[0]
            if isinstance(result, PreparedWorktree):
                self.pinned[repository] = Source(record, result)
            raise
        source = Source(record, prepared)
        if prepared.dirty or prepared.revision != prepared.remote_revision:
            raise PreflightError(f"Unable to pin the latest configured revision of {repository}.")
        self.pinned[repository] = source
        return source

    async def close(self) -> None:
        for source in self.pinned.values():
            try:
                await asyncio.to_thread(
                    remove_read_worktree,
                    self.workspace,
                    source.repository,
                    self.task,
                    source.worktree,
                )
            except PreflightError:
                # The existing helper preserves anything it cannot verify as run-owned.
                continue
