"""Capture exact registered branches and expose bounded read-only source context."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Literal

from lumon.auto_test.model import ISSUE_PATTERN, Revision
from lumon.auto_test.process import command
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

_SOURCE_SUFFIXES = {
    ".mjs",
    ".cjs",
    ".mts",
    ".cts",
    ".svelte",
    ".css",
    ".scss",
    ".strings",
    ".xcstrings",
    ".storyboard",
    ".xib",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".vue",
    ".swift",
    ".kt",
    ".java",
    ".php",
    ".go",
    ".ftl",
    ".py",
    ".rb",
    ".html",
    ".md",
    ".json",
    ".pbxproj",
    ".xcscheme",
    ".xcworkspacedata",
}
_EXCLUDED_PARTS = {".git", "node_modules", "Pods", "vendor", "dist", "build"}
_LOCKFILES = {"package-lock.json", "pnpm-lock.yaml", "yarn.lock", "Podfile.lock"}
_HISTORY_LIMIT = 128
_SOURCE_LIMIT = 12000
_FILE_MODES = {"000000", "100644", "100755"}
_DIFF_OPTIONS = ("--no-renames", "--no-ext-diff", "--no-textconv", "--no-color")
SourceAction = Literal["list", "read", "compare"]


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

    async def copy_for_build(self, destination: Path) -> Path:
        # Verify the pinned worktree before permitting a build in the disposable copy.
        head = await command(
            ("git", "rev-parse", "HEAD"), label="Verify build source", cwd=self.path, read=True
        )
        if head.decode().strip() != self.worktree.revision:
            raise PreflightError("The pinned Auto Test source changed before building.")
        status = await command(
            ("git", "status", "--porcelain", "--untracked-files=all"),
            label="Verify build source",
            cwd=self.path,
            read=True,
        )
        if status.strip():
            raise PreflightError("The pinned Auto Test source contains local edits.")
        task = asyncio.create_task(
            asyncio.to_thread(
                shutil.copytree,
                self.path,
                destination,
                symlinks=True,
                ignore=shutil.ignore_patterns(".git"),
            )
        )
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.gather(task, return_exceptions=True)
            raise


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

    @asynccontextmanager
    async def build_worktree(self, source: Source) -> AsyncGenerator[Path]:
        """Open a writable, detached worktree at the pinned revision."""
        worktrees = WorkspaceLayout.from_root(self.workspace).control_dir / "worktrees"
        if worktrees.resolve() != worktrees:
            raise PreflightError("Auto Test worktree paths must not contain symlinks.")
        worktrees.mkdir(parents=True, exist_ok=True, mode=0o700)
        with TemporaryDirectory(prefix="auto-test-web-", dir=worktrees) as directory:
            checkout = Path(directory) / "source"
            prepare = asyncio.create_task(
                command(
                    (
                        "git",
                        "-c",
                        "core.hooksPath=/dev/null",
                        "worktree",
                        "add",
                        "--detach",
                        "--",
                        str(checkout),
                        source.revision.sha,
                    ),
                    label="Create Web startup worktree",
                    cwd=source.path,
                )
            )
            try:
                await asyncio.shield(prepare)
                yield checkout
            finally:
                # Wait for Git to finish registration before trying to remove the worktree.
                (prepared,) = await asyncio.gather(prepare, return_exceptions=True)
                if isinstance(prepared, bytes) or checkout.exists():
                    await command(
                        ("git", "worktree", "remove", "--force", "--", str(checkout)),
                        label="Remove Web startup worktree",
                        cwd=source.path,
                    )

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

    async def context(
        self, repository: str, action: SourceAction, query: str, *, issue_key: str = ""
    ) -> str:
        source = self.pinned.get(repository)
        if source is None:
            if not any(record.name == repository for record in self.registered()):
                return "Repository is outside this Workspace."
            try:
                source = await self.pin(repository)
            except PreflightError:
                return "Unable to pin the configured branch of this repository."
        if action == "read":
            return _read_source(source.path, query)
        if action == "compare":
            try:
                return await _compare_source(source, issue_key, query)
            except PreflightError as exc:
                return str(exc)
        return _list_sources(source.path, query)


async def _compare_source(source: Source, issue_key: str, query: str) -> str:
    path = PurePosixPath(query)
    if query and not _allowed_source_path(path):
        raise PreflightError("Source file is outside the allowed repository files.")
    linked = await _linked_change(source, issue_key)
    baseline = (
        await _read_git(
            source,
            "rev-parse",
            "--verify",
            "--end-of-options",
            f"{linked}^1",
            label="Read the parent of the Jira change in local history",
        )
    ).strip()
    revisions = (baseline, source.revision.sha)
    paths = (path.as_posix(),) if query else ()
    changes = await _read_git(
        source,
        "diff",
        *_DIFF_OPTIONS,
        "--raw",
        "-z",
        *revisions,
        "--",
        *paths,
        label="List regression source changes",
    )
    heading = (
        f"Baseline: {baseline} (parent of Jira-linked {linked})\n"
        f"Pinned revision: {source.revision.sha}\n"
        "This comparison can include other changes in the same history.\n"
    )
    changed_files = _regular_source_changes(changes, listing=not query)
    if not query:
        listing = "\n".join(changed_files[:80]) or "No changes in listable source paths."
        if len(changed_files) > 80:
            listing += f"\nShowing 80 of {len(changed_files)} changed source paths."
        return f"{heading}\n{listing}"
    if not changes:
        return f"{heading}\nNo diff for this path between the two revisions."
    if path.as_posix() not in changed_files:
        raise PreflightError("The comparison is only available for regular source files.")
    patch = await _read_git(
        source,
        "diff",
        *_DIFF_OPTIONS,
        "--unified=3",
        *revisions,
        "--",
        *paths,
        label="Read regression source diff",
    )
    if len(patch) > _SOURCE_LIMIT:
        patch = patch[:_SOURCE_LIMIT] + "\nDiff truncated at the source output limit.\n"
    return f"{heading}\n{patch}"


async def _linked_change(source: Source, issue_key: str) -> str:
    if not re.fullmatch(ISSUE_PATTERN, issue_key):
        raise PreflightError("A valid Jira issue key is required for a source comparison.")
    history = await _read_git(
        source,
        "log",
        "--first-parent",
        "--no-show-signature",
        "-z",
        "--format=%H%x00%B",
        f"--max-count={_HISTORY_LIMIT}",
        source.revision.sha,
        "--",
        label="Read local Git history for regression planning",
    )
    token = re.compile(rf"(?<![A-Za-z0-9_-]){re.escape(issue_key)}(?![A-Za-z0-9_])", re.I)
    fields = history.split("\0")
    if fields[-1] or len(fields) % 2 != 1:
        raise PreflightError("Local Git history could not be read for a source comparison.")
    matches = [
        revision
        for revision, message in zip(fields[:-1:2], fields[1:-1:2], strict=True)
        if token.search(message) and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", revision)
    ]
    if not matches:
        raise PreflightError(
            f"No Jira-linked commit found in the latest {_HISTORY_LIMIT} first-parent commits "
            "available locally."
        )
    return matches[-1]


async def _read_git(source: Source, *arguments: str, label: str) -> str:
    output = await command(
        ("git", "--no-pager", "--no-replace-objects", "--literal-pathspecs", *arguments),
        label=label,
        cwd=source.path,
        read=True,
        timeout=15,
    )
    return output.decode("utf-8", errors="replace")


def _regular_source_changes(raw: str, *, listing: bool) -> tuple[str, ...]:
    fields = raw.split("\0")
    if fields[-1] or len(fields) % 2 != 1:
        raise PreflightError("Unable to read the changed source paths from Git.")
    return tuple(
        name
        for header, name in zip(fields[:-1:2], fields[1:-1:2], strict=True)
        if set(header.removeprefix(":").split()[:2]) <= _FILE_MODES
        and _allowed_source_path(PurePosixPath(name), listing=listing)
    )


def _allowed_source_path(path: PurePosixPath, *, listing: bool = False) -> bool:
    if (
        path.is_absolute()
        or not path.parts
        or any(
            part.startswith(".") or part in _EXCLUDED_PARTS or "\0" in part for part in path.parts
        )
    ):
        return False
    if path.name in _LOCKFILES:
        return listing
    if path.name.casefold() in {"secrets.json", "credentials.json", "config.json"}:
        return False
    return path.suffix in _SOURCE_SUFFIXES or path.name in {"Podfile", "Jenkinsfile"}


def source_file(root: Path, name: str, *, listing: bool = False) -> Path | None:
    """Resolve an allowed repository file without following links or leaving its root."""
    if not _allowed_source_path(PurePosixPath(name), listing=listing):
        return None
    path = root / name
    if path.resolve() != path or not path.is_file() or root not in path.parents:
        return None
    return path


def _read_source(root: Path, query: str) -> str:
    if PurePosixPath(query).name in _LOCKFILES and source_file(root, query, listing=True):
        return f"Lockfile present: {query}. Use its name to identify the package manager."
    path = source_file(root, query)
    if path is None:
        return "Source file is outside the allowed repository files."
    with path.open("rb") as stream:
        return stream.read(_SOURCE_LIMIT).decode("utf-8", errors="replace")


def _list_sources(root: Path, query: str) -> str:
    results: list[str] = []
    needle = query.casefold()
    for directory, folders, names in os.walk(root, followlinks=False):
        folders[:] = sorted(
            folder
            for folder in folders
            if not folder.startswith(".") and folder not in _EXCLUDED_PARTS
        )
        for name in sorted(names):
            relative = (Path(directory) / name).relative_to(root).as_posix()
            if (
                needle in relative.casefold()
                and source_file(root, relative, listing=True) is not None
            ):
                results.append(relative)
                if len(results) == 80:
                    return "\n".join(results)
    return "\n".join(results) or "No matching source paths."
