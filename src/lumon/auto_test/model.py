"""Validated test plans, observed results, and durable run receipts."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from pydantic.json_schema import SkipJsonSchema

from lumon.auto_test.config import Identifier, Platform, ProfileName

ISSUE_PATTERN = r"^[A-Z][A-Z0-9_]*-[1-9][0-9]*$"
CaseStatus = Literal["passed", "failed", "review", "blocked", "not_run"]
IosStatus = Literal["passed", "failed", "review"]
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


class Check(Record):
    platform: Platform
    selector: Annotated[str, Field(min_length=1, max_length=500)]
    operator: Literal["visible", "not_visible", "text_equals", "text_contains"]
    expected: str
    target: ProfileName | None = None


class Case(Record):
    title: Text
    ac_refs: tuple[str, ...] = Field(min_length=1, max_length=12)
    primary_platform: Platform
    path: Literal["Happy", "Alternative", "Sad", "Sad(Edge)"]
    preconditions: Text
    test_data: str = Field(default="", max_length=1200)
    web_login_account: LoginAccountRef | Literal["unavailable"] | None = None
    ios_login_account: LoginAccountRef | Literal["unavailable"] | None = None
    steps: tuple[Step, ...] = Field(min_length=1, max_length=12)
    expected: Text
    checks: tuple[Check, ...] = Field(max_length=12)
    backend_repositories: tuple[str, ...] = Field(max_length=12)
    capability_checks: tuple[Text, ...] = Field(default=(), max_length=8)

    @property
    def platforms(self) -> tuple[Platform, ...]:
        return tuple(dict.fromkeys(step.platform for step in self.steps))

    def targets(self) -> tuple[PlatformTarget, ...]:
        return tuple(
            dict.fromkeys((item.platform, item.target) for item in (*self.steps, *self.checks))
        )


class ClarificationQuestion(Record):
    criterion: Text
    question: Text


class ClarificationAnswer(Record):
    number: int = Field(ge=1, le=5)
    quote: Text


class CasePlan(Record):
    criteria: tuple[AcceptanceCriterion, ...] = Field(max_length=100)
    cases: tuple[Case, ...] = Field(max_length=80)
    gaps: tuple[Text, ...] = Field(max_length=180)
    # Load older receipts without asking the planner for these fields.
    questions: SkipJsonSchema[tuple[ClarificationQuestion, ...]] = Field(default=(), max_length=5)
    answers: SkipJsonSchema[tuple[ClarificationAnswer, ...]] = Field(default=(), max_length=5)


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
    status: IosStatus | None = None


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
    detail: str
    question: Text | None = None
    observations: tuple[Observation, ...] = ()
    artifacts: tuple[Artifact, ...] = ()


class JiraReceipt(Record):
    status: Literal["pending", "published", "partial", "failed"] = "pending"
    qa_claim_status: Literal["none", "pending", "confirmed"] = "none"
    comment_id: str | None = None
    blocker_comment_id: str | None = None
    blocker_previous_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    attachments: dict[str, str] = Field(default_factory=dict)
    uncertain_writes: tuple[str, ...] = ()
    block_confirmed: bool = False
    detail: str = ""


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
    detail: str = ""
    current_case_id: str | None = None
    current_step: int | None = None
    total_steps: int | None = None
    blocked_origins: tuple[str, ...] = ()
    has_log: bool = False
    revisions: tuple[Revision, ...] = ()
    builds: dict[str, str] = Field(default_factory=dict)
    plan: CasePlan | None = None
    results: tuple[CaseResult, ...] = ()
    workbook: Artifact | None = None
    jira: JiraReceipt = JiraReceipt()

    @property
    def has_blockers(self) -> bool:
        return self.status == "blocked" or any(case.status == "blocked" for case in self.results)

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
