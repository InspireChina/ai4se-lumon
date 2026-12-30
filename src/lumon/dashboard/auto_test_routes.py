# pyright: reportUnusedFunction=false
"""Dashboard controls for the Workspace Auto Test worker and its evidence."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import sys
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import Field, ValidationError

from lumon.auto_test.config import (
    AutoTestControls,
    AutoTestPlatformSettings,
    AutoTestSettings,
    JiraStatusName,
    jira_status_matches,
)
from lumon.auto_test.diagnostics import TestRedactor, report_text
from lumon.auto_test.jira_columns import JiraColumn, jira_columns
from lumon.auto_test.model import (
    ISSUE_PATTERN,
    AcceptanceCriterion,
    Artifact,
    CasePlatform,
    CaseResult,
    CaseStatus,
    JiraReceipt,
    ManualCase,
    ManualCheck,
    Observation,
    PollResult,
    PreflightReport,
    Record,
    Revision,
    RunStatus,
    StageTiming,
    Step,
    TestRun,
)
from lumon.auto_test.platforms import platform_profiles
from lumon.auto_test.scheduler import AutoTestScheduler
from lumon.auto_test.service import AutoTestService
from lumon.auto_test.sources import Sources
from lumon.auto_test.workbook import WorkbookSheet, read_workbook_preview
from lumon.auto_test.workflow import (
    MAX_SOURCE_LENGTH,
    WorkflowDiagram,
    read_workflow,
    reset_workflow,
    save_workflow,
    validate_workflow,
)
from lumon.errors import InvalidInputError, LumonError, PreflightError, WorkspaceNotFoundError
from lumon.workspace.settings import WorkspaceSettings, validate_auto_test_settings


def _fetch_url_preview(url: str) -> str:
    # Credentials and signed query strings stay in encrypted storage. Unknown paths
    # can themselves be bearer links, so only show recognizable download paths.
    parsed = urlsplit(url)
    origin = "https://" + parsed.netloc.rsplit("@", 1)[-1]
    if re.fullmatch(r"/repos/[\w.-]+/[\w.-]+/actions/workflows/[\w.-]+", parsed.path):
        return origin + parsed.path
    if re.fullmatch(r"/[\w.-]+\.(?:apk|ipa|zip|tar(?:\.gz)?)", parsed.path, re.IGNORECASE):
        return origin + parsed.path
    return origin + "/…"


class PlatformControls(AutoTestControls):
    registered_repositories: tuple[str, ...]
    platforms_version: str
    fetch_url_previews: dict[str, dict[str, str]]


class AutoTestLaunch(Record):
    retest: UUID | None = None
    issue_key: str | None = Field(default=None, pattern=ISSUE_PATTERN)


class AutoTestCompletion(Record):
    done_status: JiraStatusName


class AutoTestHistorySelection(Record):
    attempt_ids: tuple[UUID, ...] = Field(min_length=1)


class WorkflowSource(Record):
    source: str = Field(max_length=MAX_SOURCE_LENGTH)


class WorkflowUpdate(WorkflowSource):
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")


class WorkflowResponse(WorkflowUpdate):
    saved: bool

    @classmethod
    def from_diagram(cls, diagram: WorkflowDiagram) -> WorkflowResponse:
        return cls(source=diagram.source, revision=diagram.revision, saved=diagram.saved)


class RunSummary(Record):
    run_id: UUID
    pilot: bool
    issue_key: str
    issue_title: str
    jira_site: str
    started_at: datetime
    finished_at: datetime | None
    status: RunStatus
    phase: str
    stage_timings: tuple[StageTiming, ...]
    detail: str
    counts: dict[CaseStatus, int]
    manual_count: int = 0
    artifacts: tuple[Artifact, ...]
    jira: JiraReceipt
    stopping: bool
    publishable: bool
    pending_questions: tuple[str, ...] = ()
    attempt_count: int = 1
    current_case_id: str | None = None
    current_step: int | None = None
    total_steps: int | None = None
    has_log: bool = False


class RunCaseDetail(Record):
    case_id: str
    superseded_by: str | None
    title: str
    path: Literal["Happy", "Alternative", "Sad", "Sad(Edge)"]
    primary_platform: CasePlatform
    platforms: tuple[CasePlatform, ...]
    targets: tuple[tuple[CasePlatform, str | None], ...]
    ac_refs: tuple[str, ...]
    preconditions: str
    test_data: str
    steps: tuple[Step, ...]
    expected: str
    capability_checks: tuple[str, ...]
    status: CaseStatus
    simulated: bool
    detail: str
    observations: tuple[Observation, ...]
    artifacts: tuple[Artifact, ...]


class RunDetailResponse(RunSummary):
    model_name: str
    revisions: tuple[Revision, ...]
    builds: dict[str, str]
    gaps: tuple[str, ...]
    criteria: tuple[AcceptanceCriterion, ...]
    cases: tuple[RunCaseDetail, ...]
    manual_checks: tuple[ManualCase | ManualCheck, ...]
    blocked_origins: tuple[str, ...] = ()


class AutoTestHistory(Record):
    runs: tuple[RunSummary, ...]
    poll: PollResult | None
    starting: bool


class AutoTestIssueHistory(AutoTestHistory):
    attempts: tuple[RunSummary, ...]
    active_run: RunSummary | None


def add_auto_test_routes(
    router: APIRouter,
    service: AutoTestService,
    check_origin: Callable[[Request], None],
) -> None:
    path = "/workspaces/{workspace_id}/auto-test"
    scheduler = AutoTestScheduler(service.registry.layout.root)
    children: set[UUID] = set()
    waits: set[asyncio.Task[int]] = set()

    def workspace_path(workspace_id: UUID) -> Path:
        registration = service.registry.find(workspace_id)
        if registration is None:
            raise WorkspaceNotFoundError("The Auto Test Workspace is not registered.")
        return registration.path

    @router.get(path + "/workflow", response_model=WorkflowResponse)
    def workflow(workspace_id: UUID) -> WorkflowResponse:
        return WorkflowResponse.from_diagram(read_workflow(workspace_path(workspace_id)))

    @router.post(path + "/workflow/validate", status_code=204)
    def validate_diagram(request: Request, workspace_id: UUID, payload: WorkflowSource) -> Response:
        check_origin(request)
        workspace_path(workspace_id)
        validate_workflow(payload.source)
        return Response(status_code=204)

    @router.put(path + "/workflow", response_model=WorkflowResponse)
    async def update_workflow(
        request: Request, workspace_id: UUID, payload: WorkflowUpdate
    ) -> WorkflowResponse:
        check_origin(request)
        saved = save_workflow(workspace_path(workspace_id), payload.source, payload.revision)
        return WorkflowResponse.from_diagram(saved)

    @router.delete(path + "/workflow", response_model=WorkflowResponse)
    async def delete_workflow(
        request: Request,
        workspace_id: UUID,
        revision: Annotated[str, Query(pattern=r"^[a-f0-9]{64}$")],
    ) -> WorkflowResponse:
        check_origin(request)
        return WorkflowResponse.from_diagram(reset_workflow(workspace_path(workspace_id), revision))

    def controls(
        settings: AutoTestSettings, workspace_id: UUID, workspace: Path
    ) -> PlatformControls:
        stored = service.settings_store.load_test_platforms(workspace_id)
        profiles = stored.platforms if stored.platforms is not None else platform_profiles(settings)
        previews: dict[str, dict[str, str]] = {}
        fingerprint = hashlib.sha256()
        for profile in profiles:
            fingerprint.update(profile.model_dump_json().encode())
            for env in profile.environments:
                if env.fetch_url:
                    url = env.fetch_url.get_secret_value()
                    fingerprint.update(url.encode())
                    previews.setdefault(profile.name, {})[env.name] = _fetch_url_preview(url)
        return PlatformControls(
            registered_repositories=tuple(
                repo.name for repo in Sources(workspace, "settings").registered()
            ),
            platforms_version=fingerprint.hexdigest(),
            fetch_url_previews=previews,
            enabled=settings.enabled,
            schedule_expression=settings.schedule_expression,
            jira_site=settings.jira_site,
            jira_project=settings.jira_project,
            trigger_jql=settings.trigger_jql,
            qa_status=settings.qa_status,
            blocked_status=settings.blocked_status,
            done_status=settings.done_status,
            platforms=profiles,
        )

    def save_controls(
        workspace: Path,
        current: WorkspaceSettings,
        effective: AutoTestSettings,
        platform_update: AutoTestPlatformSettings | None,
    ) -> None:
        store = service.settings_store
        workspace_id = current.workspace_id
        profile_changed = effective != current.auto_test
        snapshot = store.raw_snapshot(workspace_id) if profile_changed else None
        previous_platforms = (
            store.load_test_platforms(workspace_id) if platform_update is not None else None
        )
        platforms_saved = False
        try:
            if profile_changed:
                store.save(replace(current, auto_test=effective))
            if platform_update is not None:
                store.save_test_platforms(workspace_id, platform_update)
                platforms_saved = True
            if (
                current.auto_test.enabled != effective.enabled
                or current.auto_test.schedule_expression != effective.schedule_expression
            ):
                scheduler.apply(workspace_id, workspace, effective)
        except LumonError:
            try:
                if profile_changed:
                    store.restore_raw(workspace_id, snapshot)
            finally:
                if platforms_saved and previous_platforms is not None:
                    store.save_test_platforms(workspace_id, previous_platforms)
            raise

    @router.get(path + "/settings", response_model=PlatformControls)
    def settings(workspace_id: UUID, response: Response) -> PlatformControls:
        registration = service.registry.find(workspace_id)
        if registration is None:
            raise WorkspaceNotFoundError("The Auto Test Workspace is not registered.")
        response.headers["Cache-Control"] = "no-store"
        return controls(
            service.settings_store.load(workspace_id).auto_test, workspace_id, registration.path
        )

    @router.get(path + "/jira-columns")
    async def columns(workspace_id: UUID, response: Response) -> tuple[JiraColumn, ...]:
        workspace_path(workspace_id)
        response.headers["Cache-Control"] = "no-store"
        saved = service.settings_store.load(workspace_id).auto_test
        return await jira_columns(saved.jira_site, saved.jira_project)

    @router.put(path + "/settings", response_model=PlatformControls)
    async def update_settings(
        request: Request, response: Response, workspace_id: UUID
    ) -> PlatformControls:
        check_origin(request)
        try:
            payload = AutoTestSettings.model_validate_json(await request.body())
        except ValidationError as exc:
            raise HTTPException(422, "Invalid Auto Test settings.") from exc
        registration = service.registry.find(workspace_id)
        if registration is None:
            raise WorkspaceNotFoundError("The Auto Test Workspace is not registered.")
        current = service.settings_store.load(workspace_id)
        changes = {
            field: getattr(payload, field)
            for field in payload.model_fields_set
            if field != "platforms"
        }
        effective = current.auto_test.model_copy(update=changes)
        if current.jira is not None and (
            effective.jira_site != current.jira.site
            or effective.jira_project != current.jira.project
        ):
            raise InvalidInputError("Change the shared Jira site and project in the Jira panel.")
        validate_auto_test_settings(effective)
        check_jira = effective.enabled and any(
            getattr(current.auto_test, field) != getattr(effective, field)
            for field in ("enabled", "jira_site", "jira_project", "trigger_jql")
        )
        check_columns = (
            effective.qa_status != current.auto_test.qa_status
            or effective.blocked_status != current.auto_test.blocked_status
            or effective.done_status != current.auto_test.done_status
            or (effective.enabled and not current.auto_test.enabled)
        )
        if check_columns:
            options = await jira_columns(effective.jira_site, effective.jira_project)
            for field in ("qa_status", "blocked_status", "done_status"):
                target = getattr(effective, field)
                unchanged = target == getattr(current.auto_test, field)
                if not any(
                    target == option.status
                    or (unchanged and jira_status_matches(option.status, target))
                    for option in options
                ):
                    raise InvalidInputError("Select a current Jira board column for each status.")
        if check_jira:
            await service.jira(effective.jira_site).candidate(effective, frozenset())
        with service.settings_store.locked(workspace_id):
            latest = service.settings_store.load(workspace_id)
            if latest.auto_test != current.auto_test or latest.jira != current.jira:
                raise PreflightError("Auto Test settings changed. Reload before saving again.")
            current = latest
            platform_update = None
            if "platforms" in payload.model_fields_set:
                before = controls(current.auto_test, workspace_id, registration.path)
                expected = request.headers.get("If-Match")
                if expected and expected != f'"{before.platforms_version}"':
                    raise PreflightError("Platform settings changed. Reload before saving.")
                if any(
                    profile.repository not in before.registered_repositories
                    for profile in (payload.platforms or ())
                ):
                    raise InvalidInputError("Select a registered Workspace repository.")
                platform_update = service.settings_store.prepare_test_platforms_update(
                    workspace_id, payload.platforms
                )
            save_controls(registration.path, current, effective, platform_update)
            response.headers["Cache-Control"] = "no-store"
            return controls(effective, workspace_id, registration.path)

    @router.get(path + "/preflight", response_model=PreflightReport)
    async def preflight(workspace_id: UUID, response: Response) -> PreflightReport:
        response.headers["Cache-Control"] = "no-store"
        return await service.preflight(workspace_id)

    @router.get(path + "/runs")
    def history(
        workspace_id: UUID, group_by_issue: bool = False, issue_run_id: UUID | None = None
    ) -> AutoTestIssueHistory | AutoTestHistory:
        store = service.store(workspace_id)
        runs = service.history(workspace_id)
        poll = store.latest_poll()
        starting = workspace_id in children
        latest = {(r.jira_site, r.issue_key): r.run_id for r in reversed(runs)}

        def summary(run: TestRun, count: int = 1) -> RunSummary:
            return _summary(
                run,
                store.stopping(run.run_id),
                attempt_count=count,
                latest=latest[run.jira_site, run.issue_key] == run.run_id,
            )

        if not group_by_issue:
            return AutoTestHistory(
                runs=tuple(summary(run) for run in runs[:30]),
                poll=poll,
                starting=starting,
            )
        recent, attempts = _issue_history(runs, issue_run_id)
        active = next((run for run in runs if run.status == "running"), None)
        return AutoTestIssueHistory(
            runs=tuple(summary(run, count) for run, count in recent[:30]),
            attempts=tuple(summary(run) for run in attempts),
            active_run=(
                _summary(active, store.stopping(active.run_id)) if active is not None else None
            ),
            poll=poll,
            starting=starting,
        )

    @router.get(path + "/runs/{run_id}", response_model=RunDetailResponse)
    def run_detail(workspace_id: UUID, run_id: UUID) -> RunDetailResponse:
        store = service.store(workspace_id)
        run = store.load(run_id)
        if run.workspace_id != workspace_id:
            raise PreflightError("This Auto Test run belongs to a different Workspace.")
        # Legacy receipts can contain unbound inputs. Do not rewrite archived evidence.
        report = run.report
        cases: list[RunCaseDetail] = []
        if report is not None:
            results = {result.case_id: result for result in run.results}
            for index, case in enumerate(report.cases, 1):
                case_id = f"TC-{index:03d}"
                result = results.get(
                    case_id, CaseResult(case_id=case_id, status="not_run", detail="")
                )
                simulated = result.simulated
                if simulated is None:
                    # Older receipts recorded mock verdicts only in the runner's message.
                    simulated = (
                        result.status == "review" and "Simulated data · UI only." in result.detail
                    )
                cases.append(
                    RunCaseDetail(
                        case_id=case_id,
                        title=report_text(case.title),
                        path=case.path,
                        primary_platform=case.primary_platform,
                        platforms=case.platforms,
                        targets=case.targets(),
                        ac_refs=case.ac_refs,
                        preconditions=report_text(case.preconditions),
                        test_data=report_text(case.test_data),
                        steps=tuple(
                            step.model_copy(update={"action": report_text(step.action)})
                            for step in case.steps
                        ),
                        expected=report_text(case.expected),
                        capability_checks=tuple(map(report_text, case.capability_checks)),
                        status=result.status,
                        superseded_by=result.superseded_by,
                        simulated=simulated,
                        detail=report_text(result.detail),
                        observations=tuple(
                            item.model_copy(
                                update={
                                    "expected": report_text(item.expected),
                                    "actual": report_text(item.actual),
                                }
                            )
                            for item in result.observations
                        ),
                        artifacts=() if run.evidence_expired else result.artifacts,
                    )
                )
        return RunDetailResponse(
            **_summary(
                run.model_copy(update={"has_log": store.log(run_id).exists()}),
                store.stopping(run_id),
                latest=not run.waiting_for_reply
                or not any(
                    r.issue_key == run.issue_key
                    and r.jira_site == run.jira_site
                    and r.started_at > run.started_at
                    for r in store.list()
                ),
            ).model_dump(),
            model_name=run.model_name,
            revisions=run.revisions,
            builds=run.builds,
            gaps=tuple(map(report_text, report.gaps)) if report else (),
            criteria=tuple(
                ac.model_copy(
                    update={
                        "quote": report_text(ac.quote),
                        "gap": report_text(ac.gap) if ac.gap else None,
                    }
                )
                for ac in report.criteria
            )
            if report
            else (),
            cases=tuple(cases),
            manual_checks=report.manual_checks if report else (),
            blocked_origins=run.blocked_origins,
        )

    @router.get(path + "/runs/{run_id}/log")
    def run_log(workspace_id: UUID, run_id: UUID) -> PlainTextResponse:
        store = service.store(workspace_id)
        if store.load(run_id).workspace_id != workspace_id:
            raise PreflightError("This Auto Test run belongs to a different Workspace.")
        redact = TestRedactor.from_settings(service.effective_settings(workspace_id), os.environ)
        return PlainTextResponse(
            store.log(run_id, redact).read(),
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @router.post(path + "/runs", status_code=202)
    async def launch(
        request: Request, workspace_id: UUID, payload: AutoTestLaunch
    ) -> dict[str, bool]:
        check_origin(request)
        store = service.store(workspace_id)
        if workspace_id in children:
            raise PreflightError("An Auto Test process is already running for this Workspace.")
        if payload.retest is not None:
            if payload.issue_key is not None:
                raise InvalidInputError("Select either a retest or a pilot issue.")
            store.load(payload.retest)
        if payload.issue_key is not None:
            settings = service.settings_store.load(workspace_id).auto_test
            if (
                not settings.jira_site
                or payload.issue_key.rsplit("-", 1)[0] != settings.jira_project
            ):
                raise InvalidInputError("Select an issue in the configured Auto Test Jira project.")
        args = (
            sys.executable,
            "-m",
            "lumon",
            "auto-test",
            "poll",
            "--workspace-id",
            str(workspace_id),
            "--manual",
            "--json",
        )
        if payload.retest is not None:
            args = (*args, "--retest", str(payload.retest))
        if payload.issue_key is not None:
            args = (*args, "--issue-key", payload.issue_key)
        children.add(workspace_id)
        try:
            process = await asyncio.create_subprocess_exec(
                *args,
                env=dict(os.environ, LUMON_HOME=str(service.registry.layout.root)),
                start_new_session=True,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError as exc:
            children.discard(workspace_id)
            raise PreflightError("Could not start the local Auto Test worker.") from exc
        except asyncio.CancelledError:
            children.discard(workspace_id)
            raise
        task = asyncio.create_task(process.wait())
        waits.add(task)

        def retire(done: asyncio.Task[int]) -> None:
            children.discard(workspace_id)
            waits.discard(done)

        task.add_done_callback(retire)
        return {"accepted": True}

    @router.post(path + "/runs/{run_id}/stop", status_code=202)
    def stop(request: Request, workspace_id: UUID, run_id: UUID) -> dict[str, bool]:
        check_origin(request)
        service.store(workspace_id).stop(run_id)
        return {"accepted": True}

    @router.post(path + "/runs/{run_id}/complete", status_code=204)
    async def complete_card(
        request: Request, workspace_id: UUID, run_id: UUID, payload: AutoTestCompletion
    ) -> Response:
        check_origin(request)
        if workspace_id in children:
            raise PreflightError("Wait for the active Auto Test worker before completing.")
        await service.complete_card(workspace_id, run_id, done_status=payload.done_status)
        return Response(status_code=204)

    @router.delete(path + "/runs/{run_id}", status_code=204)
    @router.post(path + "/runs/{run_id}/reset", status_code=204)
    async def reset_card(
        request: Request, workspace_id: UUID, run_id: UUID, payload: AutoTestHistorySelection
    ) -> Response:
        check_origin(request)
        if workspace_id in children:
            raise PreflightError(
                "Wait for the active Auto Test worker before changing test history."
            )
        await asyncio.to_thread(
            service.reset_card,
            workspace_id,
            run_id,
            payload.attempt_ids,
            permanent=request.method == "DELETE",
        )
        return Response(status_code=204)

    @router.post(path + "/runs/{run_id}/publish")
    async def publish(request: Request, workspace_id: UUID, run_id: UUID) -> JiraReceipt:
        check_origin(request)
        run = await service.retry_publication(workspace_id, run_id)
        return run.jira

    evidence = path + "/runs/{run_id}/artifacts/{filename}"

    @router.get(evidence)
    def artifact(
        workspace_id: UUID, run_id: UUID, filename: str, inline: bool = False
    ) -> FileResponse:
        file, location = service.store(workspace_id).artifact(run_id, filename)
        if file.kind == "workbook":
            media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        elif file.kind == "screenshot":
            media = "image/png"
        elif file.kind == "record":
            media = "application/json; charset=utf-8"
        else:
            media = "video/webm" if location.suffix == ".webm" else "video/mp4"
        return FileResponse(
            location,
            filename=file.filename,
            media_type=media,
            content_disposition_type="inline"
            if inline and file.kind != "workbook"
            else "attachment",
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    @router.get(evidence + "/preview")
    def preview(
        workspace_id: UUID, run_id: UUID, filename: str, response: Response
    ) -> tuple[WorkbookSheet, ...]:
        file, location = service.store(workspace_id).artifact(run_id, filename)
        if file.kind != "workbook":
            raise PreflightError("The evidence file is not an Auto Test workbook.")
        response.headers["Cache-Control"] = "no-store"
        return read_workbook_preview(location)


def _issue_history(
    runs: tuple[TestRun, ...], selected_run_id: UUID | None
) -> tuple[list[tuple[TestRun, int]], list[TestRun]]:
    groups: dict[tuple[str, str], list[TestRun]] = {}
    selected: list[TestRun] = []
    for run in runs:
        attempts = groups.setdefault((run.jira_site.casefold(), run.issue_key), [])
        attempts.append(run)
        if run.run_id == selected_run_id:
            selected = attempts
    return [(attempts[0], len(attempts)) for attempts in groups.values()], selected


def _summary(
    run: TestRun, stopping: bool, *, attempt_count: int = 1, latest: bool = True
) -> RunSummary:
    counts: dict[CaseStatus, int] = {}
    for result in run.primary_results:
        counts[result.status] = counts.get(result.status, 0) + 1
    return RunSummary(
        run_id=run.run_id,
        pilot=run.pilot,
        issue_key=run.issue_key,
        issue_title=run.issue_title,
        jira_site=run.jira_site,
        started_at=run.started_at,
        finished_at=run.finished_at,
        status=run.status,
        phase=run.phase,
        stage_timings=run.stage_timings,
        detail=report_text(run.detail),
        counts=counts,
        manual_count=len(run.report.manual_checks) if run.report else 0,
        artifacts=() if run.evidence_expired else run.artifacts,
        jira=run.jira,
        stopping=stopping,
        publishable=not run.evidence_expired
        and run.status in {"completed", "blocked"}
        and not run.awaiting_legacy_clarification,
        pending_questions=run.inquiry.questions
        if latest and run.waiting_for_reply and run.inquiry
        else (),
        attempt_count=attempt_count,
        current_case_id=run.current_case_id,
        current_step=run.current_step,
        total_steps=run.total_steps,
        has_log=run.has_log,
    )
