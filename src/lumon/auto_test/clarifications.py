"""Check Jira replies before acquiring another Auto Test run."""

import json
from dataclasses import dataclass
from hashlib import sha256

from lumon.auto_test.config import AutoTestSettings, jira_status_matches
from lumon.auto_test.diagnostics import TestRedactor, redact_diagnostic
from lumon.auto_test.jira import JiraIssue, TestJira, allow_status_retest, question_replies
from lumon.auto_test.model import JiraInquiry, JiraReply, TestRun
from lumon.auto_test.store import RunStore


@dataclass(frozen=True)
class Answered:
    run: TestRun
    status: str
    issue: JiraIssue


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


async def _eligible(gateway: TestJira, run: TestRun, settings: AutoTestSettings) -> str | None:
    status = await gateway.issue_status(run.issue_key)
    if jira_status_matches(status, settings.qa_status) or jira_status_matches(
        status, settings.done_status
    ):
        return None
    # Only an existing block can relax the status filter. A returned card must match the full JQL.
    if jira_status_matches(status, settings.blocked_status):
        settings = settings.model_copy(
            update={"trigger_jql": allow_status_retest(settings.trigger_jql, status)}
        )
    key = await gateway.candidate(settings, frozenset(), run.issue_key)
    return status if key == run.issue_key else None


async def check_answers(
    gateway: TestJira,
    store: RunStore,
    settings: AutoTestSettings,
    run: TestRun,
    redact: TestRedactor,
) -> Answered | None:
    inquiry = run.inquiry
    if not inquiry or not run.waiting_for_reply:
        return None
    replies = await _replies(gateway, run, redact)
    digest = sha256(json.dumps(replies, sort_keys=True).encode()).hexdigest()
    if not replies or digest == inquiry.reviewed_digest:
        return None
    history = _history(store, run)
    if any(thread.reviewed_digest == digest for thread in history):
        return None
    status = await _eligible(gateway, run, settings)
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
    # Do not consume a batch if the card or its replies changed while loading context.
    if replies != await _replies(gateway, run, redact):
        return None
    if await _eligible(gateway, run, settings) != status:
        return None
    updated = run.model_copy(update={"inquiry": reviewed})
    store.save(updated)
    return Answered(updated, status, issue)
