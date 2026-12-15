"""Preview or apply maintenance to one storage scope."""

import json
from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

import typer

from lumon.errors import LumonError
from lumon.maintenance.home import clean_home
from lumon.maintenance.workspace import clean_workspace
from lumon.workspace.registry import WorkspaceRegistry


def command(
    workspace_id: Annotated[
        UUID | None,
        typer.Option(
            "--workspace-id",
            help="Limit cleanup to this registered Workspace instead of user state.",
        ),
    ] = None,
    apply: Annotated[
        bool,
        typer.Option("--apply", help="Permanently remove eligible files and expired payloads."),
    ] = False,
) -> None:
    """Preview local retention. Use --apply to delete eligible data."""
    registry = WorkspaceRegistry()
    now = datetime.now(UTC)
    try:
        if workspace_id:
            counts = clean_workspace(registry, workspace_id, now, apply=apply)
        else:
            counts = clean_home(registry, now, apply=apply)
    except (LumonError, OSError, RuntimeError) as exc:
        typer.echo("Cleanup could not finish. Check locks and storage. Preview again.", err=True)
        raise typer.Exit(code=3) from exc
    typer.echo(json.dumps({"mode": "applied" if apply else "preview", **counts}))
