"""The single Python CLI entrypoint for Lumon."""

from __future__ import annotations

from collections.abc import Sequence

import typer

from lumon.cli.commands import (
    agent,
    auto_test,
    cleanup,
    delivery,
    doctor,
    flow,
    help,
    init,
    scan,
    ui,
    update,
    version,
    webhook,
    workspace,
)
from lumon.version import __version__

app = typer.Typer(
    name="lumon",
    help="Lumon Workspace and Agent tooling.",
    no_args_is_help=True,
    add_completion=False,
)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit()


@app.callback()
def callback(
    version_flag: bool = typer.Option(
        False,
        "--version",
        callback=_version_callback,
        is_eager=True,
        help="Show the installed version.",
    ),
) -> None:
    """Global CLI options."""

    del version_flag


app.command("init")(init.command)
app.command("cleanup")(cleanup.command)
app.command("doctor")(doctor.command)
app.command("update")(update.command)
app.command("ui")(ui.command)
app.command("version")(version.command)
app.command("help")(help.command)
app.add_typer(agent.agent_app, name="agent")
app.add_typer(workspace.workspace_app, name="workspace")
app.add_typer(delivery.delivery_app, name="delivery")
app.add_typer(scan.scan_app, name="scan")
app.add_typer(auto_test.test_app, name="auto-test")
app.add_typer(auto_test.test_app, name="test", hidden=True)
app.add_typer(flow.flow_app, name="flow")
app.add_typer(webhook.webhook_app, name="webhook")


def main(argv: Sequence[str] | None = None) -> int:
    """Run Typer and translate its process exit into a return code."""

    try:
        result = app(
            prog_name="lumon",
            args=list(argv) if argv is not None else None,
            standalone_mode=True,
        )
        return int(result or 0)
    except SystemExit as exc:
        return exc.code if isinstance(exc.code, int) else 1
