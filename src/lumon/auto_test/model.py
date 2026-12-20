"""Validated test plans, observed results, and durable run receipts."""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator
from pydantic.json_schema import SkipJsonSchema

from lumon.auto_test.config import Identifier, Platform, ProfileName

ISSUE_PATTERN = r"^[A-Z][A-Z0-9_]*-[1-9][0-9]*$"
CaseStatus = Literal["passed", "failed", "review", "blocked", "not_run"]
VisualStatus = Literal["passed", "failed", "review"]
RunStatus = Literal["running", "completed", "blocked", "stopped", "interrupted"]
Text = Annotated[str, Field(min_length=1, max_length=1200)]
LoginAccountRef = Annotated[str, Field(pattern=r"^QA-[1-9][0-9]?-[1-9][0-9]?-[1-9][0-9]?$")]
PlatformTarget = tuple[Platform, str | None]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class AcceptanceCriterion(Record):
    id: Annotated[str, Field(pattern=r"^AC-[1-9][0-9]*$")]
    quote: Text
    gap: str | None


class Step(Record):
    platform: Platform
    action: Text
    target: ProfileName | None = None


class LookupData(Record):
    """CLI uses null server and an enabled capability_id. MCP uses a listed server."""

    kind: Literal["lookup"]
    server: Identifier | None
    capability_id: Identifier | None = None


class ProvisionData(Record):
    """After real lookup, provision a tagged test record via a write-enabled QA CLI.
    Require reversible setup and independent readback. Never send notifications.
    """

    kind: Literal["provision"]
    capability_id: Identifier


class FixtureData(Record):
    kind: Literal["fixture"]
    name: Identifier


class MockData(Record):
    kind: Literal["mock_api"]
    target: ProfileName | None
    entry_path: str = Field(default="", max_length=350)
    path: Annotated[str, Field(min_length=2, max_length=350)]
    status: int = Field(ge=200, le=599)
    reference: Identifier
    body: str = Field(max_length=8000)
    repository: Identifier | None = None
    fixture_file: str | None = Field(default=None, max_length=350)


class ScreenData(Record):
    """DEV UI only. Read source_context guide ios_screen for the pinned module contract."""

    kind: Literal["ios_screen"]
    target: ProfileName | None
    reference: Identifier
    screen: Text
    params: Text
    api_module: Text
    query: Identifier
    response: Text
    status: int = Field(ge=200, le=599)
    mutation: Identifier | None = None
    after: Text | None = None
    messages: Text | None = None
    overlay: Text | None = None


DataOption = LookupData | ProvisionData | FixtureData | MockData | ScreenData


class DataPreparation(Record):
    """Find one record for one scenario. Options are alternative ways to obtain it."""

    requirement: Text = Field(description="Describe the necessary state in plain language.")
    options: tuple[DataOption, ...] = Field(max_length=6)
    fallback_reason: Text | None = Field(
        default=None, description="Mock only: real routes checked, obstacle and remaining gap."
    )


class Case(Record):
    title: Text
    ac_refs: tuple[str, ...] = Field(min_length=1, max_length=12)
    primary_platform: Platform
    path: Literal["Happy", "Alternative", "Sad", "Sad(Edge)"]
    preconditions: Text
    test_data: str = Field(default="", max_length=1200)
    preparation: DataPreparation | None = None
    web_login_account: LoginAccountRef | Literal["unavailable"] | None = None
    android_login_account: LoginAccountRef | Literal["unavailable"] | None = None
    ios_preserve_data: bool = Field(
        default=False,
        description="Reuse local data only from the last real iOS case on this target and role.",
    )
    ios_login_account: LoginAccountRef | Literal["unavailable"] | None = None
    steps: tuple[Step, ...] = Field(min_length=1, max_length=12)
    expected: Text
    backend_repositories: tuple[str, ...] = Field(
        max_length=12,
        description="Only required deployment proofs. Use reference_repositories for context.",
    )
    reference_repositories: tuple[str, ...] = Field(default=(), max_length=12)
    capability_checks: tuple[Text, ...] = Field(
        default=(),
        max_length=8,
        description="Required observable backend outcomes after UI actions. Never list tool IDs.",
    )

    @property
    def requires_backend(self) -> bool:
        return bool(self.backend_repositories or self.capability_checks)

    @property
    def isolated_screen(self) -> bool:
        if self.requires_backend or not self.preparation:
            return False
        if self.web_login_account or self.ios_login_account or self.android_login_account:
            return False
        options = self.preparation.options
        return bool(options) and all(
            isinstance(option, ScreenData) and self.targets() == (("ios", option.target),)
            for option in options
        )

    @property
    def platforms(self) -> tuple[Platform, ...]:
        return tuple(dict.fromkeys(step.platform for step in self.steps))

    def targets(self) -> tuple[PlatformTarget, ...]:
        return tuple(dict.fromkeys((item.platform, item.target) for item in self.steps))


def case_schema(
    output: type[Record],
    platforms: Collection[Platform],
) -> dict[str, object]:
    """Limit model choices without changing stored plans or legacy validation."""
    schema = output.model_json_schema()
    if not platforms:
        return schema
    definitions = schema["$defs"]
    case = definitions.get("Case", {}).get("properties", {})
    # Only the enabled build choices and their corresponding account fields can be selected.
    for platform, choices in (
        ("web", ("WebChoice", "MockData")),
        ("ios", ("IosChoice", "IosEnvironmentChoice", "ScreenData")),
        ("android", ("MobileEnvironmentChoice",)),
    ):
        if platform in platforms:
            continue
        schema["properties"].pop(platform, None)
        schema["properties"].pop(f"{platform}_targets", None)
        case.pop(f"{platform}_login_account", None)
        if platform == "ios":
            case.pop("ios_preserve_data", None)
        for choice in choices:
            definitions.pop(choice, None)
    if case:
        case["primary_platform"]["enum"] = sorted(platforms)
        definitions["Step"]["properties"]["platform"]["enum"] = sorted(platforms)
    else:
        # Prerequisite recovery proposes alternatives without rerunning fixture scripts.
        definitions.pop("FixtureData")
    preparation = definitions.get("DataPreparation", schema)
    options = preparation["properties"]["options"]["items"]
    options["anyOf"] = [
        choice for choice in options["anyOf"] if choice["$ref"].split("/")[-1] in definitions
    ]
    return schema


class ClarificationQuestion(Record):
    criterion: Text
    question: Text


class ClarificationAnswer(Record):
    number: int = Field(ge=1, le=5)
    quote: Text


MAX_REPLY_RUNS = 3


class JiraInquiry(Record):
    questions: tuple[Text, ...] = Field(min_length=1, max_length=3)
    reviewed_digest: str = ""
    reminder_sent: bool = False


class JiraAnswer(Record):
    question: Text
    quote: Text
    comment_id: str


MAX_CASES = 80


class ManualCheck(Record):
    """Instructions for the reader, never an execution or a request for a reply."""

    ac_refs: tuple[str, ...] = Field(min_length=1, max_length=100)
    action: Annotated[str, Field(min_length=1, max_length=300)]
    expected: Annotated[str, Field(min_length=1, max_length=300)]


class CasePlan(Record):
    criteria: tuple[AcceptanceCriterion, ...] = Field(max_length=100)
    cases: tuple[Case, ...] = Field(max_length=MAX_CASES)
    gaps: tuple[Text, ...] = Field(max_length=180)
    manual_checks: tuple[ManualCheck, ...] = Field(
        default=(),
        max_length=20,
        description=(
            "Actual email, SMS or push receipt and other human-only checks. Use [] if none. "
            "Give a safe action and expected result in the issue language. Prefer separate ACs. "
            "Do not create cases, gaps or questions for manual steps. Never move failures, "
            "missing QA data, permissions or build errors here."
        ),
    )
    # Load older receipts without asking the planner for these fields.
    questions: SkipJsonSchema[tuple[ClarificationQuestion, ...]] = Field(default=(), max_length=5)
    answers: SkipJsonSchema[tuple[ClarificationAnswer, ...]] = Field(default=(), max_length=5)

    @property
    def manual_only(self) -> bool:
        return (
            bool(self.manual_checks)
            and not self.cases
            and not self.gaps
            and not self.automatic_criteria
        )

    @property
    def automatic_criteria(self) -> tuple[AcceptanceCriterion, ...]:
        manual = {ref for check in self.manual_checks for ref in check.ac_refs}
        # A shared criterion still needs evidence for its automated part.
        automated = {ref for case in self.cases for ref in case.ac_refs}
        manual_only = manual - automated
        return tuple(ac for ac in self.criteria if ac.id not in manual_only or ac.gap)


class Revision(Record):
    repository: str
    branch: str
    sha: Annotated[str, Field(pattern=r"^([0-9a-f]{40}|[0-9a-f]{64})$")]


class Artifact(Record):
    filename: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,160}$")]
    kind: Literal["workbook", "screenshot", "video"]
    size: int = Field(gt=0)
    case_id: str | None = None
    platform: Platform | None = None
    attempt: int | None = None
    target: str | None = None


class Observation(Record):
    platform: Platform | Literal["capability"]
    expected: str
    actual: str
    matched: bool
    visible: bool
    video_seconds: float | None
    attempt: int
    recording: str | None
    target: str | None = None
    status: VisualStatus | None = None
    startup_stalled: bool = Field(default=False, exclude=True)


class CapabilityCheckOutcome(Record):
    number: int = Field(ge=1, le=8)
    server: Identifier | None
    status: Literal["matched", "mismatch", "unverified"]
    actual: Annotated[str, Field(min_length=1, max_length=500)]


def platform_label(platform: str | None, target: str | None) -> str:
    return f"{platform} [{target}]" if platform and target else (platform or "")


class CaseResult(Record):
    case_id: str
    status: CaseStatus
    superseded_by: str | None = Field(default=None, pattern=r"^TC-[0-9]{3}$")
    detail: str
    simulated: bool | None = None
    question: Text | None = None
    observations: tuple[Observation, ...] = ()
    artifacts: tuple[Artifact, ...] = ()


class JiraReceipt(Record):
    status: Literal["pending", "published", "partial", "failed"] = "pending"
    qa_claim_status: Literal["none", "pending", "confirmed"] = "none"
    comment_id: str | None = None
    comment_revision: str | None = None
    blocker_comment_id: str | None = None
    blocker_previous_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    attachments: dict[str, str] = Field(default_factory=dict)
    uncertain_writes: tuple[str, ...] = ()
    block_confirmed: bool = False
    done_confirmed: bool = False
    detail: str = ""


class StorySummary(Record):
    language: Literal["en", "zh-Hant", "zh-Hans"]
    finding: Annotated[str, Field(min_length=1, max_length=280)]
    mock: Annotated[str, Field(max_length=180)] | None = None
    next_step: Annotated[str, Field(max_length=180)] | None = None
    preview_case: Annotated[str, Field(pattern=r"^TC-[0-9]{3}$")] | None = None


def _legacy_case(case: JsonValue) -> JsonValue:
    if not isinstance(case, dict):
        return case
    fields = {k: v for k, v in case.items() if k not in {"read_only", "checks"}}
    prep = fields.get("preparation")
    if isinstance(prep, dict) and isinstance(options := prep.get("options"), list):
        fields["preparation"] = {
            **prep,
            "options": [
                option
                for option in options
                if not isinstance(option, dict) or option.get("kind") != "portal"
            ],
        }
    return fields


class TestRun(Record):
    run_id: UUID
    workspace_id: UUID
    jira_site: str
    issue_key: Annotated[str, Field(pattern=ISSUE_PATTERN)]
    issue_title: str
    model_name: str = ""
    started_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    finished_at: datetime | None = None
    status: RunStatus = "running"
    phase: str = "planning"
    pilot: bool = False
    clarification_run_id: UUID | None = None
    inquiry: JiraInquiry | None = None
    answered_run_id: UUID | None = None
    answers: tuple[JiraAnswer, ...] = Field(default=(), max_length=3 * MAX_REPLY_RUNS)
    reply_round: int = Field(default=0, ge=0, le=MAX_REPLY_RUNS)
    detail: str = ""
    current_case_id: str | None = None
    current_step: int | None = None
    total_steps: int | None = None
    blocked_origins: tuple[str, ...] = ()
    has_log: bool = False
    evidence_expired: bool = Field(default=False, exclude=True)
    revisions: tuple[Revision, ...] = ()
    builds: dict[str, str] = Field(default_factory=dict)
    plan: CasePlan | None = None
    results: tuple[CaseResult, ...] = ()
    workbook: Artifact | None = None
    summary: StorySummary | None = None
    jira: JiraReceipt = JiraReceipt()

    @field_validator("plan", mode="before")
    @classmethod
    def _load_legacy_plan(cls, plan: JsonValue | CasePlan) -> object:
        # Discard obsolete case fields in saved JSON. New plans remain strict.
        if not isinstance(plan, dict) or not isinstance(cases := plan.get("cases"), list):
            return plan
        return {**plan, "cases": [_legacy_case(case) for case in cases]}

    @property
    def primary_results(self) -> tuple[CaseResult, ...]:
        return tuple(result for result in self.results if not result.superseded_by)

    @property
    def waiting_for_reply(self) -> bool:
        return bool(
            self.inquiry
            and not self.pilot
            and self.status in {"completed", "blocked"}
            and self.jira.block_confirmed
            and self.jira.qa_claim_status == "confirmed"
            and self.jira.comment_id
            and self.jira.comment_revision
            and not self.jira.uncertain_writes
            and self.reply_round < MAX_REPLY_RUNS
        )

    @property
    def has_blockers(self) -> bool:
        if self.inquiry:
            return True
        return self.status == "blocked" or any(
            case.status == "blocked" for case in self.primary_results
        )

    @property
    def needs_block_transition(self) -> bool:
        if self.has_blockers:
            return True
        if any(
            case.status == "failed" and case.simulated is False for case in self.primary_results
        ):
            return True
        # UI previews alone cannot verify the real entry path.
        return bool(self.results) and all(case.simulated is True for case in self.primary_results)

    @property
    def acceptance_passed(self) -> bool:
        plan = self.plan
        if self.status != "completed" or not plan or not plan.criteria or not plan.cases:
            return False
        if self.inquiry or plan.gaps or plan.questions or len(plan.cases) != len(self.results):
            return False
        covered: set[str] = set()
        for number, (case, outcome) in enumerate(zip(plan.cases, self.results, strict=True), 1):
            if outcome.case_id != f"TC-{number:03d}" or outcome.question:
                return False
            if outcome.superseded_by:
                continue
            if outcome.status != "passed" or outcome.simulated is not False:
                return False
            covered.update(case.ac_refs)
        criteria = plan.automatic_criteria
        return bool(criteria) and all(not ac.gap and ac.id in covered for ac in criteria)

    @property
    def awaiting_legacy_clarification(self) -> bool:
        if self.plan is None:
            return self.clarification_run_id is not None
        return bool(self.plan.questions)

    @property
    def artifacts(self) -> tuple[Artifact, ...]:
        workbook = (self.workbook,) if self.workbook else ()
        return (*workbook, *(file for case in self.results for file in case.artifacts))


class PollResult(Record):
    status: Literal["disabled", "idle", "busy", "failed", "ran"]
    detail: str = ""
    run_id: UUID | None = None
    checked_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class PreflightCheck(Record):
    name: str
    status: Literal["ready", "blocked", "restricted", "skipped"]
    detail: str


class PreflightReport(Record):
    ready: bool
    checks: tuple[PreflightCheck, ...]
    qa_variables: dict[str, bool]
