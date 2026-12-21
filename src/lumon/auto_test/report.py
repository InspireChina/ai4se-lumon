"""Validate the Agent's final claims against Jira and the worker's evidence receipts."""

import re
from typing import Literal

from pydantic import Field

from lumon.auto_test.config import Platform
from lumon.auto_test.jira import JiraIssue
from lumon.auto_test.model import (
    MAX_CASES,
    AcceptanceCriterion,
    AcceptanceReport,
    Artifact,
    Case,
    CaseResult,
    CaseStatus,
    JiraInquiry,
    ManualCheck,
    Observation,
    Record,
    StorySummary,
    TestRun,
    Text,
)
from lumon.errors import PreflightError

Mode = Literal["real", "mock"]


class ReportedCase(Case):
    case_id: str = Field(pattern=r"^TC-[0-9]{3}$")
    mode: Mode
    status: CaseStatus
    actual: Text


class Submission(Record):
    criteria: tuple[AcceptanceCriterion, ...] = Field(max_length=100)
    cases: tuple[ReportedCase, ...] = Field(max_length=MAX_CASES)
    summary: StorySummary
    gaps: tuple[Text, ...] = Field(default=(), max_length=180)
    manual_checks: tuple[ManualCheck, ...] = Field(default=(), max_length=20)
    questions: tuple[Text, ...] = Field(default=(), max_length=3)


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


def _traceability(report: Submission, issue: JiraIssue) -> None:
    sources = (issue.evidence, *issue.references, *(answer.quote for answer in issue.answers))
    evidence = tuple(_normalize_quote(source) for source in sources)
    criteria = {item.id for item in report.criteria}
    if len(criteria) != len(report.criteria):
        raise PreflightError("Use unique AC IDs.")
    for item in report.criteria:
        if not _has_quote(item.quote, evidence):
            raise PreflightError("Quote each AC directly from Jira or a verified answer.")
    covered = {item.id for item in report.criteria if item.gap}
    for check in (*report.cases, *report.manual_checks):
        covered.update(check.ac_refs)
    if covered != criteria:
        raise PreflightError("Match every AC to a case, a manual check or an explicit AC gap.")
    if not report.cases and not (report.manual_checks or report.gaps or report.questions):
        raise PreflightError("Provide test results or explain what blocked testing.")


def _result(
    case: ReportedCase, artifacts: tuple[Artifact, ...], platforms: frozenset[Platform]
) -> CaseResult:
    simulated = case.mode == "mock"
    if simulated and case.status == "passed":
        raise PreflightError("Mock cannot pass acceptance. Use review, failed or blocked.")
    if case.primary_platform not in case.platforms or (
        platforms and not set(case.platforms) <= platforms
    ):
        raise PreflightError("Check the primary platform and configured test platforms.")
    refs = set(case.ac_refs)
    for file in artifacts:
        if (
            file.simulated != simulated
            or file.platform not in case.platforms
            or not set(file.ac_refs) <= refs
        ):
            raise PreflightError("Evidence mode, platform or AC does not match the case.")
    observed = case.status in {"passed", "failed"}
    if observed:
        captured = {ref for file in artifacts for ref in file.ac_refs}
        if captured != refs or not set(case.platforms) <= {file.platform for file in artifacts}:
            raise PreflightError("Attach evidence for every tested platform and AC.")
    recording = next((a.filename for a in artifacts if a.kind == "video"), None)
    observation = Observation(
        platform=case.primary_platform,
        expected=case.expected,
        actual=case.actual,
        matched=case.status == "passed",
        visible=bool(artifacts),
        video_seconds=None,
        recording=recording,
        attempt=1,
    )
    return CaseResult(
        case_id=case.case_id,
        status=case.status,
        detail=case.actual,
        simulated=simulated,
        observations=(observation,),
        artifacts=artifacts,
    )


def accept_report(
    run: TestRun, submission: Submission, issue: JiraIssue, platforms: frozenset[Platform]
) -> TestRun:
    _traceability(submission, issue)
    results: list[CaseResult] = []
    cases: list[Case] = []
    for index, case in enumerate(submission.cases, 1):
        if case.case_id != f"TC-{index:03d}":
            raise PreflightError("Number cases consecutively from TC-001.")
        files = tuple(a for a in run.pending_evidence if a.case_id == case.case_id)
        results.append(_result(case, files, platforms))
        cases.append(Case.model_validate(case.model_dump(include=set(Case.model_fields))))
    if sum(len(case.artifacts) for case in results) != len(run.pending_evidence):
        raise PreflightError("Include every case with attached evidence.")
    summary = submission.summary
    if summary.preview_case and not any(
        result.case_id == summary.preview_case and result.artifacts for result in results
    ):
        raise PreflightError("Select a preview case with attached evidence.")
    if not summary.preview_case:
        preview = next((r.case_id for r in results if r.artifacts), None)
        summary = summary.model_copy(update={"preview_case": preview})
    if submission.questions and run.pilot:
        raise PreflightError("Questions are disabled for this run. Record the gaps instead.")
    inquiry = JiraInquiry(questions=submission.questions) if submission.questions else None
    report = AcceptanceReport(
        criteria=submission.criteria,
        cases=tuple(cases),
        gaps=submission.gaps,
        manual_checks=submission.manual_checks,
    )
    return run.model_copy(
        update={
            "report": report,
            "results": tuple(results),
            "summary": summary,
            "detail": summary.finding,
            "inquiry": inquiry,
            "pending_evidence": (),
            "current_case_id": None,
        }
    )
