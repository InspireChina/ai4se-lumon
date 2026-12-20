"""Generate acceptance cases using Jira evidence and the pinned source tree."""

from __future__ import annotations

import asyncio
import os
import re
from dataclasses import replace
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, ValidationError, model_validator

from lumon.auto_test.codex_runner import AutoTestTool, CodexTestRunner
from lumon.auto_test.config import (
    AUTO_TEST_TIMEOUT_SECONDS,
    AutoTestSettings,
    Platform,
    TestEnvironment,
)
from lumon.auto_test.diagnostics import Redact, TestRedactor, redact_diagnostic
from lumon.auto_test.fixtures import available_fixtures
from lumon.auto_test.jira import JiraIssue
from lumon.auto_test.model import (
    Case,
    CasePlan,
    LookupData,
    MockData,
    Record,
    case_schema,
)
from lumon.auto_test.platforms import (
    planner_platform_context,
    platform_profiles,
)
from lumon.auto_test.prompts import render_context, render_prompt
from lumon.auto_test.sources import SourceAction, Sources
from lumon.auto_test.story import StoryAgent
from lumon.auto_test.targets import (
    IosChoice,
    IosEnvironmentChoice,
    MobileEnvironmentChoice,
    WebChoice,
)
from lumon.auto_test.workflow import read_workflow, validate_workflow
from lumon.capabilities.catalog import CapabilityCatalog, CapabilityValidationError
from lumon.capabilities.model import CapabilityDefinition
from lumon.errors import LumonError, PreflightError

_GUIDES = {topic: render_prompt(f"guides.{topic}") for topic in ("web", "ios", "android", "mock")}


class SourceRequest(Record):
    repository: str = ""
    action: SourceAction | Literal["capability", "guide"]
    query: str = Field(max_length=350)


class PlannedTest(Record):
    plan: CasePlan
    web: WebChoice | None = None
    ios: IosChoice | IosEnvironmentChoice | None = None
    android: MobileEnvironmentChoice | None = None
    android_targets: tuple[MobileEnvironmentChoice, ...] = Field(default=(), max_length=64)
    web_targets: tuple[WebChoice, ...] = Field(default=(), max_length=64)
    ios_targets: tuple[IosChoice | IosEnvironmentChoice, ...] = Field(default=(), max_length=64)

    @model_validator(mode="after")
    def distinct_targets(self) -> Self:
        for platform, choices in (
            ("Web", self.web_targets),
            ("iOS", self.ios_targets),
            ("Android", self.android_targets),
        ):
            names = {choice.target for choice in choices}
            if None in names or len(names) != len(choices):
                raise ValueError(f"Each {platform} target needs a distinct platform name.")
        return self


class PlanValidationError(PreflightError):
    """A draft can be corrected without widening access or executing a case."""


class CasePlanner:
    def __init__(self, codex: CodexTestRunner, *, fixture_root: Path | None = None) -> None:
        self.codex = codex
        self.fixture_root = fixture_root

    async def generate(
        self, workspace: Path, settings: AutoTestSettings, issue: JiraIssue, sources: Sources
    ) -> PlannedTest:
        redact = TestRedactor.from_settings(settings, os.environ)
        issue = replace(
            issue,
            evidence=redact(issue.evidence),
            references=tuple(map(redact, issue.references)),
            unread_attachments=tuple(map(redact, issue.unread_attachments)),
        )
        platforms: set[Platform] = {profile.platform for profile in settings.platforms or ()}
        if settings.ios:
            platforms.add("ios")
        if settings.web:
            platforms.add("web")
        schema = case_schema(PlannedTest, platforms)
        instructions = render_prompt(
            "planning.plan",
            answers=render_prompt("planning.answers") if issue.answers else "",
            simulator=render_prompt("planning.simulator") if "ios" in platforms else "",
        )
        if not isinstance(getattr(self.codex, "story", None), StoryAgent):
            instructions = render_prompt(
                "story.instructions",
                rules=render_prompt("story.rules"),
                task=instructions,
                workflow=redact(validate_workflow(read_workflow(workspace).source)),
            )
        catalog = CapabilityCatalog(workspace)
        capabilities = catalog.discover().enabled
        try:
            mcp_servers = await self.codex.available_mcp_servers(workspace)
        except LumonError:
            mcp_servers = ()
        prompt = render_context(
            "planning.evidence",
            issue_key=redact(issue.key),
            jira_evidence=issue.evidence,
            verified_jira_answers=[
                {"question": redact(item.question), "answer": redact(item.quote)}
                for item in issue.answers
            ],
            jira_reference_text=issue.references,
            unread_jira_attachments=issue.unread_attachments,
            registered_repositories=[
                {
                    "name": redact(record.name),
                    "branch": redact(record.branch),
                    "targets": [
                        redact(p.name)
                        for p in platform_profiles(settings)
                        if p.repository == record.name
                    ],
                    "mcp_server": redact(record.mcp_server)
                    if record.mcp_server in mcp_servers and record.mcp_server
                    else None,
                }
                for record in sources.registered()
            ],
            configured_platforms=planner_platform_context(
                settings, redact=redact, include_usernames=False
            ),
            configured_web_environment=_configured_web_environment(settings),
            configured_ios_repository=(
                redact(settings.ios.repository) if settings.ios is not None else None
            ),
            workspace_capabilities=_capability_briefs(capabilities, redact),
            available_mcp_servers=[redact(name) for name in mcp_servers],
            qa_fixtures=available_fixtures(self.fixture_root),
        )

        async def read_source(arguments: object) -> dict[str, str]:
            request = SourceRequest.model_validate(arguments)
            if request.action == "guide":
                context = _GUIDES.get(request.query, render_prompt("tools.unknown_guide"))
            elif request.action == "capability":
                context = read_enabled_capability(catalog, capabilities, request.query, redact) or (
                    render_prompt("tools.no_capability")
                )
            else:
                context = redact(
                    await sources.context(
                        request.repository, request.action, request.query, issue_key=issue.key
                    )
                )
            return {"type": "inputText", "text": context}

        tool = AutoTestTool(
            name="source_context",
            description=render_prompt("tools.source_context", topics=", ".join(_GUIDES)),
            input_schema=SourceRequest.model_json_schema(),
            handle=read_source,
            max_calls=None,
        )
        async with asyncio.timeout(AUTO_TEST_TIMEOUT_SECONDS):
            planned = await self._draft(prompt, tool, instructions, schema)
            try:
                plan = validate_plan(planned.plan, issue)
                _review_preparation(plan)
            except PreflightError as exc:
                correction = render_prompt("planning.correct", error=redact(str(exc)))
                if isinstance(getattr(self.codex, "story", None), StoryAgent):
                    # Both the initial evidence and the failed draft are already in this thread.
                    prompt = correction
                    instructions = ""
                else:
                    draft = redact(planned.model_dump_json())
                    prompt = render_prompt(
                        "planning.retry", original=prompt, correction=correction, draft=draft
                    )
                planned = await self._draft(prompt, tool, instructions, schema)
                plan = validate_plan(planned.plan, issue)
                _review_preparation(plan)
        return planned.model_copy(update={"plan": redact_plan(plan, redact)})

    async def _draft(
        self, prompt: str, tool: AutoTestTool, instructions: str, schema: dict[str, object]
    ) -> PlannedTest:
        reply = await self.codex.turn(
            prompt,
            tool,
            schema,
            instructions=instructions,
            timeout=AUTO_TEST_TIMEOUT_SECONDS,
        )
        try:
            return PlannedTest.model_validate_json(reply)
        except ValidationError:
            raise PreflightError("Codex returned an invalid Auto Test case plan.") from None


def _review_preparation(plan: CasePlan) -> None:
    for case in plan.cases:
        if not case.preparation:
            continue
        if not case.preparation.options:
            raise PlanValidationError(
                f"{case.title}: no data route proposed. Check authorized real data sources."
            )
        if all(isinstance(item, MockData) for item in case.preparation.options):
            if not (case.preparation.fallback_reason or "").strip():
                raise PlanValidationError(
                    f"{case.title}: investigate real entry and QA routes, including CLI "
                    "Capabilities without MCP. Supply a real option or explain fallback_reason."
                )


def validate_follow_up(case: Case, plan: CasePlan) -> None:
    """Keep follow-ups within the original acceptance criteria, targets and roles."""
    if not set(case.ac_refs) <= {ac.id for ac in plan.automatic_criteria}:
        raise PlanValidationError("Link the follow-up to existing acceptance criteria.")
    if not any(_within_scope(case, original) for original in plan.cases):
        raise PlanValidationError("Follow-up must use existing targets and roles.")
    for original in plan.cases:
        if original.title.strip().casefold() == case.title.strip().casefold() or (
            original.steps == case.steps and original.test_data == case.test_data
        ):
            raise PlanValidationError("Follow-up duplicates an existing case.")
    _validate_case(case)
    _review_preparation(plan.model_copy(update={"cases": (case,)}))


def _within_scope(case: Case, original: Case) -> bool:
    if not set(case.targets()) <= set(original.targets()):
        return False
    return (
        case.web_login_account == original.web_login_account
        and case.ios_login_account == original.ios_login_account
        and case.android_login_account == original.android_login_account
    )


def _configured_web_environment(settings: AutoTestSettings) -> TestEnvironment | None:
    kinds: set[TestEnvironment] = {
        environment.kind
        for profile in settings.platforms or ()
        if profile.platform == "web"
        for environment in profile.environments
    }
    return next(iter(kinds)) if len(kinds) == 1 else None


def redact_plan(plan: CasePlan, redact: Redact) -> CasePlan:
    """Remove sensitive values from the plan's report text."""
    criteria = tuple(
        item.model_copy(
            update={
                "quote": redact(item.quote)[:1200],
                "gap": redact(item.gap) if item.gap else item.gap,
            }
        )
        for item in plan.criteria
    )
    return plan.model_copy(
        update={
            "criteria": criteria,
            "manual_checks": tuple(
                check.model_copy(
                    update={
                        "action": redact(check.action)[:300],
                        "expected": redact(check.expected)[:300],
                    }
                )
                for check in plan.manual_checks
            ),
            "cases": tuple(_redact_case(case, redact) for case in plan.cases),
            "gaps": tuple(redact(gap)[:1200] for gap in plan.gaps),
        }
    )


def _redact_case(case: Case, redact: Redact) -> Case:
    preparation = case.preparation
    if preparation is not None:
        options = tuple(
            option
            for option in preparation.options
            if not isinstance(option, MockData)
            or redact(option.model_dump_json()) == option.model_dump_json()
        )
        reason = preparation.fallback_reason
        preparation = preparation.model_copy(
            update={
                "requirement": redact(preparation.requirement)[:1200],
                "options": options,
                "fallback_reason": redact_diagnostic(reason, redact)[:1200] if reason else None,
            }
        )
    return case.model_copy(
        update={
            "title": redact(case.title)[:1200],
            "preconditions": redact(case.preconditions)[:1200],
            "test_data": redact(case.test_data)[:1200],
            "preparation": preparation,
            "expected": redact(case.expected)[:1200],
            "steps": tuple(
                step.model_copy(update={"action": redact(step.action)[:1200]})
                for step in case.steps
            ),
            "backend_repositories": tuple(map(redact, case.backend_repositories)),
            "reference_repositories": tuple(map(redact, case.reference_repositories)),
            "capability_checks": tuple(redact(check)[:1200] for check in case.capability_checks),
        }
    )


def _capability_briefs(
    capabilities: tuple[CapabilityDefinition, ...], redact: Redact
) -> list[dict[str, str]]:
    return [
        {
            "capability_id": redact(item.capability_id),
            "name": redact_diagnostic(item.name, redact)[:240],
            "brief": redact_diagnostic(item.brief, redact)[:1200],
        }
        for item in capabilities
    ]


def read_enabled_capability(
    catalog: CapabilityCatalog,
    capabilities: tuple[CapabilityDefinition, ...],
    capability_id: str,
    redact: Redact,
) -> str | None:
    if not any(item.capability_id == capability_id for item in capabilities):
        return None
    try:
        item = catalog.read(capability_id)
    except CapabilityValidationError:
        return None
    if not item.enabled:
        return None
    return redact_diagnostic(item.content, redact)[:12000]


def _validate_manual_checks(plan: CasePlan, requirements: set[str]) -> None:
    seen: set[tuple[str, str]] = set()
    for check in plan.manual_checks:
        if not set(check.ac_refs) <= requirements:
            raise PlanValidationError("Link manual checks to existing acceptance criteria.")
        instructions = (check.action.strip().casefold(), check.expected.strip().casefold())
        if not all(instructions) or any("{{fixture" in text for text in instructions):
            raise PlanValidationError("Give a concrete manual action and expected result.")
        if instructions in seen:
            raise PlanValidationError("List each manual check once.")
        seen.add(instructions)


def validate_plan(plan: CasePlan, issue: JiraIssue) -> CasePlan:
    requirements = {item.id: item for item in plan.criteria}
    sources = (issue.evidence, *issue.references, *(answer.quote for answer in issue.answers))
    evidence = tuple(_normalize_quote(source) for source in sources)
    if len(requirements) != len(plan.criteria):
        raise PlanValidationError("Each acceptance criterion needs a unique ID.")
    for item in plan.criteria:
        if not _has_quote(item.quote, evidence):
            raise PlanValidationError(
                f"{item.id} is unsupported by Jira evidence. Quote the source text exactly."
            )
    _validate_manual_checks(plan, set(requirements))
    titles: set[str] = set()
    covered: set[str] = set()
    for case in plan.cases:
        title = case.title.strip().casefold()
        if title in titles or not set(case.ac_refs) <= requirements.keys():
            raise PlanValidationError("The Auto Test plan contains duplicate or untraceable cases.")
        _validate_case(case)
        covered.update(case.ac_refs)
        titles.add(title)
    missing = (ac for ac in plan.automatic_criteria if ac.id not in covered)
    gaps = tuple(f"{ac.id} · {ac.gap or ac.quote}"[:1200] for ac in missing)
    if not plan.cases and not plan.manual_checks and not (plan.gaps or gaps):
        gaps = ("Jira does not provide enough evidence for an executable acceptance case.",)
    return plan.model_copy(
        update={"gaps": (*plan.gaps[:80], *gaps), "questions": (), "answers": ()}
    )


def _has_quote(quote: str, sources: tuple[str, ...]) -> bool:
    text = _normalize_quote(quote)
    return any(character.isalnum() for character in text) and any(
        text in source for source in sources
    )


_QUOTE_PUNCTUATION = str.maketrans("，。；：！？（）［］“”‘’．", ",.;:!?()[]\"\"''.")
_LIST_PREFIX = re.compile(r"(?m)^[ \t]*(?:[-*•][ \t]+|\(?[0-9０-９]+(?:[.)][ \t]+|、[ \t]*))")
_PUNCTUATION_SPACES = re.compile(r"(?<![\d\s])\s*([,.;:!?])\s*(?=[^\W\d_])")


def _normalize_quote(text: str) -> str:
    normalized = _LIST_PREFIX.sub("", text.translate(_QUOTE_PUNCTUATION))
    return _PUNCTUATION_SPACES.sub(r"\1", " ".join(normalized.split()))


def _validate_case(case: Case) -> None:
    if case.ios_preserve_data and "ios" not in case.platforms:
        raise PlanValidationError("Preserve app data only for real iOS cases.")
    if case.preparation:
        _validate_data_options(case)
    if case.preparation is None and "{{fixture}}" in case.model_dump_json():
        raise PlanValidationError("Provide preparation for the required {{fixture}} reference.")
    if (
        case.preparation
        and "{{fixture}}" not in case.test_data
        and not any("{{fixture}}" in step.action for step in case.steps)
    ):
        raise PlanValidationError("Use {{fixture}} in the steps or test data for this case.")
    if case.primary_platform not in case.platforms:
        raise PlanValidationError("An Auto Test case needs a step on its primary platform.")


def _validate_data_options(case: Case) -> None:
    assert case.preparation is not None
    for option in case.preparation.options:
        if isinstance(option, LookupData) and option.capability_id in case.capability_checks:
            raise PlanValidationError(
                "Use capability_id only in lookup. Give capability_checks a concrete outcome "
                "only if backend verification is required after UI actions."
            )
        if not isinstance(option, MockData):
            continue
        if len(case.targets()) != 1 or case.ios_preserve_data:
            raise PlanValidationError("Use a single fresh target for simulated data.")
        if case.requires_backend:
            raise PlanValidationError(
                "A mock cannot satisfy required backend checks. Keep only real data routes."
            )
