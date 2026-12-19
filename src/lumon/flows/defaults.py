"""Install editable planning workflows once per Workspace."""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path
from uuid import UUID

from lumon.flows.catalog import FlowAlreadyExistsError, FlowCatalog, FlowValidationError
from lumon.flows.model import PLANNING_SKILLS


def ensure_planning_workflows(workspace: Path, *, workspace_id: UUID | None = None) -> None:
    """Preserve user overrides, including renamed, invalid and deleted workflows."""
    catalog = FlowCatalog(workspace)
    directory = catalog.layout.flows_dir
    marker = directory / ".planning-workflows-v1"
    if catalog.layout.control_dir.is_symlink() or directory.is_symlink():
        raise FlowValidationError("Cannot install workflows through symbolic links.")
    if marker.exists() or marker.is_symlink():
        return

    if workspace_id is not None:
        # Only seed an existing workspace if its registration still matches the disk.
        from lumon.workspace.manifest import load_manifest

        if load_manifest(catalog.layout.manifest).workspace_id != workspace_id:
            raise FlowValidationError("Workspace identity changed before workflow installation.")
    snapshot = catalog.discover()
    reserved = {item.flow_id for item in snapshot.definitions}
    reserved.update(item.path.stem for item in snapshot.diagnostics)
    reserved.update(item.planning_skill for item in snapshot.definitions if item.planning_skill)
    templates = files("lumon.workspace.templates").joinpath("flows")
    try:
        for name in PLANNING_SKILLS:
            if name in reserved or (directory / f"{name}.md").exists():
                continue
            content = templates.joinpath(f"{name}.md").read_text(encoding="utf-8")
            try:
                catalog.create(content)
            except FlowAlreadyExistsError:
                # An editor or another process created the file after discovery.
                continue
        try:
            marker.touch(exist_ok=False)
        except FileExistsError:
            if not marker.is_file():
                raise
    except OSError as exc:
        raise FlowValidationError("Unable to install planning workflows.") from exc
