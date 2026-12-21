"""Check Jira replies before acquiring another Auto Test run."""

import json
import re
from dataclasses import dataclass
from hashlib import sha256

from lumon.auto_test.config import AutoTestSettings, jira_status_matches
from lumon.auto_test.diagnostics import TestRedactor, redact_diagnostic
from lumon.auto_test.jira import JiraIssue, TestJira, allow_status_retest, question_replies
from lumon.auto_test.model import JiraAnswer, TestRun
from lumon.auto_test.store import RunStore


@dataclass(frozen=True)
class Answered:
    run: TestRun
    status: str
    issue: JiraIssue


def _answers(questions: tuple[str, ...], replies: dict[str, str]) -> dict[int, JiraAnswer]:
    # Only explicitly numbered replies trigger a claim. The Agent evaluates their substance.
    answers: dict[int, JiraAnswer] = {}
    for identifier, body in replies.items():
        for match in re.finditer(r"(?im)^[ \t]*Q([1-3])[ \t]*[:：][ \t]*(.*)$", body):
            number = int(match[1])
            quote = match[2].strip()
            if number > len(questions):
                continue
            if not quote or len(quote) > 1200 or "[REDACTED]" in quote:
                answers.pop(number, None)
                continue
            answers[number] = JiraAnswer(
                question=questions[number - 1], quote=quote, comment_id=identifier
            )
    return answers


async def _replies(gateway: TestJira, run: TestRun, redact: TestRedactor) -> dict[str, str]:
    return {
        reply.identifier: redact_diagnostic(reply.body, redact)
        for reply in await question_replies(gateway, run)
    }


async def _eligible(gateway: TestJira, run: TestRun, settings: AutoTestSettings) -> str | None:
    status = await gateway.issue_status(run.issue_key)
    if not jira_status_matches(status, settings.blocked_status):
        return None
    scoped = settings.model_copy(
        update={"trigger_jql": allow_status_retest(settings.trigger_jql, status)}
    )
    key = await gateway.candidate(scoped, frozenset(), run.issue_key)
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
    if not await _eligible(gateway, run, settings):
        return None
    answers = _answers(inquiry.questions, replies)
    issue = None
    if len(answers) == len(inquiry.questions):
        issue = await gateway.issue(
            run.issue_key, answers=(*run.answers, *(answers[i] for i in sorted(answers)))
        )
    # A correction or status change during review invalidates this decision.
    if replies != await _replies(gateway, run, redact):
        return None
    status = await _eligible(gateway, run, settings)
    if status is None:
        return None
    if issue is not None:
        return Answered(run, status, issue)
    missing = [f"Q{i}" for i in range(1, len(inquiry.questions) + 1) if i not in answers]
    remind = bool(answers) and bool(missing) and not inquiry.reminder_sent
    # Reserve the single reminder before the write, even on a lost Jira response.
    updated = inquiry.model_copy(
        update={
            "reviewed_digest": digest,
            "reminder_sent": inquiry.reminder_sent or remind,
        }
    )
    store.save(run.model_copy(update={"inquiry": updated}))
    if remind:
        label = "Please complete the missing answers"
        if run.summary and run.summary.language != "en":
            label = "請補充回答" if run.summary.language == "zh-Hant" else "请补充回答"
        await gateway.write_comment(
            run.issue_key,
            f"{label} {'、'.join(missing)}.\n\nLumon Auto Test follow-up {run.run_id}",
            parent_id=run.jira.blocker_comment_id or run.jira.comment_id,
        )
    return None
