"""One model thread per story. Tool handles are valid only for the current task."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, Generator, Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from pydantic import Field, Json, ValidationError

from lumon.auto_test.build_recovery import BuildAction
from lumon.auto_test.codex_runner import (
    AutoTestTool,
    CodexTestRunner,
    CodexTestSession,
    ComputerUseRecovery,
)
from lumon.auto_test.config import Platform
from lumon.auto_test.diagnostics import TestRedactor, redact_diagnostic, report_text
from lumon.auto_test.execution import ExecutionTurn
from lumon.auto_test.model import (
    Case,
    CaseResult,
    DataOption,
    PlatformTarget,
    Record,
    StorySummary,
    TestRun,
    Text,
    case_schema,
)
from lumon.auto_test.prompts import render_prompt
from lumon.auto_test.workflow import read_workflow, validate_workflow
from lumon.errors import LumonError, PreflightError
from lumon.tools.codex_rpc import CodexRpcError


class _Action(Record):
    tool: str
    arguments_json: Json[dict[str, object]]


class _Alternatives(Record):
    options: tuple[DataOption, ...] = Field(max_length=3)


class _BuildAdvice(Record):
    action: BuildAction


class _Resolution(Record):
    gap_number: int = Field(ge=1, le=180)
    basis: Literal["executed", "verified"]
    case_ids: tuple[str, ...] = Field(min_length=1, max_length=80)

    def supported(self, receipts: Mapping[str, CaseResult]) -> bool:
        for case_id in self.case_ids:
            result = receipts.get(case_id)
            if not result or not result.observations or result.status in ("blocked", "not_run"):
                return False
            if self.basis == "verified" and result.status != "passed":
                return False
        return True


class _Review(Record):
    gaps: tuple[Text, ...] = Field(max_length=40)
    resolved: tuple[_Resolution, ...] = Field(default=(), max_length=180)
    follow_up: Text | None = None
    summary: StorySummary | None = None
    questions: tuple[Text, ...] = Field(default=(), max_length=3)


class _FollowUp(Record):
    case: Case | None


@dataclass(frozen=True, slots=True)
class CoverageReview:
    gaps: tuple[str, ...]
    follow_up: str | None
    summary: StorySummary | None = None
    questions: tuple[str, ...] = ()


def _actions(
    tools: tuple[AutoTestTool, ...], recovery: ComputerUseRecovery | None = None
) -> AutoTestTool:
    allowed = {tool.name: tool for tool in tools}
    calls: dict[str, int] = {}

    async def dispatch(raw: object) -> dict[str, str]:
        try:
            request = _Action.model_validate(raw)
        except ValidationError:
            return {"type": "inputText", "text": render_prompt("tools.bad_arguments")}
        tool = allowed.get(request.tool)
        if tool is None:
            return {"type": "inputText", "text": render_prompt("tools.unavailable")}
        if recovery and (reason := recovery.restriction(tool.name)):
            return {"type": "inputText", "text": reason}
        count = calls.get(tool.name, 0)
        if tool.max_calls is not None and count >= tool.max_calls:
            raise PreflightError("Codex exceeded the Auto Test tool call limit.")
        calls[tool.name] = count + 1
        return await tool.handle(request.arguments_json)

    return AutoTestTool(
        "qa_action",
        render_prompt("tools.qa_action"),
        _Action.model_json_schema(),
        dispatch,
        None,
    )


class StoryAgent:
    def __init__(self, folder: Path, workflow: str, redact: TestRedactor) -> None:
        self.thread: CodexTestSession | None = None
        self.folder = folder
        self.instructions = render_prompt(
            "story.instructions", rules=render_prompt("story.rules"), task="", workflow=workflow
        )
        self.redact = redact
        self.source: AutoTestTool | None = None
        self.execution: ExecutionTurn | None = None

    @asynccontextmanager
    async def execute(self) -> AsyncGenerator[None]:
        """Keep all work after planning on one turn, even if the first task is a lookup."""
        execution = ExecutionTurn()
        self.execution = execution
        try:
            yield
            execution.require_active()
            if execution.turn_id:
                assert self.thread
                await self.thread.finish_execution(execution)
        finally:
            self.execution = None
            if execution.turn_id and not execution.failed:
                assert self.thread and self.thread.thread_id
                if not self.thread.turn_completed:
                    await self.thread.interrupt(self.thread.thread_id, execution.turn_id)

    @contextmanager
    def cleanup_scope(self) -> Generator[None]:
        # Only cleanup of a possible write may start a new turn after interruption.
        execution = self.execution
        if execution and execution.failed:
            self.execution = None
        try:
            yield
        finally:
            self.execution = execution

    async def turn(
        self,
        scope: CodexTestSession,
        prompt: str,
        tool: AutoTestTool | None,
        schema: dict[str, object],
        instructions: str,
        timeout: float | None,
    ) -> str:
        if self.thread is None:
            self.thread = CodexTestSession(scope.cli, self.folder, shell=True)
        if tool and tool.name == "source_context":
            self.source = tool
        try:
            tools = await scope.scoped_tools()
        except (PreflightError, CodexRpcError, OSError, TimeoutError):
            # MCP discovery may find servers with no eligible tools. A comparison
            # can still use CLI evidence. Never substitute a named MCP lookup.
            if not tool or tool.name != "capability_context" or not scope.allowed_mcp_servers:
                raise
            tools = ()
            instructions = render_prompt("story.no_mcp", instructions=instructions)
        if tool:
            tools = (tool, *tools)
        catalog = [
            {"name": entry.name, "description": entry.description, "arguments": entry.input_schema}
            for entry in tools
        ]
        specs = json.dumps(catalog, ensure_ascii=False, separators=(",", ":"))
        task = render_prompt("story.turn", instructions=instructions, tools=specs, prompt=prompt)
        reply = await self.thread.turn(
            task,
            _actions(tools, scope.recovery),
            schema,
            instructions=self.instructions,
            execution=self.execution,
            timeout=timeout,
        )
        scope.commands = self.thread.commands
        return reply

    async def reconsider(
        self,
        case: Case,
        reasons: list[str],
        *,
        correcting: bool,
    ) -> tuple[DataOption, ...]:
        assert case.preparation is not None
        context = {
            "case": case.title,
            "requirement": case.preparation.requirement,
            "expected": case.expected,
            "targets": case.targets(),
            "attempts": reasons,
            "backend_required": case.requires_backend,
        }
        reply = await self._reflect(
            render_prompt("data.reconsider"),
            context,
            case_schema(_Alternatives, case.platforms),
        )
        options = _Alternatives.model_validate_json(reply).options
        routes: list[DataOption] = []
        for option in dict.fromkeys(options):
            if option.kind == "fixture" or (not correcting and option in case.preparation.options):
                continue
            if case.requires_backend and option.kind == "mock":
                continue
            if self.redact(option.model_dump_json()) != option.model_dump_json():
                continue
            routes.append(option)
        return tuple(routes)

    async def advise_build(
        self, label: str, diagnostics: str, tried: tuple[BuildAction, ...]
    ) -> BuildAction:
        if self.thread is None:
            return "stop"
        try:
            reply = await self._reflect(
                render_prompt("story.build_recovery"),
                {"step": label, "diagnostics": diagnostics, "already_tried": tried},
                _BuildAdvice.model_json_schema(),
            )
            return _BuildAdvice.model_validate_json(reply).action
        except (LumonError, CodexRpcError, TimeoutError, ValidationError, OSError):
            # Keep the original build failure if diagnosis is unavailable.
            return "stop"

    async def review(
        self,
        run: TestRun,
        *,
        planning_gaps: tuple[str, ...],
        remaining: int,
        unavailable: tuple[PlatformTarget, ...] = (),
    ) -> CoverageReview:
        assert run.plan is not None
        gaps = run.plan.gaps
        receipts = {item.case_id: item for item in run.primary_results}
        covered = {ref for case in run.plan.cases for ref in case.ac_refs}
        protected = {
            f"{ac.id} · {ac.gap or ac.quote}"[:1200]
            for ac in run.plan.automatic_criteria
            if ac.id not in covered or ac.gap
        }
        protected.update(ac.gap for ac in run.plan.automatic_criteria if ac.gap)
        candidates = {
            i: gap for i, gap in enumerate(gaps, 1) if gap in planning_gaps and gap not in protected
        }
        context = {
            "criteria": [item.model_dump() for item in run.plan.automatic_criteria],
            "issue": run.issue_title,
            "planning_gaps": candidates,
            "remaining_follow_ups": remaining,
            "unavailable_build_targets": unavailable,
            "retained_gaps": [gap for i, gap in enumerate(gaps, 1) if i not in candidates],
            "cases": [
                {
                    "id": result.case_id,
                    "title": case.title,
                    "criteria": case.ac_refs,
                    "targets": case.targets(),
                    "backend_repositories": case.backend_repositories,
                    "expected": case.expected,
                    "status": result.status,
                    "simulated": result.simulated,
                    "media": sorted({file.kind for file in result.artifacts}),
                    "evidence": result.detail[:2400],
                    "observations": [
                        {
                            "platform": item.platform,
                            "matched": item.matched,
                            "actual": item.actual[:250],
                        }
                        for item in result.observations
                    ],
                }
                for case, result in zip(run.plan.cases, run.results, strict=True)
                if not result.superseded_by
            ],
        }
        reply = await self._reflect(
            render_prompt("story.review"),
            context,
            _Review.model_json_schema(),
        )
        review = _Review.model_validate_json(reply)
        closed = {
            item.gap_number
            for item in review.resolved
            if item.gap_number in candidates and item.supported(receipts)
        }
        retained = [gap for i, gap in enumerate(gaps, 1) if i not in closed]
        retained.extend(
            report_text(redact_diagnostic(gap, self.redact))[:1200] for gap in review.gaps
        )
        goal = redact_diagnostic(review.follow_up, self.redact)[:1200] if review.follow_up else None
        summary = review.summary
        if summary:
            summary = summary.model_copy(
                update={
                    field: report_text(redact_diagnostic(text, self.redact))[:limit]
                    for field, text, limit in (
                        ("finding", summary.finding, 280),
                        ("mock", summary.mock, 180),
                        ("next_step", summary.next_step, 180),
                    )
                    if text
                }
            )
        questions = (
            report_text(redact_diagnostic(q, self.redact)).strip()[:400] for q in review.questions
        )
        return CoverageReview(
            tuple(dict.fromkeys(retained))[:180],
            goal,
            summary,
            tuple(dict.fromkeys(q for q in questions if q)),
        )

    async def plan_follow_up(self, run: TestRun, goal: str, *, correction: str = "") -> Case | None:
        assert run.plan is not None
        platforms: set[Platform] = {p for case in run.plan.cases for p in case.platforms}
        reply = await self._reflect(
            render_prompt("story.follow_up"),
            {
                "gap": goal,
                "criteria": {ac.id: ac.quote for ac in run.plan.automatic_criteria},
                "allowed_scopes": [
                    {
                        "targets": original.targets(),
                        "web_login_account": original.web_login_account,
                        "ios_login_account": original.ios_login_account,
                        "android_login_account": original.android_login_account,
                    }
                    for original in run.plan.cases
                ],
                "validation_error": correction,
            },
            case_schema(_FollowUp, platforms),
        )
        return _FollowUp.model_validate_json(reply).case

    async def _reflect(
        self, task: str, context: Mapping[str, object], schema: dict[str, object]
    ) -> str:
        assert self.thread is not None
        tools = (self.source,) if self.source else ()
        payload = self.redact(json.dumps(context, ensure_ascii=False, separators=(",", ":")))
        source = ""
        if self.source:
            schema_json = json.dumps(self.source.input_schema, separators=(",", ":"))
            source = render_prompt("story.source_tool", schema=schema_json)
        prompt = render_prompt("story.reflection", task=task, context=payload, source=source)
        try:
            return await self.thread.turn(
                prompt,
                _actions(tools),
                schema,
                instructions=self.instructions,
                execution=self.execution,
                timeout=180,
            )
        except ValidationError:
            raise PreflightError("Invalid Auto Test review.") from None


@asynccontextmanager
async def story_session(
    runner: CodexTestRunner, workspace: Path, redact: TestRedactor
) -> AsyncGenerator[StoryAgent]:
    with TemporaryDirectory(prefix="lumon-story-") as folder:
        workflow = redact(validate_workflow(read_workflow(workspace).source))
        agent = StoryAgent(Path(folder).resolve(), workflow, redact)
        runner.story = agent
        try:
            yield agent
        finally:
            runner.story = None
            if agent.thread is not None:
                await agent.thread.close()
