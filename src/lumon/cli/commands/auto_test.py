"""Run Auto Test through the same service used by the Dashboard."""

from __future__ import annotations

import asyncio
import json
import signal
import sys
from typing import Annotated
from uuid import UUID

import typer
from pydantic import JsonValue, TypeAdapter, ValidationError

from lumon.auto_test.control import LIMIT, ControlRequest, PrepareRepo, Progress, Submit, send
from lumon.auto_test.evidence import Attachment
from lumon.auto_test.model import BackendEvidenceRecord, PollResult
from lumon.auto_test.report import Submission
from lumon.auto_test.service import AutoTestService
from lumon.errors import LumonError, PreflightError

test_app = typer.Typer(
    name="auto-test", help="Run Jira acceptance tests.", no_args_is_help=True, add_completion=False
)
WorkspaceId = Annotated[UUID, typer.Option("--workspace-id")]


@test_app.command("check")
def check(
    workspace_id: WorkspaceId,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Check the local Auto Test environment."""
    try:
        report = asyncio.run(AutoTestService().preflight(workspace_id))
    except LumonError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=exc.exit_code) from exc
    if json_output:
        typer.echo(report.model_dump_json())
    else:
        for item in report.checks:
            typer.echo(f"{item.name} · {item.status} · {item.detail}")
        for name, present in report.qa_variables.items():
            typer.echo(f"{name} · {'set' if present else 'missing'}")
    if not report.ready:
        raise typer.Exit(code=1)


@test_app.command("poll")
def poll(
    workspace_id: WorkspaceId,
    manual: Annotated[
        bool, typer.Option("--manual", help="Check Jira once even with scheduling off.")
    ] = False,
    retest: Annotated[UUID | None, typer.Option("--retest")] = None,
    pilot_issue: Annotated[
        str | None,
        typer.Option("--issue-key", help="Pilot one issue in the configured Jira project."),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Check the saved JQL and execute one eligible issue."""
    try:
        result = asyncio.run(_poll(workspace_id, manual, retest, pilot_issue))
    except asyncio.CancelledError as exc:
        raise typer.Exit(code=130) from exc
    except LumonError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=exc.exit_code) from exc
    if json_output:
        typer.echo(result.model_dump_json())
    else:
        typer.echo(f"Auto Test: {result.status}" + (f" · {result.detail}" if result.detail else ""))
    if result.status == "failed":
        raise typer.Exit(code=1)


async def _poll(
    workspace_id: UUID, manual: bool, retest: UUID | None, pilot_issue: str | None
) -> PollResult:
    loop = asyncio.get_running_loop()
    task = asyncio.create_task(
        AutoTestService().poll(workspace_id, manual=manual, retest=retest, pilot_issue=pilot_issue)
    )
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        return await task
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


@test_app.command("stop")
def stop(workspace_id: WorkspaceId, run_id: UUID) -> None:
    """Request cancellation of the selected run."""
    try:
        AutoTestService().store(workspace_id).stop(run_id)
    except LumonError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=exc.exit_code) from exc
    typer.echo("Auto Test stopping.")


@test_app.command("publish")
def publish(workspace_id: WorkspaceId, run_id: UUID) -> None:
    """Retry publishing stored evidence and the existing Jira result comment."""
    try:
        run = asyncio.run(AutoTestService().retry_publication(workspace_id, run_id))
    except LumonError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=exc.exit_code) from exc
    typer.echo(run.jira.model_dump_json())
    if run.jira.status != "published":
        raise typer.Exit(code=1)


RunId = Annotated[UUID, typer.Option("--run-id")]


def _send(run_id: UUID, request: ControlRequest) -> None:
    try:
        reply = send(run_id, request)
    except PreflightError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(1) from None
    typer.echo(reply or "Accepted.")


@test_app.command("prepare-repo")
def prepare_repo(
    run_id: RunId,
    repo: Annotated[str, typer.Option("--repo", help="Registered Workspace repository name.")],
) -> None:
    """Prepare one read-only pinned repository worktree on demand for this run."""
    try:
        _send(run_id, PrepareRepo(repository=repo))
    except ValidationError:
        typer.echo("Invalid repository name.", err=True)
        raise typer.Exit(1) from None


@test_app.command("progress")
def progress(
    run_id: RunId,
    detail: Annotated[str, typer.Option("--detail")],
    case_id: Annotated[str | None, typer.Option("--case-id")] = None,
) -> None:
    """Record a brief, credential-free progress update."""
    try:
        _send(run_id, Progress(detail=detail, case_id=case_id))
    except ValidationError:
        typer.echo("Invalid case ID or progress detail.", err=True)
        raise typer.Exit(1) from None


@test_app.command("attach")
def attach(
    run_id: RunId,
    file: Annotated[str, typer.Option("--file")],
    case_id: Annotated[str, typer.Option("--case-id")],
    ac: Annotated[list[str], typer.Option("--ac")],
    platform: Annotated[str, typer.Option("--platform")],
    mode: Annotated[str, typer.Option("--mode")],
    target: Annotated[
        str | None, typer.Option("--target", help="Configured platform name.")
    ] = None,
    step: Annotated[int | None, typer.Option("--step", help="One-based case step.")] = None,
    attempt: Annotated[int, typer.Option("--attempt", help="Case execution number.")] = 1,
    purpose: Annotated[
        str, typer.Option("--purpose", help="acceptance or diagnostic")
    ] = "acceptance",
) -> None:
    """Archive an inbox PNG, MP4, WebM or backend JSON. Repeat --ac for multiple criteria."""
    try:
        _send(
            run_id,
            Attachment.model_validate(
                dict(
                    file=file,
                    case_id=case_id,
                    ac=ac,
                    platform=platform,
                    mode=mode,
                    target=target,
                    step=step,
                    attempt=attempt,
                    purpose=purpose,
                )
            ),
        )
    except ValidationError:
        typer.echo(
            "Check evidence file, case, AC, platform, mode, target, step, attempt and purpose.",
            err=True,
        )
        raise typer.Exit(1) from None


@test_app.command("submit")
def submit(run_id: RunId) -> None:
    """Read a final acceptance report as JSON on stdin."""
    try:
        payload = sys.stdin.buffer.read(LIMIT + 1)
        if len(payload) > LIMIT:
            raise ValueError
        report = TypeAdapter[JsonValue](JsonValue).validate_json(payload)
        _send(run_id, Submit(report=report))
    except (ValueError, OSError):
        typer.echo("Invalid JSON report on stdin.", err=True)
        raise typer.Exit(1) from None


@test_app.command("schema")
def schema(
    backend_evidence: Annotated[
        bool,
        typer.Option("--backend-evidence", help="Show the JSON schema for backend evidence files."),
    ] = False,
) -> None:
    """Show the JSON schema accepted by submit (or backend attach files)."""
    model_schema = (
        BackendEvidenceRecord.model_json_schema()
        if backend_evidence
        else Submission.model_json_schema()
    )
    typer.echo(json.dumps(model_schema, ensure_ascii=False))
