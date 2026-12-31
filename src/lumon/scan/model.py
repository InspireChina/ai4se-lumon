"""Provider-neutral values for one Lumon Auto Scan run."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import StrEnum
from typing import Literal, cast

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    field_validator,
)

from lumon.tools.safety import sanitize_output


class ScanState(StrEnum):
    """Persisted outcome of one Auto Scan."""

    RUNNING = "running"
    COMPLETED = "completed"
    COMPLETED_WITH_FINDINGS = "completed_with_findings"
    COMPLETED_WITH_FAILURES = "completed_with_failures"
    FAILED = "failed"
    STOPPED = "stopped"


type IssueStatus = Literal["open", "resolved", "ignored"]


def normalize_issue_status(raw: object) -> IssueStatus:
    normalized = str(raw).strip().lower()
    if normalized in {"ignored", "ignore"}:
        return "ignored"
    if normalized == "resolved":
        return "resolved"
    return "open"


class IssueReviewStatus(StrEnum):
    """Evidence-backed outcomes of a historical issue recheck."""

    OPEN = "open"
    RESOLVED = "resolved"
    UNVERIFIED = "unverified"


class JiraBugDraft(BaseModel):
    """Optional Jira wording from the read-only review."""

    model_config = ConfigDict(frozen=True, strict=True, hide_input_in_errors=True)

    title: str = Field(max_length=500)
    impact: str = Field(max_length=8_000)
    trigger: str = Field(max_length=8_000)
    root_cause: str = Field(max_length=8_000)
    suggestion: str = Field(max_length=8_000)

    @field_validator("*")
    @classmethod
    def redact(cls, value: str) -> str:
        return sanitize_output(value.strip())


class ScanJiraResult(BaseModel):
    """Persist the status of a Jira write independently of the review outcome."""

    model_config = ConfigDict(frozen=True, strict=True, hide_input_in_errors=True)

    repository: str
    finding_id: str
    status: Literal["created", "existing", "failed", "unknown"]
    jira_key: str | None = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]*-[1-9][0-9]*$")
    jira_url: str | None = Field(
        default=None, pattern=r"^https://[a-z0-9-]+\.atlassian\.net/browse/[A-Z0-9_-]+$"
    )
    sprint_id: int | None = None
    detail: str


@dataclass(frozen=True, slots=True)
class ScanIssueReview:
    """A recheck receipt, separate from the original discovery evidence."""

    repository: str
    issue_id: str
    status: IssueReviewStatus
    evidence: str
    branch: str = ""
    revision: str = ""
    fresh: bool = False

    @classmethod
    def from_payload(cls, payload: object) -> ScanIssueReview | None:
        """Fail closed when an Agent cannot identify the reviewed code or evidence."""

        if not isinstance(payload, dict):
            return None
        fields = cast(dict[str, object], payload)
        if not all(
            isinstance(fields.get(key, ""), str)
            for key in ("repository", "issue_id", "evidence", "branch", "revision")
        ):
            return None
        repository = _text(fields.get("repository"), limit=300)
        issue_id = _text(fields.get("issue_id"), limit=100)
        if not repository or not issue_id or issue_id == "untracked":
            return None
        try:
            status = IssueReviewStatus(str(fields.get("status")))
        except ValueError:
            status = IssueReviewStatus.UNVERIFIED
        evidence = _text(fields.get("evidence"), limit=8_000)
        branch = _text(fields.get("branch"), limit=300)
        revision = _text(fields.get("revision"), limit=64)
        fresh = fields.get("fresh") is True
        identified_code = bool(
            branch and re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", revision)
        )
        if status != IssueReviewStatus.UNVERIFIED and not (evidence and identified_code and fresh):
            status = IssueReviewStatus.UNVERIFIED
            evidence = "Recheck lacks fresh branch, commit or detailed evidence. " + evidence
        return cls(
            repository=repository,
            issue_id=issue_id,
            status=status,
            evidence=evidence or "Issue was not verified.",
            branch=branch,
            revision=revision,
            fresh=fresh,
        )

    def as_payload(self) -> dict[str, object]:
        """Return a bounded receipt that can be persisted with a scan."""

        return {
            "repository": self.repository,
            "issue_id": self.issue_id,
            "status": self.status.value,
            "evidence": self.evidence,
            "branch": self.branch,
            "revision": self.revision,
            "fresh": self.fresh,
        }


@dataclass(frozen=True, slots=True)
class ScanIssueMatch:
    """An Agent's evidence-backed semantic association, not a text similarity rule."""

    repository: str
    issue_id: str
    canonical_issue_id: str
    evidence: str
    branch: str
    revision: str
    fresh: bool = True

    @classmethod
    def from_payload(cls, payload: object) -> ScanIssueMatch | None:
        """Reuse the recheck evidence gate before accepting an identity decision."""

        if not isinstance(payload, dict):
            return None
        fields = cast(dict[str, object], payload)
        target = fields.get("canonical_issue_id")
        if (
            not isinstance(target, str)
            or not target.strip()
            or len(target.strip()) > 100
            or target.strip() == "untracked"
        ):
            return None
        assessment = ScanIssueReview.from_payload({**fields, "status": "open"})
        if assessment is None or assessment.status == IssueReviewStatus.UNVERIFIED:
            return None
        return cls(
            repository=assessment.repository,
            issue_id=assessment.issue_id,
            canonical_issue_id=_text(target, limit=100),
            evidence=assessment.evidence,
            branch=assessment.branch,
            revision=assessment.revision,
        )

    def as_payload(self) -> dict[str, object]:
        """Keep the Agent's identity decision independently of discovery evidence."""

        return {
            "repository": self.repository,
            "issue_id": self.issue_id,
            "canonical_issue_id": self.canonical_issue_id,
            "evidence": self.evidence,
            "branch": self.branch,
            "revision": self.revision,
            "fresh": self.fresh,
        }


@dataclass(frozen=True, slots=True)
class ScanFinding:
    """One evidence-backed finding from the review-only Agent flow."""

    title: str
    severity: str
    repository: str
    impact: str
    trigger: str
    file: str
    line_range: str
    code_snippet: str
    suggestion: str
    root_cause: str = ""
    actual_behavior: str = ""
    acceptance_criteria: tuple[str, ...] = ()
    key_locations: tuple[str, ...] = ()
    validation: str = "Skipped: lightweight review-only mode"
    issue_id: str = "untracked"
    issue_status: IssueStatus = "open"
    pr_url: str | None = None
    jira_draft: JiraBugDraft | None = None
    # Projection only. The Agent cannot supply triage or publication receipts.
    jira_result: ScanJiraResult | None = None
    reopened_in: str | None = None
    rechecked_in: str | None = None

    @classmethod
    def from_payload(cls, payload: object, index: int) -> ScanFinding | None:
        """Convert untrusted Agent JSON into a bounded report value."""

        if not isinstance(payload, dict):
            return None
        values = cast(dict[str, object], payload)
        title = _text(values.get("title"), limit=500)
        if not title:
            return None
        severity = _text(values.get("severity"), default="Low", limit=20)
        if severity not in {"High", "Medium", "Low"}:
            severity = "Low"
        return cls(
            title=title,
            severity=severity,
            repository=_text(values.get("repository"), default="unknown", limit=300),
            impact=_text(values.get("impact"), limit=8_000),
            trigger=_text(values.get("trigger"), limit=8_000),
            file=_text(values.get("file"), limit=1_000),
            line_range=_text(values.get("line_range"), limit=200),
            code_snippet=_text(values.get("code_snippet"), limit=12_000),
            suggestion=_text(values.get("suggestion"), limit=8_000),
            root_cause=_text(values.get("root_cause"), limit=8_000),
            actual_behavior=_text(values.get("actual_behavior"), limit=4_000),
            acceptance_criteria=_string_tuple(
                values.get("acceptance_criteria"), limit=8, item_limit=600
            ),
            key_locations=_string_tuple(values.get("key_locations"), limit=8, item_limit=400),
            validation=_text(
                values.get("validation"),
                default="Skipped: lightweight review-only mode",
                limit=2_000,
            ),
            issue_id=_issue_id(values, index),
            issue_status=normalize_issue_status(values.get("issue_status")),
            pr_url=_optional_url(values.get("pr_url")),
            jira_draft=_jira_draft(values.get("jira_draft")),
        )

    def as_payload(self) -> dict[str, object]:
        """Return the safe JSON shape consumed by persistence and report rendering."""

        payload: dict[str, object] = {
            "title": self.title,
            "severity": self.severity,
            "repository": self.repository,
            "impact": self.impact,
            "trigger": self.trigger,
            "file": self.file,
            "line_range": self.line_range,
            "code_snippet": self.code_snippet,
            "suggestion": self.suggestion,
            "root_cause": self.root_cause,
            "validation": self.validation,
            "issue_id": self.issue_id,
            "issue_status": self.issue_status,
            "pr_url": self.pr_url,
        }
        if self.actual_behavior:
            payload["actual_behavior"] = self.actual_behavior
        if self.acceptance_criteria:
            payload["acceptance_criteria"] = list(self.acceptance_criteria)
        if self.key_locations:
            payload["key_locations"] = list(self.key_locations)
        return payload


def _jira_draft(value: object) -> JiraBugDraft | None:
    if value is None:
        return None
    try:
        return JiraBugDraft.model_validate(value)
    except ValidationError:
        return None


class ScanStageTiming(BaseModel):
    """Wall-clock boundaries recorded by the scan worker."""

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    stage: Literal["review", "report", "publish", "feishu"]
    started_at: AwareDatetime
    finished_at: AwareDatetime | None = None


_STAGE_TIMINGS = TypeAdapter(tuple[ScanStageTiming, ...])


def _read_stage_timings(raw: object) -> tuple[ScanStageTiming, ...]:
    try:
        return _STAGE_TIMINGS.validate_python(raw)
    except ValidationError:
        # Missing or unreadable timing metadata must not hide the original scan.
        return ()


@dataclass(frozen=True, slots=True)
class ScanRun:
    """The state needed for history, report artifacts, and Dashboard display."""

    run_id: str
    state: ScanState
    phase: str
    started_at: datetime
    finished_at: datetime | None
    lookback_days: int
    repositories_scanned: int
    repositories_failed: int
    findings: tuple[ScanFinding, ...] = ()
    failures: tuple[str, ...] = ()
    hook_results: tuple[str, ...] = ()
    html_path: str | None = None
    pdf_path: str | None = None
    issue_reviews: tuple[ScanIssueReview, ...] = ()
    issue_matches: tuple[ScanIssueMatch, ...] = ()
    jira_results: tuple[ScanJiraResult, ...] = ()
    stage_timings: tuple[ScanStageTiming, ...] = ()

    @classmethod
    def start(
        cls, run_id: str, lookback_days: int, *, started_at: datetime | None = None
    ) -> ScanRun:
        """Create a new running receipt before Agent work begins."""

        started_at = started_at or datetime.now(UTC)
        return cls(
            run_id=run_id,
            state=ScanState.RUNNING,
            phase="review",
            started_at=started_at,
            stage_timings=(ScanStageTiming(stage="review", started_at=started_at),),
            finished_at=None,
            lookback_days=lookback_days,
            repositories_scanned=0,
            repositories_failed=0,
        )

    def _closed_timings(self, at: datetime) -> tuple[ScanStageTiming, ...]:
        if not self.stage_timings or self.stage_timings[-1].finished_at is not None:
            return self.stage_timings
        closed = self.stage_timings[-1].model_copy(update={"finished_at": at})
        return (*self.stage_timings[:-1], closed)

    def start_stage(self, stage: Literal["report", "publish", "feishu"], at: datetime) -> ScanRun:
        timing = ScanStageTiming(stage=stage, started_at=at)
        timed = replace(self, stage_timings=(*self._closed_timings(at), timing))
        # Notification can follow a failed scan. Preserve its outcome and failure phase.
        if stage == "feishu":
            return timed
        return replace(timed, state=ScanState.RUNNING, phase=stage, finished_at=None)

    def finish(self, state: ScanState, at: datetime) -> ScanRun:
        return replace(self, state=state, finished_at=at, stage_timings=self._closed_timings(at))

    @property
    def notifying(self) -> bool:
        last = self.stage_timings[-1] if self.stage_timings else None
        return last is not None and last.stage == "feishu" and last.finished_at is None

    @property
    def retryable_findings(self) -> tuple[ScanFinding, ...]:
        """Never retry an unfinished review or an already linked finding."""

        if self.state in {ScanState.RUNNING, ScanState.STOPPED}:
            return ()
        pending = any(item.status in {"failed", "unknown"} for item in self.jira_results)
        if self.state == ScanState.FAILED and self.phase != "publish" and not pending:
            return ()
        if not pending and self.state not in {ScanState.COMPLETED_WITH_FAILURES, ScanState.FAILED}:
            return ()
        linked = {
            (item.repository, item.finding_id)
            for item in self.jira_results
            if item.status in {"created", "existing"}
        }
        return tuple(
            finding
            for finding in self.findings
            if (finding.repository, finding.issue_id) not in linked
            and finding.issue_status == "open"
            and (not finding.jira_result or finding.jira_result.status in {"failed", "unknown"})
        )

    @property
    def duration_seconds(self) -> int | None:
        """Return whole elapsed seconds when the run has finished."""

        if self.finished_at is None:
            return None
        return max(0, int((self.finished_at - self.started_at).total_seconds()))

    @property
    def scan_window(self) -> str:
        """Use the legacy report wording for the configured review window."""

        return f"Last {self.lookback_days} Days"

    def as_payload(self) -> dict[str, object]:
        """Return the owner-only JSON receipt persisted under the Workspace."""

        return {
            "run_id": self.run_id,
            "state": self.state.value,
            "phase": self.phase,
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat() if self.finished_at else None,
            "lookback_days": self.lookback_days,
            "repositories_scanned": self.repositories_scanned,
            "repositories_failed": self.repositories_failed,
            "findings": [
                {**finding.as_payload(), "jira_draft": finding.jira_draft.model_dump()}
                if finding.jira_draft is not None
                else finding.as_payload()
                for finding in self.findings
            ],
            "failures": list(self.failures),
            "hook_results": list(self.hook_results),
            "html_path": self.html_path,
            "pdf_path": self.pdf_path,
            "issue_reviews": [review.as_payload() for review in self.issue_reviews],
            "issue_matches": [match.as_payload() for match in self.issue_matches],
            "jira_results": [result.model_dump() for result in self.jira_results],
            "stage_timings": [entry.model_dump(mode="json") for entry in self.stage_timings],
        }

    @classmethod
    def from_payload(cls, payload: object) -> ScanRun:
        """Load one persisted receipt and reject malformed history entries."""

        if not isinstance(payload, dict):
            raise ValueError("scan receipt must be an object")
        values = cast(dict[str, object], payload)
        state = ScanState(str(values.get("state")))
        raw_findings = values.get("findings", [])
        finding_items = cast(list[object], raw_findings) if isinstance(raw_findings, list) else []
        findings = tuple(
            finding
            for index, item in enumerate(finding_items, start=1)
            if (finding := ScanFinding.from_payload(item, index)) is not None
        )
        raw_reviews = values.get("issue_reviews", [])
        review_items = cast(list[object], raw_reviews) if isinstance(raw_reviews, list) else []
        reviews = tuple(
            review
            for item in review_items
            if (review := ScanIssueReview.from_payload(item)) is not None
        )
        raw_matches = values.get("issue_matches", [])
        match_items = cast(list[object], raw_matches) if isinstance(raw_matches, list) else []
        matches = tuple(
            match
            for item in match_items
            if (match := ScanIssueMatch.from_payload(item)) is not None
        )
        raw_failures = values.get("failures", [])
        failure_items = cast(list[object], raw_failures) if isinstance(raw_failures, list) else []
        raw_hooks = values.get("hook_results", [])
        hook_items = cast(list[object], raw_hooks) if isinstance(raw_hooks, list) else []
        failures = tuple(_text(item, limit=2_000) for item in failure_items)
        hooks = tuple(_text(item, limit=2_000) for item in hook_items)
        return cls(
            run_id=_required_text(values.get("run_id")),
            state=state,
            phase=_required_text(values.get("phase")),
            started_at=_datetime(values.get("started_at")),
            finished_at=_optional_datetime(values.get("finished_at")),
            lookback_days=_integer(values.get("lookback_days"), minimum=1, maximum=365),
            repositories_scanned=_integer(values.get("repositories_scanned"), minimum=0),
            repositories_failed=_integer(values.get("repositories_failed"), minimum=0),
            findings=findings,
            failures=failures,
            hook_results=hooks,
            html_path=_optional_text(values.get("html_path")),
            pdf_path=_optional_text(values.get("pdf_path")),
            issue_reviews=reviews,
            issue_matches=matches,
            jira_results=tuple(
                TypeAdapter(list[ScanJiraResult]).validate_python(values.get("jira_results", []))
            ),
            stage_timings=_read_stage_timings(values.get("stage_timings", [])),
        )


def _text(value: object, default: str = "", limit: int = 4_000) -> str:
    if value is None:
        return default
    return sanitize_output(str(value).strip())[:limit]


def _string_tuple(value: object, *, limit: int, item_limit: int) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    items: list[str] = []
    for raw in cast(list[object] | tuple[object, ...], value):
        if raw is None:
            continue
        cleaned = _text(raw, limit=item_limit)
        if cleaned:
            items.append(cleaned)
        if len(items) >= limit:
            break
    return tuple(items)


def _optional_text(value: object) -> str | None:
    text = _text(value)
    return text or None


def _optional_url(value: object) -> str | None:
    text = _optional_text(value)
    return text if text and text.startswith(("https://", "http://")) else None


def _issue_id(values: dict[str, object], index: int) -> str:
    """Keep legacy deterministic IDs when the Agent does not provide one."""

    supplied = _text(values.get("issue_id") or values.get("id"), limit=100)
    if supplied:
        return supplied
    title = re.sub(
        r"[^a-z0-9]+",
        "-",
        _text(values.get("title"), limit=500).lower(),
    ).strip("-")
    trigger_hash = hashlib.sha256(
        sanitize_output(_text(values.get("trigger"), limit=8_000)).encode("utf-8")
    ).hexdigest()[:12]
    identity = "|".join(
        (
            _text(values.get("repository"), default="unknown", limit=300),
            _text(values.get("file"), limit=1_000),
            title,
            _text(values.get("severity"), default="Low", limit=20),
            trigger_hash,
        )
    )
    if not identity.strip("|"):
        return f"finding-{index}"
    return f"ISSUE-{hashlib.sha256(identity.encode('utf-8')).hexdigest()[:10]}"


def _required_text(value: object) -> str:
    text = _text(value, limit=500)
    if not text:
        raise ValueError("scan receipt contains an empty text field")
    return text


def _integer(value: object, *, minimum: int, maximum: int | None = None) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise ValueError("scan receipt contains an invalid integer")
    if maximum is not None and value > maximum:
        raise ValueError("scan receipt contains an out-of-range integer")
    return value


def _datetime(value: object) -> datetime:
    parsed = _optional_datetime(value)
    if parsed is None:
        raise ValueError("scan receipt contains an invalid timestamp")
    return parsed


def _optional_datetime(value: object) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("scan receipt contains an invalid timestamp")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("scan receipt contains an invalid timestamp") from exc
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
