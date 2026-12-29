"""Jira reads and verified publication to one source issue through TWG."""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

from PIL import Image

from lumon.auto_test.config import AutoTestSettings, jira_status_matches
from lumon.auto_test.diagnostics import Redact, TestRedactor, redact_diagnostic
from lumon.auto_test.jira_media import PreviewError, embed
from lumon.auto_test.jira_reference import MAX_REFERENCE_BYTES, REFERENCE_SUFFIXES, read_reference
from lumon.auto_test.jira_report import (
    case_previews,
    previews,
    question_body,
    questions_match,
    report,
)
from lumon.auto_test.jira_report import comment_body as comment_body
from lumon.auto_test.model import ISSUE_PATTERN, Artifact, JiraAnswer, JiraInquiry, TestRun
from lumon.auto_test.store import RunStore
from lumon.errors import PreflightError
from lumon.tools.jira_delivery import split_jql
from lumon.tools.safety import sanitize_output
from lumon.tools.twg_jira import run_twg_jira

_OBJECT_ID = re.compile(r"^[a-zA-Z0-9:/_.-]{1,240}$")
_AUTH_ERRORS = {"AUTH_INVALID", "AUTH_REQUIRED", "AUTH_MISSING", "AUTH_EXPIRED"}
_RESULT_MARKER = re.compile(r"^(?:#+\s*)?Lumon Auto Test run [0-9a-f-]{36}\b", re.M)
_QUESTION_MARKER = re.compile(r"^Lumon Auto Test questions ([0-9a-f-]{36})\b", re.M)
_BLOCKER_MARKER = "Lumon Auto Test blocker"
_BLOCKER_LABEL = re.compile(
    r"^[ \t]*(?:#{1,6}[ \t]*)?(?:\*\*|__)?"
    r"(?:blocker|blocked|阻塞原因|阻塞|阻擋|阻挡)(?:\*\*|__)?[ \t]*(?:[:：]|$)",
    re.I | re.M,
)
_JQL_QUOTED = r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')"""
_JQL_VALUE = rf"(?:{_JQL_QUOTED}|[A-Za-z0-9_][A-Za-z0-9_.-]*)"
_JQL_STATUS = (
    rf"(?<![\w.])status\s*(?:=\s*{_JQL_VALUE}(?![\w.(])"
    rf"|in\s*\(\s*{_JQL_VALUE}(?:\s*,\s*{_JQL_VALUE})*\s*\))"
)
_JQL_STATUS_TOKEN = re.compile(rf"(?P<quoted>{_JQL_QUOTED})|(?P<status>{_JQL_STATUS})", re.I)


class JiraError(PreflightError):
    def __init__(self, message: str, *, rejected: bool = False) -> None:
        super().__init__(message)
        self.rejected = rejected


@dataclass(frozen=True, slots=True)
class JiraIssue:
    key: str
    title: str
    evidence: str
    references: tuple[str, ...] = ()
    unread_attachments: tuple[str, ...] = ()
    answers: tuple[JiraAnswer, ...] = ()
    clarifications: tuple[JiraInquiry, ...] = ()


class TestJira:
    def __init__(self, site: str, binary: str = "twg") -> None:
        self.site = site
        self.binary = binary

    async def candidate(
        self, settings: AutoTestSettings, claimed: frozenset[str], issue_key: str | None = None
    ) -> str | None:
        excluded: frozenset[str] = frozenset()
        limit = 50 if claimed else 1
        while True:
            query = eligible_query(settings, excluded, issue_key)
            reply = await self._call(
                "query", "--jql", query, "--fields", "summary", "--first", str(limit)
            )
            issues = _records(_object(reply.get("data")).get("issues"))
            keys = tuple(_issue_key(item.get("key")) for item in issues)
            if len(keys) > limit or any(
                key.rsplit("-", 1)[0] != settings.jira_project
                or key in excluded
                or (issue_key is not None and key != issue_key)
                for key in keys
            ):
                raise JiraError(
                    "Jira returned an Auto Test candidate outside the configured scope."
                )
            candidate = next((key for key in keys if key not in claimed), None)
            if candidate is not None or len(keys) < limit:
                return candidate
            # TWG search omits paging metadata. Exclude only matching issues from this poll.
            excluded = excluded.union(keys)

    async def issue(
        self,
        key: str,
        *,
        answers: tuple[JiraAnswer, ...] = (),
        clarifications: tuple[JiraInquiry, ...] = (),
    ) -> JiraIssue:
        item = await self._get(key, "--full")
        title = sanitize_output(_text(item.get("summary")))[:500]
        description = _text(item.get("description"))
        # On retest, only the verified question thread may supply replies.
        comments = (
            _text(row.get("body")).strip()
            for row in await self.comments(key)
            if not (answers or clarifications) or row.get("parentId") is None
        )
        bodies = [body for body in comments if not _generated_comment(body)]
        evidence = assemble_evidence(title, description, bodies)
        files = item.get("attachment", item.get("attachments", []))
        references, unread = await self._read_references(_records(files) if files else [])
        return JiraIssue(
            key,
            title or key,
            evidence,
            references=references,
            unread_attachments=unread,
            answers=answers,
            clarifications=clarifications,
        )

    async def _read_references(
        self, attachments: list[dict[str, object]]
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        found: list[str] = []
        unread: list[str] = []
        attempts = 0
        for attachment in attachments[:40]:
            name = sanitize_output(str(attachment.get("filename", "Attachment")))[:200]
            suffix = Path(name).suffix.lower()
            identifier, size = str(attachment.get("id", "")), attachment.get("size")
            if (
                suffix not in REFERENCE_SUFFIXES
                or not identifier.isdecimal()
                or not isinstance(size, int)
                or not 0 < size <= MAX_REFERENCE_BYTES
                or attempts >= 4
            ):
                unread.append(name)
                continue
            attempts += 1
            try:
                with TemporaryDirectory(prefix="lumon-jira-reference-") as directory:
                    path = Path(directory) / f"reference{suffix}"
                    await self._call(
                        "attachment",
                        "download",
                        "--attachment-id",
                        identifier,
                        "--output-path",
                        str(path),
                    )
                    if path.stat().st_size != size:
                        raise PreflightError("Jira reference size did not match its metadata.")
                    contents = await asyncio.to_thread(read_reference, path)
            except (PreflightError, OSError, ValueError):
                unread.append(name)
                continue
            if contents.strip():
                found.append(f"{name}\n{sanitize_output(contents)}")
            else:
                unread.append(name)
        return tuple(found), tuple(unread)

    async def _get(self, key: str, *options: str) -> dict[str, object]:
        data = await self._call("get", key, *options)
        values = _records(data.get("data"))
        if len(values) != 1 or values[0].get("key") != key:
            raise JiraError("Unable to verify the selected Jira issue.")
        return values[0]

    async def issue_status(self, key: str) -> str:
        status = _object((await self._get(key, "--fields", "status")).get("status"))
        name = status.get("name")
        if not isinstance(name, str) or not name.strip():
            raise JiraError("Jira did not return the issue status.")
        return name

    async def start_testing(
        self,
        key: str,
        qa_status: str,
        *,
        allow_in_qa: bool = False,
        expected_status: str | None = None,
        before_transition: Callable[[], None] | None = None,
    ) -> None:
        current = await self.issue_status(key)
        if expected_status is not None and current != expected_status:
            raise JiraError("Jira status changed after answer review.", rejected=True)
        if jira_status_matches(current, qa_status):
            if allow_in_qa:
                return
            raise JiraError(f"The Jira issue is already {qa_status}.", rejected=True)
        await self._transition_to(key, current, qa_status, before_transition=before_transition)

    async def finish_testing(self, key: str, *, qa_status: str, target: str) -> None:
        current = await self.issue_status(key)
        if jira_status_matches(current, target):
            return
        if not jira_status_matches(current, qa_status):
            raise JiraError(f"The Jira issue is no longer in {qa_status}.", rejected=True)
        await self._transition_to(key, current, target)

    async def _transition_to(
        self,
        key: str,
        current: str,
        target: str,
        *,
        before_transition: Callable[[], None] | None = None,
    ) -> None:
        response = await self._call("transition", "--id", key)
        transitions = _records(_object(response.get("data")).get("transitions"))
        matches = [item for item in transitions if jira_status_matches(item.get("toName"), target)]
        if len(matches) > 1:
            raise JiraError(f"Jira offered multiple transitions to {target}.", rejected=True)
        transition_id = _matching_id(matches)
        if transition_id is None:
            raise JiraError(f"Jira did not offer a transition to {target}.", rejected=True)
        if matches[0].get("requirements"):
            raise JiraError(
                f"The transition to {target} requires additional fields.", rejected=True
            )
        if await self.issue_status(key) != current:
            raise JiraError("The Jira issue status changed before the transition.", rejected=True)
        if before_transition is not None:
            before_transition()
        await self._call("transition", "--id", key, "--transition-id", transition_id)
        try:
            actual = await self.issue_status(key)
        except JiraError as exc:
            # A rejected read after the write is not a rejected transition.
            raise JiraError(f"The Jira transition to {target} could not be verified.") from exc
        if not jira_status_matches(actual, target):
            raise JiraError(f"The Jira transition to {target} could not be verified.")

    async def attachments(self, key: str) -> list[dict[str, object]]:
        response = await self._call("attachment", "query", "--issue-id", key)
        return _records(response.get("data"))

    async def comments(self, key: str) -> list[dict[str, object]]:
        comments: list[dict[str, object]] = []
        cursor = ""
        for _ in range(20):
            paging = ("--after", cursor) if cursor else ()
            response = await self._call(
                "comment", "query", "--issue-id", key, "--first", "50", *paging
            )
            items = _records(response.get("data"))
            comments.extend(items)
            info = _object(response.get("pageInfo"), allow_none=True)
            if info.get("hasNextPage") is not True:
                if not info and len(items) >= 50:
                    raise JiraError("Jira comment history could not be read completely.")
                return comments
            next_cursor = info.get("nextCursor", info.get("endCursor"))
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor == cursor:
                raise JiraError("Jira comment history returned an invalid page cursor.")
            cursor = next_cursor
        raise JiraError("Jira comment history exceeds the reconciliation limit.")

    async def upload(self, key: str, path: Path) -> None:
        await self._call(
            "attachment", "upload", "--issue-id", key, "--file", str(path), timeout=180
        )

    async def write_comment(
        self,
        key: str,
        body: str,
        *,
        comment_id: str | None = None,
        parent_id: str | None = None,
    ) -> None:
        if parent_id is not None and comment_id is not None:
            raise JiraError("A Jira reply cannot edit an existing comment.")
        command = ("update", "--id", comment_id) if comment_id else ("create",)
        reply = ("--parent-id", parent_id) if parent_id else ()
        await self._call(
            "comment",
            *command,
            "--issue-id",
            key,
            *reply,
            "--body-format",
            "markdown",
            "--body",
            body,
        )

    async def _call(self, *arguments: str, timeout: float = 30) -> dict[str, object]:
        try:
            async with asyncio.timeout(timeout):
                code, payload = await run_twg_jira(
                    self.binary,
                    "workitem",
                    *arguments,
                    site=self.site,
                    environment=dict(os.environ, TWG_AGENT_DEFAULTS="1"),
                    max_bytes=4 * 1024 * 1024,
                )
                return _read_reply(code, payload)
        except (TimeoutError, ValueError, OSError) as exc:
            raise JiraError("TWG could not complete the Auto Test Jira request.") from exc


def eligible_query(
    settings: AutoTestSettings, claimed: frozenset[str], issue_key: str | None
) -> str:
    predicate, sort = split_jql(settings.trigger_jql)
    if not predicate or not settings.jira_project:
        raise JiraError("Configure a Jira project and Auto Test JQL.")
    query = f"({predicate}) AND project = {settings.jira_project}"
    if issue_key is not None:
        query += f" AND key = {_issue_key(issue_key)}"
    if claimed:
        query += " AND key NOT IN (" + ", ".join(_issue_key(key) for key in sorted(claimed)) + ")"
    query = f"{query} {sort}".strip()
    if len(query) > 8000:
        raise JiraError("Auto Test JQL and previous claims exceed the query length limit.")
    return query


def allow_status_retest(jql: str, current_status: str) -> str:
    """Permit the verified status while preserving the other JQL conditions."""
    predicate, sorting = split_jql(jql)
    quoted_status = json.dumps(current_status, ensure_ascii=False)

    def widen(match: re.Match[str]) -> str:
        status = match.group("status")
        return f"({status} OR status = {quoted_status})" if status is not None else match.group(0)

    return f"{_JQL_STATUS_TOKEN.sub(widen, predicate)} {sorting}".strip()


def _read_reply(returncode: int, payload: bytes) -> dict[str, object]:
    response = _object(json.loads(payload))
    error = _object(response.get("error"), allow_none=True)
    code = error.get("code")
    if isinstance(code, str) and code in _AUTH_ERRORS:
        raise JiraError(f"TWG Jira authentication needs attention ({code}).", rejected=True)
    if returncode != 0 or response.get("ok") is False or response.get("errors"):
        status = error.get("status", error.get("statusCode"))
        rejected = str(status) in {"400", "401", "403", "404", "413", "415", "422", "429"}
        hint = f" (HTTP {status})" if rejected else ""
        raise JiraError(
            f"Jira rejected or did not confirm the Auto Test request{hint}.", rejected=rejected
        )
    return response


def _issue_key(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(ISSUE_PATTERN, value):
        raise JiraError("Invalid Jira issue key in the Auto Test queue.")
    return value


def _object(value: object, *, allow_none: bool = False) -> dict[str, object]:
    if value is None and allow_none:
        return {}
    if not isinstance(value, dict):
        raise JiraError("TWG returned an invalid Jira response.")
    return cast(dict[str, object], value)


def _records(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        raise JiraError("TWG returned an incomplete Jira result list.")
    return [_object(item) for item in cast(list[object], value)]


def _text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(_text(item) for item in cast(list[object], value))
    if isinstance(value, dict):
        item = cast(dict[str, object], value)
        if item.get("type") == "mention":
            attrs = item.get("attrs")
            return (
                _text(cast(dict[str, object], attrs).get("text")) if isinstance(attrs, dict) else ""
            )
        return _text(item.get("text", item.get("body", item.get("content", item.get("comments")))))
    return ""


def _matching_id(items: list[dict[str, object]]) -> str | None:
    if not items:
        return None
    item_id = items[0].get("id")
    if (
        len(items) != 1
        or not isinstance(item_id, (str, int))
        or not _OBJECT_ID.fullmatch(str(item_id))
    ):
        raise JiraError("Jira returned ambiguous Auto Test publication records.")
    return str(item_id)


type _CaptureKey = tuple[str | None, str | None, int | None, int | None, str | None]


def _capture_key(file: Artifact) -> _CaptureKey:
    return (file.platform, file.target, file.step, file.attempt, file.purpose)


class JiraPublisher:
    """Publish evidence and reconcile prior Jira writes before retrying."""

    def __init__(self, gateway: TestJira, store: RunStore, redact: Redact | None = None) -> None:
        self.redact = redact or TestRedactor()
        self.gateway = gateway
        self.store = store

    async def publish(
        self, run: TestRun, *, qa_status: str, blocked_status: str, done_status: str
    ) -> TestRun:
        if run.evidence_expired:
            raise PreflightError("Local evidence has expired. The published result is unchanged.")
        if run.status not in {"completed", "blocked"}:
            raise PreflightError("Only a completed or blocked Auto Test run can be published.")
        if self.gateway.site != run.jira_site:
            raise PreflightError("The run belongs to a different Jira site.")
        if run.awaiting_legacy_clarification:
            raise PreflightError("Retest this issue to publish a current Auto Test result.")
        errors: list[str] = []
        selected = previews(run)
        for artifact in run.artifacts:
            if artifact in run.pending_evidence:
                continue
            # Skip legacy Excel files; backend JSON records are summarized inline.
            if artifact.kind in {"workbook", "record"}:
                continue
            if (
                artifact.kind == "screenshot" or artifact.purpose == "diagnostic"
            ) and artifact not in selected:
                continue
            try:
                run = await self._attachment(run, artifact)
            except JiraError as exc:
                run = self.store.load(run.run_id)
                errors.append(f"{artifact.filename}: {exc}")
        try:
            run = await self._comment(run)
        except (JiraError, PreviewError) as exc:
            run = self.store.load(run.run_id)
            errors.append(str(exc))
        # The report can be confirmed even if embedding a preview failed.
        if (
            run.inquiry
            and run.jira.publication_version == 2
            and run.jira.comment_id
            and "comment" not in run.jira.uncertain_writes
        ):
            try:
                run = await self._publish_questions(run)
            except JiraError as exc:
                run = self.store.load(run.run_id)
                errors.append(str(exc))
        can_close = (
            not errors
            and not run.pilot
            and run.acceptance_passed
            and run.jira.comment_id
            and not run.jira.uncertain_writes
        )
        if (
            (run.needs_block_transition or can_close)
            and run.jira.qa_claim_status == "confirmed"
            and not run.jira.block_confirmed
            and not run.jira.done_confirmed
        ):
            try:
                target = blocked_status if run.needs_block_transition else done_status
                run = await self._finish(run, qa_status=qa_status, target=target)
            except JiraError as exc:
                errors.append(str(exc))
        status = ("partial" if run.jira.comment_id else "failed") if errors else "published"
        return self._save(
            run, status=status, detail=redact_diagnostic("\n".join(errors), self.redact)[:3000]
        )

    async def _finish(self, run: TestRun, *, qa_status: str, target: str) -> TestRun:
        latest = next(
            (
                previous
                for previous in self.store.list()
                if previous.workspace_id == run.workspace_id
                and previous.jira_site == run.jira_site
                and previous.issue_key == run.issue_key
            ),
            None,
        )
        # A retry of an old publication must not change the status of a newer run.
        if latest is not None and latest.run_id == run.run_id:
            await self.gateway.finish_testing(run.issue_key, qa_status=qa_status, target=target)
            if run.needs_block_transition:
                return self._save(run, block_confirmed=True)
            return self._save(run, done_confirmed=True)
        return run

    async def _attachment(self, run: TestRun, artifact: Artifact) -> TestRun:
        def verify(items: list[dict[str, object]]) -> str | None:
            matches = [item for item in items if item.get("filename") == artifact.filename]
            if matches and any(str(item.get("size")) != str(artifact.size) for item in matches):
                raise JiraError("A Jira attachment has the expected filename but a different size.")
            return _matching_id(matches)

        filename = artifact.filename
        attachment_id = verify(await self.gateway.attachments(run.issue_key))
        if attachment_id is None:
            self._require_first_write(run, filename)
            try:
                _, path = self.store.artifact(run.run_id, filename)
            except PreflightError as exc:
                raise JiraError("The local attachment is unavailable.", rejected=True) from exc
            run = self._save(run, uncertain_writes=(*run.jira.uncertain_writes, filename))
            try:
                await self.gateway.upload(run.issue_key, path)
            except JiraError as exc:
                if exc.rejected:
                    self._clear_intent(run, filename)
                raise
            attachment_id = verify(await self.gateway.attachments(run.issue_key))
            if attachment_id is None:
                raise JiraError("The uploaded attachment is not yet visible in Jira.")
        return self._save(
            run,
            attachments={**run.jira.attachments, filename: attachment_id},
            uncertain_writes=tuple(item for item in run.jira.uncertain_writes if item != filename),
        )

    async def _comment(self, run: TestRun) -> TestRun:
        marker = f"Lumon Auto Test run {run.run_id}"
        body = comment_body(run, marker)
        comments = await self.gateway.comments(run.issue_key)
        existing, matched = self._read_comment(run, marker, body, comments)
        new_comment = existing is None
        if not matched:
            self._require_first_write(run, "comment")
            parent_id = None
            outgoing = body
            if run.has_blockers:
                parent_id = await self._blocker_parent(run, comments, existing)
                existing = None
                if parent_id is None:
                    outgoing = f"## {_BLOCKER_MARKER}\n\n{body}"
            run = await self._write_comment(run, outgoing, existing, parent_id)
            comments = await self.gateway.comments(run.issue_key)
            existing, matched = self._read_comment(run, marker, body, comments)
        if existing is None or not matched:
            raise JiraError("The Auto Test comment could not be verified in Jira.")
        original = next(c for c in comments if str(c.get("id")) == existing)
        revision = body.splitlines()[-1]
        if revision not in _text(original.get("body")):
            return run
        run = self._save(
            run,
            comment_id=existing,
            comment_revision=revision,
            uncertain_writes=tuple(item for item in run.jira.uncertain_writes if item != "comment"),
        )
        sizes: dict[str, tuple[int, int]] = {}
        for case in run.primary_results:
            sizes.update(self._preview_sizes(run, case_previews(case)))
        if sizes or (new_comment and original.get("author")):
            try:
                await embed(
                    run.jira_site,
                    self.gateway.binary,
                    run.issue_key,
                    original,
                    report(run, marker),
                    sizes,
                    blocker_root=run.has_blockers and run.jira.blocker_comment_id is None,
                )
            except PreviewError:
                # With no attachments, verified Markdown already carries the status icons.
                if sizes:
                    raise
        return run

    async def _publish_questions(self, run: TestRun) -> TestRun:
        body = question_body(run)
        revision = run.jira.question_revision or body.splitlines()[-1]
        comments = await self.gateway.comments(run.issue_key)
        original = _question_root(run, comments, revision)
        if original is None:
            self._require_first_write(run, "questions")
            if run.jira.question_comment_id:
                raise JiraError("The previously published Auto Test questions are missing.")
            pending = self._save(
                run,
                question_revision=revision,
                uncertain_writes=(*run.jira.uncertain_writes, "questions"),
            )
            try:
                await self.gateway.write_comment(run.issue_key, body)
            except JiraError as exc:
                if exc.rejected:
                    self.store.save(run)
                raise
            run = pending
            comments = await self.gateway.comments(run.issue_key)
            original = _question_root(run, comments, revision)
            if original is None:
                raise JiraError("The Auto Test question thread could not be verified.")
        return self._save(
            run,
            question_comment_id=str(original["id"]),
            question_revision=revision,
            uncertain_writes=tuple(k for k in run.jira.uncertain_writes if k != "questions"),
        )

    def _preview_sizes(
        self, run: TestRun, selected: tuple[Artifact, ...]
    ) -> dict[str, tuple[int, int]]:
        sizes: dict[str, tuple[int, int]] = {}
        viewports: dict[_CaptureKey, tuple[int, int]] = {}
        for photo in selected:
            if photo.kind != "screenshot":
                continue
            size = self._image_size(run, photo)
            if identifier := run.jira.attachments.get(photo.filename):
                sizes[identifier] = size
            viewports[_capture_key(photo)] = size
        # Never borrow dimensions from another step, device or attempt.
        for video in selected:
            if video.kind != "video" or (video.sha256 and not (video.step and video.attempt)):
                continue
            identifier = run.jira.attachments.get(video.filename)
            if identifier and (size := viewports.get(_capture_key(video))):
                sizes[identifier] = size
        return sizes

    def _image_size(self, run: TestRun, screenshot: Artifact) -> tuple[int, int]:
        try:
            _, path = self.store.artifact(run.run_id, screenshot.filename)
            with Image.open(path) as image:
                return image.size
        except (OSError, PreflightError, Image.DecompressionBombError):
            raise PreviewError() from None

    async def _blocker_parent(
        self, run: TestRun, comments: list[dict[str, object]], existing: str | None
    ) -> str | None:
        if existing is None:
            target = _latest_blocker(comments, self.store.list(), run)
        else:
            target = next(item for item in comments if str(item.get("id")) == existing)
        if target is None:
            return None

        identifier = _matching_id([target])
        parent = _thread_root(target, comments)
        refreshed = await self.gateway.comments(run.issue_key)
        current = [item for item in refreshed if str(item.get("id")) == identifier]
        if len(current) != 1 or current[0].get("body") != target.get("body"):
            raise JiraError("The Jira blocker comment changed. Retry publication.")
        if _thread_root(current[0], refreshed) != parent:
            raise JiraError("The Jira blocker thread changed. Retry publication.")
        if existing is None:
            latest = _latest_blocker(refreshed, self.store.list(), run)
            if latest is None or _matching_id([latest]) != identifier:
                raise JiraError("A newer Jira blocker comment appeared. Retry publication.")
        return parent

    async def _write_comment(
        self, run: TestRun, body: str, comment_id: str | None, parent_id: str | None
    ) -> TestRun:
        # Persist the intended thread before writing. An ambiguous response must be
        # resolved by reading back the exact revision and parent, never by posting again.
        pending = self._save(
            run,
            uncertain_writes=(*run.jira.uncertain_writes, "comment"),
            comment_id=comment_id,
            comment_revision=body.splitlines()[-1],
            blocker_comment_id=parent_id,
            blocker_previous_sha256=None,
        )
        try:
            await self.gateway.write_comment(
                run.issue_key, body, comment_id=comment_id, parent_id=parent_id
            )
        except JiraError as exc:
            if exc.rejected:
                self.store.save(run)
            raise
        return pending

    @staticmethod
    def _read_comment(
        run: TestRun, marker: str, body: str, comments: list[dict[str, object]]
    ) -> tuple[str | None, bool]:
        # Jira renders Markdown as ADF. A blocker can have several immutable revisions.
        revision = body.splitlines()[-1]
        matches = [item for item in comments if marker in _text(item.get("body"))]
        if run.has_blockers:
            current = [item for item in matches if revision in _text(item.get("body"))]
            if current:
                matches = current
            elif run.jira.comment_id:
                matches = [item for item in matches if str(item.get("id")) == run.jira.comment_id]
        comment_id = _matching_id(matches)
        if run.jira.comment_id is not None and comment_id != run.jira.comment_id:
            raise JiraError("The previously published Jira comment could not be verified.")
        if comment_id is None:
            return None, False
        if run.jira.blocker_previous_sha256:
            # Legacy receipts identify an in-place append. Only verify it.
            _verify_blocker_prefix(run, marker, comment_id, comments)
        elif run.has_blockers:
            parent = matches[0].get("parentId")
            actual_parent = str(parent) if parent is not None else None
            if actual_parent != run.jira.blocker_comment_id or actual_parent == comment_id:
                raise JiraError("The Jira blocker reply could not be verified in its thread.")
        saved = _text(matches[0].get("body"))
        # A layout change alone must not republish a verified historical result.
        if (
            run.jira.status == "published"
            and run.jira.comment_id == comment_id
            and (run.jira.comment_revision is None or run.workbook is not None)
            and (run.jira.comment_revision or "Auto Test revision ") in saved
        ):
            return comment_id, True
        return comment_id, revision in saved

    def _clear_intent(self, run: TestRun, item: str) -> None:
        self._save(
            run,
            uncertain_writes=tuple(
                pending for pending in run.jira.uncertain_writes if pending != item
            ),
        )

    def _save(self, run: TestRun, **changes: object) -> TestRun:
        updated = run.model_copy(update={"jira": run.jira.model_copy(update=changes)})
        self.store.save(updated)
        return updated

    @staticmethod
    def _require_first_write(run: TestRun, item: str) -> None:
        if item in run.jira.uncertain_writes or item in run.jira.attachments:
            raise JiraError(
                "A prior Jira write is unconfirmed. Check the original issue before retrying."
            )


def _latest_blocker(
    comments: list[dict[str, object]], runs: tuple[TestRun, ...], run: TestRun
) -> dict[str, object] | None:
    known = {
        (previous.jira.comment_id, f"Lumon Auto Test run {previous.run_id}")
        for previous in runs
        if previous.workspace_id == run.workspace_id
        and previous.jira_site == run.jira_site
        and previous.issue_key == run.issue_key
        and previous.has_blockers
        and previous.jira.comment_id is not None
    }
    candidates = [
        item
        for item in comments
        if _is_blocker_text(_text(item.get("body")))
        or any(
            identifier == str(item.get("id")) and marker in _text(item.get("body"))
            for identifier, marker in known
        )
    ]
    # A tester may start an answer with "Blocker:". Never attach a report to
    # that answer's question thread, even when it is the newest blocker label.
    question_roots = {
        str(item.get("id")) for item in comments if _QUESTION_MARKER.search(_text(item.get("body")))
    }
    if question_roots:
        candidates = [
            item for item in candidates if _thread_root(item, comments) not in question_roots
        ]
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]

    def created(item: dict[str, object]) -> datetime:
        try:
            timestamp = datetime.fromisoformat(str(item.get("created")))
        except ValueError as exc:
            raise JiraError("Unable to identify the latest Jira blocker comment.") from exc
        if timestamp.utcoffset() is None:
            raise JiraError("Unable to identify the latest Jira blocker comment.")
        return timestamp

    timestamps = [(created(item), item) for item in candidates]
    latest_time = max(timestamp for timestamp, _ in timestamps)
    latest = [item for timestamp, item in timestamps if timestamp == latest_time]
    if len(latest) == 1:
        return latest[0]
    identifiers = [_matching_id([item]) for item in latest]
    if any(identifier is None or not identifier.isdecimal() for identifier in identifiers):
        raise JiraError("Unable to identify the latest Jira blocker comment.")
    return max(latest, key=lambda item: int(str(item["id"])))


def _verify_blocker_prefix(
    run: TestRun, marker: str, comment_id: str, comments: list[dict[str, object]]
) -> None:
    expected = run.jira.blocker_previous_sha256
    if expected is None:
        return
    if run.jira.blocker_comment_id != comment_id:
        raise JiraError("The original Jira blocker comment could not be verified.")
    item = next((comment for comment in comments if str(comment.get("id")) == comment_id), None)
    text = _text(item.get("body")) if item is not None else ""
    prefix, separator, _ = text.rpartition(marker)
    actual = sha256(" ".join(prefix.split()).encode()).hexdigest()
    if not separator or actual != expected:
        raise JiraError("The previous Jira blocker content could not be verified.")


def _is_blocker_text(text: str) -> bool:
    if _QUESTION_MARKER.search(text):
        return False
    if re.search(rf"(?m)^(?:#+\s*)?{re.escape(_BLOCKER_MARKER)}\b", text.strip(), re.I):
        return True
    if re.search(r"(?im)^[ \t]*Lumon Delivery Blocker[ \t]*:", text):
        return True
    if _BLOCKER_LABEL.search(text):
        return True
    return bool(
        _RESULT_MARKER.match(text.strip())
        and (
            "Questions blocking Auto Test" in text
            or re.search(r"\bblocked\s*:\s*[1-9][0-9]*", text, re.I)
        )
    )


def _thread_root(target: dict[str, object], comments: list[dict[str, object]]) -> str:
    # Keep later retries alongside earlier replies, including replies to legacy blockers.
    seen: set[str] = set()
    while True:
        identifier = _matching_id([target])
        if identifier is None or identifier in seen:
            raise JiraError("The Jira blocker thread is invalid.")
        parent = target.get("parentId")
        if parent is None:
            return identifier
        seen.add(identifier)
        candidates = [item for item in comments if str(item.get("id")) == str(parent)]
        if len(candidates) != 1:
            raise JiraError("The Jira blocker parent could not be verified.")
        target = candidates[0]


@dataclass(frozen=True, slots=True)
class ThreadReply:
    identifier: str
    body: str
    created: datetime


def _created(comment: dict[str, object]) -> datetime | None:
    try:
        timestamp = datetime.fromisoformat(str(comment.get("created")))
    except ValueError:
        return None
    return timestamp if timestamp.tzinfo else None


def _generated_comment(body: str) -> bool:
    return bool(
        _RESULT_MARKER.search(body)
        or _QUESTION_MARKER.search(body)
        or "Lumon Auto Test follow-up" in body
    )


def _human_reply(item: dict[str, object], parents: set[str], since: datetime) -> ThreadReply | None:
    if str(item.get("parentId")) not in parents:
        return None
    created = _created(item)
    if not created or created <= since:
        return None
    author = item.get("author")
    if isinstance(author, dict) and str(_object(item.get("author")).get("accountType")).lower() in (
        "app",
        "bot",
    ):
        return None
    body = _text(item.get("body")).strip()
    if not body or _generated_comment(body):
        return None
    identifier = _matching_id([item])
    if not identifier or len(body) > 6000:
        return None
    return ThreadReply(identifier, body, created)


def _question_root(
    run: TestRun, comments: list[dict[str, object]], revision: str
) -> dict[str, object] | None:
    matches = [
        item
        for item in comments
        if str(run.run_id) in _QUESTION_MARKER.findall(_text(item.get("body")))
    ]
    identifier = _matching_id(matches)
    if not identifier:
        return None
    source = matches[0]
    text = _text(source.get("body"))
    if (
        source.get("parentId") is not None
        or not _created(source)
        or identifier == run.jira.comment_id
        or (run.jira.question_comment_id and identifier != run.jira.question_comment_id)
        or revision not in text.splitlines()
        or not questions_match(run, text)
    ):
        raise JiraError("The Auto Test question thread no longer matches this run.")
    return source


def _legacy_question_thread(
    run: TestRun, comments: list[dict[str, object]]
) -> tuple[set[str], datetime] | None:
    receipt = run.jira
    source = [c for c in comments if str(c.get("id")) == receipt.comment_id]
    if len(source) != 1 or not receipt.comment_id or not receipt.comment_revision:
        return None
    original = source[0]
    text = _text(original.get("body"))
    since = _created(original)
    if not since or f"Lumon Auto Test run {run.run_id}" not in text:
        return None
    if receipt.comment_revision not in text or not questions_match(run, text):
        return None
    root = _thread_root(original, comments)
    if root != (receipt.blocker_comment_id or receipt.comment_id):
        return None
    parents = {root, receipt.comment_id}
    reminder = f"Lumon Auto Test follow-up {run.run_id}"
    for comment in comments:
        if str(comment.get("parentId")) == root and reminder in _text(comment.get("body")):
            parents.add(str(comment.get("id")))
    return parents, since


async def question_replies(gateway: TestJira, run: TestRun) -> tuple[ThreadReply, ...]:
    """Only verified questions can trigger a retest. A missing new root never falls back."""
    if not run.waiting_for_reply:
        return ()
    comments = await gateway.comments(run.issue_key)
    if run.jira.publication_version == 1:
        legacy = _legacy_question_thread(run, comments)
        if not legacy:
            return ()
        parents, since = legacy
    else:
        identifier, revision = run.jira.question_comment_id, run.jira.question_revision
        if not identifier or not revision:
            return ()
        source = _question_root(run, comments, revision)
        if not source or not (since := _created(source)):
            return ()
        parents = {identifier}
    replies = [reply for c in comments if (reply := _human_reply(c, parents, since))]
    return tuple(sorted(replies, key=lambda r: (r.created, r.identifier))[-10:])


_EVIDENCE_LIMIT = 32_000
_EVIDENCE_HEADER_LIMIT = 18_000
_OMITTED_COMMENTS_MARKER = "\n\n[... earlier comments omitted ...]\n\n"


def assemble_evidence(
    title: str,
    description: str,
    comments: Sequence[str],
    *,
    limit: int = _EVIDENCE_LIMIT,
    header_limit: int = _EVIDENCE_HEADER_LIMIT,
) -> str:
    """Keep title/description and newest comments within the prompt evidence budget."""
    full = sanitize_output("\n\n".join((title, description, *comments)))
    if len(full) <= limit:
        return full
    header = sanitize_output("\n\n".join((title, description)))[: min(header_limit, limit)]
    if not comments:
        return header[:limit]
    budget = limit - len(header) - len(_OMITTED_COMMENTS_MARKER)
    if budget <= 0:
        return header[:limit]
    kept: list[str] = []
    used = 0
    for raw in reversed(comments):
        cleaned = sanitize_output(raw)
        if not cleaned:
            continue
        sep = 2 if kept else 0
        if used + sep + len(cleaned) <= budget:
            kept.append(cleaned)
            used += sep + len(cleaned)
            continue
        if not kept:
            kept.append(cleaned[-budget:])
        break
    if not kept:
        return header[:limit]
    kept.reverse()
    return f"{header}{_OMITTED_COMMENTS_MARKER}" + "\n\n".join(kept)
