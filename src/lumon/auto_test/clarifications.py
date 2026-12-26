"""Check Jira replies before acquiring another Auto Test run."""

import json
from dataclasses import dataclass
from hashlib import sha256
from uuid import UUID

from lumon.auto_test.config import AutoTestSettings, jira_status_matches
from lumon.auto_test.diagnostics import TestRedactor, redact_diagnostic
from lumon.auto_test.jira import (
    JiraError,
    JiraIssue,
    TestJira,
    allow_status_retest,
    question_replies,
)
from lumon.auto_test.model import JiraInquiry, JiraReply, RetestClaim, TestRun
from lumon.auto_test.store import RunStore


@dataclass(frozen=True)
class Answered:
    run: TestRun
    status: str
    issue: JiraIssue
    reviewed: JiraInquiry
    pending_id: UUID | None


def _digest(replies: dict[str, str]) -> str:
    return sha256(json.dumps(replies, sort_keys=True).encode()).hexdigest()


def _recover_source(store: RunStore, latest: TestRun, previous: TestRun | None) -> TestRun | None:
    """Prove the worker exited before the Agent was dispatched."""
    if (
        not latest.answered_run_id
        or latest.pilot
        or latest.report
        or latest.results
        or latest.artifacts
        or latest.inquiry
        or store.stopping(latest.run_id)
    ):
        return None
    stages = tuple(t.stage for t in latest.stage_timings)
    if (
        latest.status == "interrupted"
        and latest.phase == "preparing"
        and latest.jira.qa_claim_status == "confirmed"
        and stages == ("preflight", "claiming", "preparing")
    ):
        source = store.load(latest.answered_run_id)
        if not source.retest_claim or source.retest_claim.run_id != latest.run_id:
            return None
    elif (
        previous
        and previous.run_id == latest.answered_run_id
        and _legacy_login_failure(latest, previous)
    ):
        source = previous
    else:
        return None
    if (
        not source.waiting_for_reply
        or latest.workspace_id != source.workspace_id
        or latest.jira_site != source.jira_site
        or latest.issue_key != source.issue_key
        or latest.reply_round != source.reply_round + 1
    ):
        return None
    return source


def _legacy_login_failure(latest: TestRun, source: TestRun) -> bool:
    # Older versions consumed the answer before checking the local Codex session.
    inquiry = source.inquiry
    return bool(
        inquiry
        and inquiry.replies
        and inquiry.reviewed_digest == _digest({r.comment_id: r.body for r in inquiry.replies})
        and latest.status == "blocked"
        and latest.phase == "finished"
        and latest.jira.qa_claim_status == "none"
        and tuple(t.stage for t in latest.stage_timings) == ("preflight",)
        and latest.detail == "Install and sign in to Codex CLI."
    )


def _history(store: RunStore, run: TestRun) -> tuple[JiraInquiry, ...]:
    # Each receipt owns one thread. Follow only this issue's automatic retest chain.
    threads: list[JiraInquiry] = []
    seen = {run.run_id}
    previous_id = run.answered_run_id
    while previous_id and previous_id not in seen:
        previous = store.load(previous_id)
        if (
            previous.workspace_id != run.workspace_id
            or previous.jira_site != run.jira_site
            or previous.issue_key != run.issue_key
            or not previous.inquiry
            or not previous.inquiry.replies
        ):
            break
        threads.append(previous.inquiry)
        seen.add(previous_id)
        previous_id = previous.answered_run_id
    return tuple(reversed(threads))


async def _replies(gateway: TestJira, run: TestRun, redact: TestRedactor) -> dict[str, str]:
    return {
        reply.identifier: redact_diagnostic(reply.body, redact)
        for reply in await question_replies(gateway, run)
    }


async def _eligible(
    gateway: TestJira, run: TestRun, settings: AutoTestSettings, *, pending: bool
) -> str | None:
    status = await gateway.issue_status(run.issue_key)
    in_qa = jira_status_matches(status, settings.qa_status)
    if jira_status_matches(status, settings.done_status) or (in_qa and not pending):
        return None
    # Keep the full JQL except for a verified block or our own unresolved claim.
    if in_qa or jira_status_matches(status, settings.blocked_status):
        settings = settings.model_copy(
            update={"trigger_jql": allow_status_retest(settings.trigger_jql, status)}
        )
    key = await gateway.candidate(settings, frozenset(), run.issue_key)
    return status if key == run.issue_key else None


async def check_answers(
    gateway: TestJira,
    store: RunStore,
    settings: AutoTestSettings,
    latest: TestRun,
    redact: TestRedactor,
    *,
    previous: TestRun | None = None,
) -> Answered | None:
    run = latest if latest.waiting_for_reply else _recover_source(store, latest, previous)
    if not run or not run.inquiry:
        return None
    inquiry = run.inquiry
    replies = await _replies(gateway, run, redact)
    digest = _digest(replies)
    if not replies or (digest == inquiry.reviewed_digest and run.run_id == latest.run_id):
        return None
    history = _history(store, run)
    if any(thread.reviewed_digest == digest for thread in history):
        return None
    pending = run.retest_claim
    if pending and (pending.digest != digest or pending.qa_status != settings.qa_status):
        pending = None
    if pending:
        resuming = latest.status == "interrupted" and pending.run_id == latest.run_id
        if not resuming and (store.directory(pending.run_id) / "run.json").exists():
            # Only a verified interruption permits replacing an existing receipt.
            return None
    status = await _eligible(gateway, run, settings, pending=pending is not None)
    if status is None:
        return None
    reviewed = inquiry.model_copy(
        update={
            "reviewed_digest": digest,
            "replies": tuple(
                JiraReply(comment_id=identifier, body=body) for identifier, body in replies.items()
            ),
        }
    )
    issue = await gateway.issue(
        run.issue_key, answers=run.answers, clarifications=(*history, reviewed)
    )
    return Answered(run, status, issue, reviewed, pending.run_id if pending else None)


async def claim_retest(
    gateway: TestJira,
    store: RunStore,
    settings: AutoTestSettings,
    answer: Answered,
    run_id: UUID,
    redact: TestRedactor,
) -> TestRun | None:
    """Revalidate after login and persist the intent only when Jira is about to be written."""
    source = answer.run
    replies = await _replies(gateway, source, redact)
    if _digest(replies) != answer.reviewed.reviewed_digest:
        return None
    status = await _eligible(gateway, source, settings, pending=answer.pending_id is not None)
    if status != answer.status:
        return None
    intent = RetestClaim(
        run_id=run_id, digest=answer.reviewed.reviewed_digest, qa_status=settings.qa_status
    )
    pending = source.model_copy(update={"retest_claim": intent})
    written = False

    def save_intent() -> None:
        nonlocal written
        store.save(pending)
        written = True

    try:
        await gateway.start_testing(
            source.issue_key,
            settings.qa_status,
            expected_status=status,
            allow_in_qa=answer.pending_id is not None,
            before_transition=save_intent,
        )
    except JiraError as exc:
        if exc.rejected and written:
            store.save(source.model_copy(update={"retest_claim": None}))
        raise
    return pending.model_copy(update={"inquiry": answer.reviewed})
