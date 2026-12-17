"""Recheck policy and history projections without rewriting discovery receipts."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import cast

from lumon.scan.matching import IssueKey, canonical_issue, issue_aliases
from lumon.scan.model import (
    IssueReviewStatus,
    IssueStatus,
    ScanFinding,
    ScanIssueMatch,
    ScanIssueReview,
    ScanJiraResult,
    ScanRun,
    ScanState,
    normalize_issue_status,
)


def latest_findings(runs: tuple[ScanRun, ...]) -> tuple[ScanFinding, ...]:
    """Deduplicate known issues independently of the new-change lookback window."""

    latest: dict[tuple[str, str], ScanFinding] = {}
    for run in sorted(runs, key=lambda item: item.started_at, reverse=True):
        if run.state in {ScanState.RUNNING, ScanState.FAILED, ScanState.STOPPED}:
            continue
        for finding in run.findings:
            latest.setdefault((finding.repository, finding.issue_id), finding)
    # shortcut: legacy untracked occurrences stay unchanged until they have stable issue IDs.
    return tuple(
        finding for finding in latest.values() if finding.issue_id.strip() not in {"", "untracked"}
    )


def unresolved_legacy(runs: tuple[ScanRun, ...], current: ScanRun) -> tuple[ScanFinding, ...]:
    """Count each projected historical issue once, excluding this scan's discoveries."""

    previous = tuple(run for run in runs if run.run_id != current.run_id)
    active = next((run for run in runs if run.run_id == current.run_id), current)
    new = {(item.repository, item.issue_id) for item in active.findings}
    tracked = tuple(
        item
        for item in latest_findings(previous)
        if item.issue_status == "open" and (item.repository, item.issue_id) not in new
    )
    untracked = tuple(
        item
        for run in previous
        if run.state not in {ScanState.RUNNING, ScanState.FAILED, ScanState.STOPPED}
        for item in run.findings
        if item.issue_id == "untracked" and item.issue_status == "open"
    )
    return tracked + untracked


def review_existing_issues(
    payload: object,
    existing: tuple[ScanFinding, ...],
    findings: tuple[ScanFinding, ...],
    *,
    failed: bool,
    branches: Mapping[str, str],
    matches: tuple[ScanIssueMatch, ...] = (),
) -> tuple[ScanIssueReview, ...]:
    """Require evidence for non-ignored issues; ignored identities remain matchable."""

    items = cast(list[object], payload) if isinstance(payload, list) else []
    grouped: dict[tuple[str, str], list[ScanIssueReview]] = {}
    for item in items:
        if (review := ScanIssueReview.from_payload(item)) is not None:
            grouped.setdefault((review.repository, review.issue_id), []).append(review)
    aliases = issue_aliases(matches)
    ignored = {
        canonical_issue((finding.repository, finding.issue_id), aliases)
        for finding in existing
        if finding.issue_status.strip().lower() in {"ignored", "ignore"}
    }
    discovered = {
        canonical_issue((finding.repository, finding.issue_id), aliases) for finding in findings
    }
    known = {(finding.repository, finding.issue_id) for finding in existing}
    for match in matches:
        source = (match.repository, match.issue_id)
        target = (match.repository, match.canonical_issue_id)
        if source not in known or source == target:
            discovered.add(canonical_issue(source, aliases))
    reviews: list[ScanIssueReview] = []
    for finding in existing:
        key = (finding.repository, finding.issue_id)
        if canonical_issue(key, aliases) in ignored:
            continue
        candidates = grouped.get(key, [])
        if failed or len(candidates) != 1:
            reason = "Scan failed." if failed else "Missing or duplicate issue recheck."
            reviews.append(
                ScanIssueReview(
                    repository=finding.repository,
                    issue_id=finding.issue_id,
                    status=IssueReviewStatus.UNVERIFIED,
                    evidence=reason,
                )
            )
            continue
        review = candidates[0]
        if (
            review.status != IssueReviewStatus.UNVERIFIED
            and branches.get(review.repository) != review.branch
        ):
            review = replace(
                review,
                status=IssueReviewStatus.UNVERIFIED,
                evidence="Recheck did not inspect the repository's configured branch.",
            )
        if (
            review.status == IssueReviewStatus.RESOLVED
            and canonical_issue(key, aliases) in discovered
        ):
            review = replace(
                review,
                status=IssueReviewStatus.UNVERIFIED,
                evidence="Issue is also reported as an active finding; resolution rejected.",
            )
        reviews.append(review)
    return _consistent_reviews(tuple(reviews), aliases)


def _consistent_reviews(
    reviews: tuple[ScanIssueReview, ...], aliases: Mapping[IssueKey, IssueKey]
) -> tuple[ScanIssueReview, ...]:
    incomplete = {
        canonical_issue((review.repository, review.issue_id), aliases)
        for review in reviews
        if review.status != IssueReviewStatus.RESOLVED
    }
    return tuple(
        replace(
            review,
            status=IssueReviewStatus.UNVERIFIED,
            evidence=(
                "An equivalent issue has an open or unverified assessment; resolution rejected."
            ),
        )
        if review.status == IssueReviewStatus.RESOLVED
        and canonical_issue((review.repository, review.issue_id), aliases) in incomplete
        else review
        for review in reviews
    )


def with_issue_reviews(runs: tuple[ScanRun, ...]) -> tuple[ScanRun, ...]:
    """Project latest verified status and detailed check evidence onto issue history."""

    finished = tuple(
        run
        for run in sorted(runs, key=lambda item: item.started_at)
        if run.state not in {ScanState.RUNNING, ScanState.STOPPED}
    )
    matches = tuple(
        match for run in finished if run.state != ScanState.FAILED for match in run.issue_matches
    )
    aliases = issue_aliases(matches)
    history: dict[IssueKey, _IssueHistory] = {}
    for run in finished:
        _apply_run(history, aliases, run)
    for match in matches:
        key = canonical_issue((match.repository, match.issue_id), aliases)
        if key in history:
            identity = f"Semantic identity: {match.issue_id} -> {key[1]}"
            history[key].notes += f"\n{identity}\n{match.evidence}"

    def project(finding: ScanFinding) -> ScanFinding:
        key = canonical_issue((finding.repository, finding.issue_id), aliases)
        if key not in history or finding.issue_id in {"", "untracked"}:
            return finding
        return history[key].project(finding, key[1])

    return tuple(replace(run, findings=tuple(map(project, run.findings))) for run in runs)


@dataclass(slots=True)
class _IssueHistory:
    status: IssueStatus = "open"
    notes: str = ""
    reopened_in: str | None = None
    rechecked_in: str | None = None
    jira: ScanJiraResult | None = None

    def discover(self, finding: ScanFinding, run_id: str) -> None:
        if self.status == "ignored":
            return
        self.transition(normalize_issue_status(finding.issue_status), run_id)

    def transition(self, status: IssueStatus, run_id: str) -> None:
        if self.status == "resolved" and status == "open":
            self.reopened_in = run_id
        elif status != "open":
            self.reopened_in = None
        self.status = status

    def assess(self, review: ScanIssueReview, run: ScanRun) -> None:
        if review.status != IssueReviewStatus.UNVERIFIED:
            self.rechecked_in = run.run_id
            if self.status != "ignored":
                self.transition(
                    "resolved" if review.status == IssueReviewStatus.RESOLVED else "open",
                    run.run_id,
                )
        self.notes = (
            f"Latest issue recheck: {run.started_at.isoformat()} (scan {run.run_id})\n"
            f"Outcome: {review.status.value}\nBranch: {review.branch or 'unverified'}\n"
            f"Commit: {review.revision or 'unverified'}\n{review.evidence}"
        )

    def project(self, finding: ScanFinding, canonical_id: str) -> ScanFinding:
        notes = [finding.validation]
        if self.reopened_in:
            notes.append(f"Reopened in scan {self.reopened_in} after a previous resolution.")
        if self.notes:
            notes.append(self.notes.strip())
        return replace(
            finding,
            issue_id=canonical_id,
            issue_status=self.status,
            validation="\n\n".join(notes),
            jira_result=self.jira,
            reopened_in=self.reopened_in,
            rechecked_in=self.rechecked_in,
        )


def _apply_run(
    history: dict[IssueKey, _IssueHistory], aliases: Mapping[IssueKey, IssueKey], run: ScanRun
) -> None:
    if run.state != ScanState.FAILED:
        for finding in run.findings:
            key = canonical_issue((finding.repository, finding.issue_id), aliases)
            history.setdefault(key, _IssueHistory()).discover(finding, run.run_id)
        for result in run.jira_results:
            key = canonical_issue((result.repository, result.finding_id), aliases)
            if key in history:
                history[key].jira = result

    # Failed scans can explain a blocked recheck, but cannot certify a state change.
    for review in run.issue_reviews:
        if run.state == ScanState.FAILED and review.status != IssueReviewStatus.UNVERIFIED:
            continue
        key = canonical_issue((review.repository, review.issue_id), aliases)
        if key in history:
            history[key].assess(review, run)
