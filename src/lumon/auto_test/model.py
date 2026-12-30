"""Acceptance reports, observed results, and durable run receipts."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Literal, cast
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints, model_validator

from lumon.auto_test.config import JiraStatusName, Platform, ProfileName

ISSUE_PATTERN = r"^[A-Z][A-Z0-9_]*-[1-9][0-9]*$"
AC_ID_PATTERN = r"^AC-?[1-9][0-9]*$"
CasePlatform = Platform | Literal["backend"]
BackendEvidenceSource = Literal["api", "database", "log", "job", "k8s", "jenkins", "other"]
CaseStatus = Literal["passed", "failed", "review", "blocked", "not_run"]
VisualStatus = Literal["passed", "failed", "review"]
RunStatus = Literal["running", "completed", "blocked", "stopped", "interrupted"]
Text = Annotated[str, Field(min_length=1, max_length=1200)]
PlatformTarget = tuple[CasePlatform, str | None]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class AcceptanceCriterion(Record):
    id: Annotated[str, Field(pattern=AC_ID_PATTERN)]
    quote: Text
    gap: str | None = None


class Step(Record):
    platform: CasePlatform
    action: Text
    target: ProfileName | None = None


class Case(Record):
    title: Text
    ac_refs: tuple[str, ...] = Field(min_length=1, max_length=12)
    primary_platform: CasePlatform
    path: Literal["Happy", "Alternative", "Sad", "Sad(Edge)"]
    preconditions: Text = "—"
    test_data: str = Field(default="", max_length=1200)
    steps: tuple[Step, ...] = Field(min_length=1, max_length=12)
    expected: Text
    capability_checks: tuple[Text, ...] = Field(default=(), max_length=8)

    @property
    def platforms(self) -> tuple[CasePlatform, ...]:
        return tuple(dict.fromkeys(step.platform for step in self.steps))

    def targets(self) -> tuple[PlatformTarget, ...]:
        return tuple(dict.fromkeys((item.platform, item.target) for item in self.steps))


class JiraReply(Record):
    comment_id: str
    body: str


class JiraInquiry(Record):
    questions: tuple[Text, ...] = Field(min_length=1, max_length=3)
    replies: tuple[JiraReply, ...] = ()
    reviewed_digest: str = ""
    reminder_sent: bool = False  # Older receipts may include a follow-up reminder.


class RetestClaim(Record):
    """Link a question to its intended run, including across an uncertain Jira write."""

    run_id: UUID
    digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    qa_status: JiraStatusName


class JiraAnswer(Record):
    question: Text
    quote: Text
    comment_id: str


MAX_CASES = 80


class ManualCheck(Record):
    """Short instructions from receipts predating structured manual cases."""

    ac_refs: tuple[str, ...] = Field(min_length=1, max_length=100)
    action: Annotated[str, Field(min_length=1, max_length=300)]
    expected: Annotated[str, Field(min_length=1, max_length=300)]


ManualText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=600, pattern=r"[^\s–—-]")
]


class ManualStep(Record):
    action: ManualText
    expected: ManualText
    platform: CasePlatform | None = None
    target: ProfileName | None = None


class ManualCase(Record):
    case_id: Annotated[str, Field(pattern=r"^MT-[0-9]{3}$")]
    title: ManualText
    ac_refs: tuple[str, ...] = Field(min_length=1, max_length=12)
    primary_platform: CasePlatform
    target: ProfileName
    environment: ManualText
    reason: ManualText
    preconditions: tuple[ManualText, ...] = Field(min_length=1, max_length=8)
    test_data: tuple[ManualText, ...] = Field(min_length=1, max_length=8)
    steps: tuple[ManualStep, ...] = Field(min_length=1, max_length=12)

    @model_validator(mode="before")
    @classmethod
    def _read_old_manual_case(cls, fields: object) -> object:
        if not isinstance(fields, dict):
            return fields
        case = dict(cast(dict[str, object], fields))
        case.pop("evidence_required", None)
        case.pop("cleanup", None)
        return case


class AcceptanceReport(Record):
    criteria: tuple[AcceptanceCriterion, ...] = Field(max_length=100)
    cases: tuple[Case, ...] = Field(max_length=MAX_CASES)
    gaps: tuple[Text, ...] = Field(max_length=180)
    manual_checks: tuple[ManualCase | ManualCheck, ...] = Field(default=(), max_length=20)
    legacy_questions: bool = False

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


EvidencePurpose = Literal["acceptance", "diagnostic"]


class BackendEvidenceRecord(Record):
    environment: Annotated[str, Field(min_length=1, max_length=120)]
    source: BackendEvidenceSource
    action: Text
    observed: Text
    service: Annotated[str, Field(min_length=1, max_length=160)] | None = None
    version: Annotated[str, Field(min_length=1, max_length=160)] | None = None
    cleanup: Annotated[str, Field(min_length=1, max_length=600)] | None = None
    details: JsonValue | None = None

    def summary_line(self) -> str:
        header = [self.source.upper(), self.environment]
        if self.service:
            header.append(f"{self.service} ({self.version})" if self.version else self.service)
        elif self.version:
            header.append(self.version)
        parts = [f"[{' · '.join(header)}] {self.observed}"]
        if self.cleanup:
            parts.append(f"Cleanup: {self.cleanup}")
        text = " ".join(" ".join(parts).split())
        return text if len(text) <= 500 else text[:499].rstrip() + "…"


class Artifact(Record):
    filename: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,160}$")]
    kind: Literal["workbook", "screenshot", "video", "record"]
    size: int = Field(gt=0)
    case_id: str | None = None
    platform: CasePlatform | None = None
    step: int | None = Field(default=None, ge=1, le=12)
    purpose: EvidencePurpose | None = None
    attempt: int | None = None
    target: str | None = None
    ac_refs: tuple[str, ...] = ()
    simulated: bool | None = None
    sha256: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")
    summary: str | None = None


class Observation(Record):
    platform: CasePlatform | Literal["capability"]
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
    publication_version: Literal[1, 2] = 2
    question_comment_id: str | None = None
    question_revision: str | None = None
    blocker_comment_id: str | None = None
    blocker_previous_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    attachments: dict[str, str] = Field(default_factory=dict)
    uncertain_writes: tuple[str, ...] = ()
    block_confirmed: bool = False
    done_confirmed: bool = False
    manually_completed_at: datetime | None = None
    detail: str = ""

    @model_validator(mode="before")
    @classmethod
    def _legacy_publication(cls, fields: object) -> object:
        if isinstance(fields, dict):
            receipt = cast(dict[str, object], fields)
            # Never infer legacy mode from a missing or unconfirmed question ID.
            if receipt.keys().isdisjoint(
                {"publication_version", "question_comment_id", "question_revision"}
            ) and (receipt.get("comment_id") or receipt.get("comment_revision")):
                return {**receipt, "publication_version": 1}
            return receipt
        return fields


class StorySummary(Record):
    language: Literal["en", "zh-Hant", "zh-Hans"]
    finding: Annotated[str, Field(min_length=1, max_length=280)]
    mock: Annotated[str, Field(max_length=180)] | None = None
    next_step: Annotated[str, Field(max_length=180)] | None = None
    preview_case: Annotated[str, Field(pattern=r"^TC-[0-9]{3}$")] | None = None


RunStage = Literal["preflight", "claiming", "preparing", "testing"]


class StageTiming(Record):
    stage: RunStage
    started_at: datetime
    finished_at: datetime | None = None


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
    phase: str = "preflight"
    stage_timings: tuple[StageTiming, ...] = ()
    pilot: bool = False
    clarification_run_id: UUID | None = None
    inquiry: JiraInquiry | None = None
    retest_claim: RetestClaim | None = None
    answered_run_id: UUID | None = None
    answers: tuple[JiraAnswer, ...] = ()
    reply_round: int = Field(default=0, ge=0)
    detail: str = ""
    current_case_id: str | None = None
    current_step: int | None = None
    total_steps: int | None = None
    blocked_origins: tuple[str, ...] = ()
    has_log: bool = False
    evidence_expired: bool = Field(default=False, exclude=True)
    revisions: tuple[Revision, ...] = ()
    builds: dict[str, str] = Field(default_factory=dict)
    report: AcceptanceReport | None = None
    pending_evidence: tuple[Artifact, ...] = ()
    results: tuple[CaseResult, ...] = ()
    workbook: Artifact | None = None
    summary: StorySummary | None = None
    jira: JiraReceipt = JiraReceipt()

    @model_validator(mode="before")
    @classmethod
    def _read_old_receipt(cls, fields: object) -> object:
        if not isinstance(fields, dict):
            return fields
        if "plan" not in fields:
            return cast(dict[str, object], fields)
        receipt = dict(cast(dict[str, JsonValue], fields))
        legacy = receipt.pop("plan")
        if isinstance(legacy, dict):
            cases = legacy.get("cases")
            receipt["report"] = {
                "criteria": legacy.get("criteria", []),
                "cases": [
                    {k: v for k, v in case.items() if k in Case.model_fields}
                    for case in cases
                    if isinstance(case, dict)
                ]
                if isinstance(cases, list)
                else [],
                "gaps": legacy.get("gaps", []),
                "manual_checks": legacy.get("manual_checks", []),
                "legacy_questions": bool(legacy.get("questions")),
            }
        return receipt

    @property
    def primary_results(self) -> tuple[CaseResult, ...]:
        return tuple(result for result in self.results if not result.superseded_by)

    @property
    def waiting_for_reply(self) -> bool:
        return bool(
            self.inquiry
            and not self.pilot
            and not self.jira.done_confirmed
            and self.status in {"completed", "blocked"}
            and self.jira.block_confirmed
            and self.jira.qa_claim_status == "confirmed"
            and self.jira.comment_id
            and self.jira.comment_revision
            and (
                self.jira.publication_version == 1
                or (
                    self.jira.question_comment_id
                    and self.jira.question_comment_id != self.jira.comment_id
                    and self.jira.question_revision
                )
            )
            and not self.jira.uncertain_writes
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
        if self.report and (
            self.report.manual_checks
            or self.report.gaps
            or self.report.legacy_questions
            or any(ac.gap for ac in self.report.criteria)
        ):
            return True
        if any(case.status in {"failed", "review", "not_run"} for case in self.primary_results):
            return True
        # UI previews alone cannot verify the real entry path.
        if bool(self.results) and all(case.simulated is True for case in self.primary_results):
            return True
        return self.status == "completed" and not self.acceptance_passed

    @property
    def acceptance_passed(self) -> bool:
        report = self.report
        if self.status != "completed" or not report or not report.criteria or not report.cases:
            return False
        if (
            self.inquiry
            or report.gaps
            or report.manual_checks
            or report.legacy_questions
            or len(report.cases) != len(self.results)
        ):
            return False
        covered: set[str] = set()
        for number, (case, outcome) in enumerate(zip(report.cases, self.results, strict=True), 1):
            if outcome.case_id != f"TC-{number:03d}" or outcome.question:
                return False
            if outcome.superseded_by:
                continue
            if outcome.status != "passed" or outcome.simulated is not False:
                return False
            covered.update(case.ac_refs)
        return all(not ac.gap and ac.id in covered for ac in report.criteria)

    @property
    def awaiting_legacy_clarification(self) -> bool:
        if self.report is None:
            return self.clarification_run_id is not None
        return bool(self.report.legacy_questions)

    @property
    def artifacts(self) -> tuple[Artifact, ...]:
        workbook = (self.workbook,) if self.workbook else ()
        return (
            *workbook,
            *self.pending_evidence,
            *(file for case in self.results for file in case.artifacts),
        )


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
