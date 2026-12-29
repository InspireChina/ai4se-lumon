"""Validate the Agent's final claims against Jira and the worker's evidence receipts."""

import re
from typing import Literal, Self

from pydantic import Field, model_validator

from lumon.auto_test.config import Platform
from lumon.auto_test.jira import JiraIssue
from lumon.auto_test.model import (
    MAX_CASES,
    AcceptanceCriterion,
    AcceptanceReport,
    Artifact,
    Case,
    CasePlatform,
    CaseResult,
    CaseStatus,
    JiraInquiry,
    ManualCase,
    Observation,
    PlatformTarget,
    Record,
    StorySummary,
    TestRun,
    Text,
)
from lumon.errors import PreflightError

Mode = Literal["real", "mock"]
_PLACEHOLDER_PRECONDITION = re.compile(r"^[-–—]+$")


class ReportedCase(Case):
    case_id: str = Field(pattern=r"^TC-[0-9]{3}$")
    mode: Mode
    status: CaseStatus
    actual: Text

    @model_validator(mode="after")
    def _reject_placeholder_preconditions(self) -> Self:
        if _PLACEHOLDER_PRECONDITION.fullmatch(self.preconditions.strip()):
            raise ValueError(
                "Describe concrete preconditions (role, environment, data state) "
                "instead of a placeholder."
            )
        return self


class Submission(Record):
    criteria: tuple[AcceptanceCriterion, ...] = Field(max_length=100)
    cases: tuple[ReportedCase, ...] = Field(max_length=MAX_CASES)
    summary: StorySummary
    gaps: tuple[Text, ...] = Field(default=(), max_length=180)
    manual_checks: tuple[ManualCase, ...] = Field(default=(), max_length=20)
    questions: tuple[Text, ...] = Field(default=(), max_length=3)


def _has_quote(quote: str, sources: tuple[str, ...]) -> bool:
    text = _normalize_quote(quote)
    return any(character.isalnum() for character in text) and any(
        text in source for source in sources
    )


_QUOTE_PUNCTUATION = str.maketrans("，。；：！？（）［］“”‘’．", ",.;:!?()[]\"\"''.")
_LIST_PREFIX = re.compile(r"(?m)^[ \t]*(?:[-*•][ \t]+|\(?[0-9０-９]+(?:[.)][ \t]+|、[ \t]*))")
_CODE_SPAN = re.compile(r"(?<!\\)`([^`\n]+)`")
# Skip code spans and avoid treating operators or parts of identifiers as emphasis.
_INLINE_MARKDOWN = re.compile(
    _CODE_SPAN.pattern
    + r"|(?<![\\A-Za-z0-9_])(?P<mark>\*\*|__|~~)(?=\S)(?P<body>.+?)(?<![\s\\])(?P=mark)"
)
_TABLE_PIPE = re.compile(r"(?<!\\)\|")
_PUNCTUATION_SPACES = re.compile(r"(?<![\d\s])\s*([,.;:!?])\s*(?=[^\W\d_])")


def _normalize_quote(text: str) -> str:
    unstyled = _INLINE_MARKDOWN.sub(lambda m: m["body"] or m[0], text.translate(_QUOTE_PUNCTUATION))
    plain = _CODE_SPAN.sub(r"\1", unstyled)
    normalized = _LIST_PREFIX.sub("", _TABLE_PIPE.sub(" ", plain))
    return _PUNCTUATION_SPACES.sub(r"\1", " ".join(normalized.split()))


def _traceability(report: Submission, issue: JiraIssue) -> None:
    sources = (
        issue.evidence,
        *issue.references,
        *(answer.quote for answer in issue.answers),
        *(reply.body for thread in issue.clarifications for reply in thread.replies),
    )
    evidence = tuple(_normalize_quote(source) for source in sources)
    criteria = {item.id for item in report.criteria}
    if len(criteria) != len(report.criteria):
        raise PreflightError("Use unique AC IDs.")
    for item in report.criteria:
        if not _has_quote(item.quote, evidence):
            raise PreflightError("Quote each AC directly from Jira or a verified reply.")
    covered = {item.id for item in report.criteria if item.gap}
    for check in (*report.cases, *report.manual_checks):
        covered.update(check.ac_refs)
    if covered != criteria:
        raise PreflightError("Match every AC to a case, a manual check or an explicit AC gap.")
    if not report.cases and not (report.manual_checks or report.gaps or report.questions):
        raise PreflightError("Provide test results or explain what blocked testing.")


def resolve_target(
    platform: CasePlatform, name: str | None, targets: frozenset[PlatformTarget]
) -> str | None:
    if platform == "backend":
        return name
    if not targets or (platform, name) in targets:
        return name
    choices = [target for kind, target in targets if kind == platform]
    if name is None and len(choices) == 1:
        return choices[0]
    raise PreflightError("Specify the configured target name for this platform.")


def _bind_file(case: ReportedCase, file: Artifact, attempt: int) -> Artifact:
    if file.simulated != (case.mode == "mock") or not set(file.ac_refs) <= set(case.ac_refs):
        raise PreflightError("Evidence mode or AC does not match the case.")
    matches = [
        index
        for index, step in enumerate(case.steps, 1)
        if (step.platform, step.target) == (file.platform, file.target)
        and (file.step is None or file.step == index)
    ]
    if len(matches) != 1:
        raise PreflightError(
            f"{case.case_id}: evidence must identify one matching step, platform and target."
        )
    diagnostic = file.attempt != attempt or case.status in {"blocked", "not_run"}
    return file.model_copy(
        update={
            "step": matches[0],
            "purpose": "diagnostic" if diagnostic else file.purpose,
        }
    )


def _result(
    case: ReportedCase, artifacts: tuple[Artifact, ...], platforms: frozenset[Platform]
) -> CaseResult:
    simulated = case.mode == "mock"
    if simulated and case.status == "passed":
        raise PreflightError("Mock cannot pass acceptance. Use review, failed or blocked.")
    ui_platforms = {platform for platform in case.platforms if platform != "backend"}
    if case.primary_platform not in case.platforms or (platforms and not ui_platforms <= platforms):
        raise PreflightError("Check the primary platform and configured test platforms.")
    attempt = max((file.attempt or 1 for file in artifacts), default=1)
    artifacts = tuple(_bind_file(case, file, attempt) for file in artifacts)
    proof = [file for file in artifacts if file.purpose == "acceptance"]
    if case.status in {"passed", "failed"}:
        captured = {ref for file in proof for ref in file.ac_refs}
        covered = {(file.platform, file.target) for file in proof}
        if captured != set(case.ac_refs) or not set(case.targets()) <= covered:
            raise PreflightError(
                "Attach acceptance evidence for every target and AC in the latest attempt."
            )
    primary = max(
        (file for file in reversed(proof) if file.platform == case.primary_platform),
        key=lambda file: file.step or 0,
        default=None,
    )
    recording = next(
        (
            file.filename
            for file in reversed(proof)
            if primary and file.kind == "video" and file.step == primary.step
        ),
        None,
    )
    observation = Observation(
        platform=case.primary_platform,
        expected=case.expected,
        actual=case.actual,
        matched=case.status == "passed",
        visible=primary is not None and primary.kind in {"screenshot", "video"},
        target=primary.target if primary else None,
        video_seconds=None,
        recording=recording,
        attempt=attempt,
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
    run: TestRun,
    submission: Submission,
    issue: JiraIssue,
    platforms: frozenset[Platform],
    targets: frozenset[PlatformTarget],
) -> TestRun:
    _traceability(submission, issue)
    for index, manual in enumerate(submission.manual_checks, 1):
        if manual.case_id != f"MT-{index:03d}":
            raise PreflightError("Number manual cases consecutively from MT-001.")
    results: list[CaseResult] = []
    cases: list[Case] = []
    for index, case in enumerate(submission.cases, 1):
        if case.case_id != f"TC-{index:03d}":
            raise PreflightError("Number cases consecutively from TC-001.")
        steps = tuple(
            step.model_copy(update={"target": resolve_target(step.platform, step.target, targets)})
            for step in case.steps
        )
        case = case.model_copy(update={"steps": steps})
        files = tuple(a for a in run.pending_evidence if a.case_id == case.case_id)
        results.append(_result(case, files, platforms))
        cases.append(Case.model_validate(case.model_dump(include=set(Case.model_fields))))
    if sum(len(case.artifacts) for case in results) != len(run.pending_evidence):
        raise PreflightError("Include every case with attached evidence.")
    summary = submission.summary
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
