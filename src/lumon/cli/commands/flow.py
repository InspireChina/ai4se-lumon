"""Run scheduled Workspace Flows by their explicit Flow ID."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from typing import Annotated
from uuid import UUID

import typer

from lumon.errors import LumonError, PreflightError
from lumon.flows.catalog import FlowValidationError
from lumon.flows.planning import scheduled_definition
from lumon.flows.scheduler import LaunchdFlowScheduler
from lumon.flows.service import FlowService
from lumon.tools.safety import sanitize_output
from lumon.workspace.layout import WorkspaceLayout
from lumon.workspace.manifest import load_manifest
from lumon.workspace.registry import WorkspaceRegistry
from lumon.workspace.settings import FlowScheduleSettings, WorkspaceSettingsStore

flow_app = typer.Typer(
    name="flow",
    help="Run a specific scheduled Workspace Flow.",
    no_args_is_help=True,
    add_completion=False,
)


@flow_app.command("run")
def run(
    flow_id: Annotated[str, typer.Option("--flow-id")],
    workspace: Annotated[Path, typer.Option("--workspace")] = Path("."),
    workspace_id: Annotated[UUID | None, typer.Option("--workspace-id")] = None,
    run_id: Annotated[str | None, typer.Option("--run-id", hidden=True)] = None,
    lock_fd: Annotated[int | None, typer.Option("--lock-fd", hidden=True)] = None,
    planning: Annotated[bool | None, typer.Option("--planning/--no-planning", hidden=True)] = None,
) -> None:
    """Run a saved Workflow independently of its schedule."""
    try:
        root, identity = _workspace_identity(workspace)
        registration = WorkspaceRegistry().find(identity)
        if workspace_id not in (None, identity) or not registration or registration.path != root:
            raise PreflightError("The requested Workspace does not match its registration.")
        asyncio.run(
            FlowService().run(
                identity, flow_id, skill_backed=planning, run_id=run_id, lock_fd=lock_fd
            )
        )
    except LumonError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=exc.exit_code) from exc


@flow_app.command("poll")
def poll(
    flow_id: Annotated[str, typer.Option("--flow-id", help="Exact Workspace Flow ID.")],
    workspace: Annotated[Path, typer.Option("--workspace", dir_okay=True)] = Path("."),
    workspace_id: Annotated[str | None, typer.Option("--workspace-id")] = None,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Run one scheduled Flow only when its Workspace schedule is enabled."""

    try:
        root, manifest_id = _workspace_identity(workspace)
        selected_id = _parse_workspace_id(workspace_id) if workspace_id else manifest_id
        if selected_id != manifest_id:
            raise PreflightError("The requested Workspace ID does not match its manifest.")

        settings = WorkspaceSettingsStore().load(selected_id)
        schedule = next(
            (item for item in settings.flow_schedules if item.flow_id == flow_id),
            None,
        )
        if schedule is None or not schedule.enabled:
            _emit({"status": "disabled", "flow_id": flow_id}, json_output)
            return

        service = FlowService()
        try:
            definition = scheduled_definition(
                root,
                selected_id,
                flow_id,
                skill_backed=schedule.skill_backed,
                skills_root=service.skills_root,
                state_root=service.registry.layout.root,
            )
        except FlowValidationError:
            _retire_schedule(root, selected_id, schedule, remove=True)
            _emit({"status": "flow_unavailable", "flow_id": flow_id}, json_output)
            return
        if not definition.enabled:
            _retire_schedule(root, selected_id, schedule, remove=False)
            _emit({"status": "flow_disabled", "flow_id": flow_id}, json_output)
            return

        result = asyncio.run(service.run(selected_id, flow_id, skill_backed=schedule.skill_backed))
        detail = sanitize_output((result.final_text or "").strip())[:4_000]
        _emit(
            {
                "status": "completed",
                "flow_id": flow_id,
                "workspace_id": str(selected_id),
                "detail": detail,
            },
            json_output,
        )
    except LumonError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=exc.exit_code) from exc


def _workspace_identity(workspace: Path) -> tuple[Path, UUID]:
    root = workspace.expanduser().resolve()
    manifest = load_manifest(WorkspaceLayout.from_root(root).manifest)
    return root, manifest.workspace_id


def _parse_workspace_id(value: str) -> UUID:
    try:
        return UUID(value)
    except ValueError as exc:
        raise PreflightError("Workspace ID must be a valid UUID.") from exc


def _emit(payload: dict[str, object], json_output: bool) -> None:
    if json_output:
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    typer.echo(f"Flow poll: {payload['status']}")


def _retire_schedule(
    workspace: Path, workspace_id: UUID, schedule: FlowScheduleSettings, *, remove: bool
) -> None:
    settings_store = WorkspaceSettingsStore()
    with settings_store.locked(workspace_id):
        current = settings_store.load(workspace_id)
        if schedule not in current.flow_schedules:
            return
        disabled = replace(schedule, enabled=False)
        LaunchdFlowScheduler().apply(workspace, workspace_id, disabled)
        schedules = tuple(
            disabled if item == schedule else item
            for item in current.flow_schedules
            if not remove or item != schedule
        )
        settings_store.save(replace(current, flow_schedules=schedules))
