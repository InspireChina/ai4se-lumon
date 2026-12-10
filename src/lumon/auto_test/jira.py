"""Jira reads and verified publication to one source issue through TWG."""

from __future__ import annotations

import asyncio
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from html import escape
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, cast

from lumon.auto_test.config import AutoTestSettings, jira_status_matches
from lumon.auto_test.jira_reference import MAX_REFERENCE_BYTES, REFERENCE_SUFFIXES, read_reference
from lumon.auto_test.model import ISSUE_PATTERN, Artifact, TestRun
from lumon.auto_test.store import RunStore
from lumon.errors import PreflightError
from lumon.tools.jira_delivery import split_jql
from lumon.tools.safety import sanitize_output
from lumon.tools.twg_jira import resolve_twg_binary

_OBJECT_ID = re.compile(r"^[a-zA-Z0-9:/_.-]{1,240}$")
_AUTH_ERRORS = {"AUTH_INVALID", "AUTH_REQUIRED", "AUTH_MISSING", "AUTH_EXPIRED"}
_RESULT_MARKER = re.compile(r"^(?:#+\s*)?Lumon Auto Test run [0-9a-f-]{36}\b")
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

    async def issue(self, key: str) -> JiraIssue:
        item = await self._get(key, "--full")
        title = sanitize_output(_text(item.get("summary")))[:500]
        description = _text(item.get("description"))
        comments = (_text(row.get("body")).strip() for row in await self.comments(key))
        bodies = [body for body in comments if not _RESULT_MARKER.match(body)]
        evidence = sanitize_output("\n\n".join((title, description, *bodies)))[:32000]
        files = item.get("attachment", item.get("attachments", []))
        references, unread = await self._read_references(_records(files) if files else [])
        return JiraIssue(
            key, title or key, evidence, references=references, unread_attachments=unread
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

    async def start_testing(self, key: str, qa_status: str, *, allow_in_qa: bool = False) -> None:
        current = await self.issue_status(key)
        if jira_status_matches(current, qa_status):
            if allow_in_qa:
                return
            raise JiraError(f"The Jira issue is already {qa_status}.", rejected=True)
        await self._transition_to(key, current, qa_status)

    async def mark_blocked(self, key: str, *, qa_status: str, blocked_status: str) -> None:
        current = await self.issue_status(key)
        if jira_status_matches(current, blocked_status):
            return
        if not jira_status_matches(current, qa_status):
            raise JiraError(f"The Jira issue is no longer in {qa_status}.", rejected=True)
        await self._transition_to(key, current, blocked_status)

    async def _transition_to(self, key: str, current: str, target: str) -> None:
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
        await self._call("transition", "--id", key, "--transition-id", transition_id)
        if not jira_status_matches(await self.issue_status(key), target):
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
        comment_id: str | None,
        *,
        body_format: Literal["markdown", "html"] = "markdown",
    ) -> None:
        command = ("update", "--id", comment_id) if comment_id else ("create",)
        await self._call(
            "comment", *command, "--issue-id", key, "--body-format", body_format, "--body", body
        )

    async def _call(self, *arguments: str, timeout: float = 30) -> dict[str, object]:
        process: asyncio.subprocess.Process | None = None
        try:
            async with asyncio.timeout(timeout):
                executable = resolve_twg_binary(self.binary)
                process = await asyncio.create_subprocess_exec(
                    executable,
                    "jira",
                    "workitem",
                    *arguments,
                    "--site",
                    self.site,
                    "--output",
                    "json",
                    "--output-summary",
                    "none",
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                    env=dict(os.environ, TWG_AGENT_DEFAULTS="1"),
                )
                assert process.stdout is not None
                return await _read_reply(process, process.stdout)
        except (TimeoutError, ValueError, OSError) as exc:
            raise JiraError("TWG could not complete the Auto Test Jira request.") from exc
        finally:
            if process is not None and process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()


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


async def _read_reply(
    process: asyncio.subprocess.Process, stream: asyncio.StreamReader
) -> dict[str, object]:
    payload = bytearray()
    while chunk := await stream.read(65536):
        payload.extend(chunk)
        if len(payload) > 4 * 1024 * 1024:
            raise JiraError("TWG returned a Jira response larger than the Auto Test limit.")
    await process.wait()
    response = _object(json.loads(payload))
    error = _object(response.get("error"), allow_none=True)
    code = error.get("code")
    if isinstance(code, str) and code in _AUTH_ERRORS:
        raise JiraError(f"TWG Jira authentication needs attention ({code}).", rejected=True)
    if process.returncode != 0 or response.get("ok") is False or response.get("errors"):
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


class JiraPublisher:
    """Publish evidence and reconcile prior Jira writes before retrying."""

    def __init__(self, gateway: TestJira, store: RunStore) -> None:
        self.gateway = gateway
        self.store = store

    async def publish(self, run: TestRun, *, qa_status: str, blocked_status: str) -> TestRun:
        if run.status not in {"completed", "blocked"}:
            raise PreflightError("Only a completed or blocked Auto Test run can be published.")
        if self.gateway.site != run.jira_site:
            raise PreflightError("The run belongs to a different Jira site.")
        if run.awaiting_legacy_clarification:
            raise PreflightError("Retest this issue to publish a current Auto Test result.")
        errors: list[str] = []
        if run.plan is not None and run.workbook is None:
            errors.append("The Excel workbook is unavailable.")
        for artifact in run.artifacts:
            if artifact.kind == "screenshot":
                continue
            try:
                run = await self._attachment(run, artifact)
            except JiraError as exc:
                run = self.store.load(run.run_id)
                errors.append(f"{artifact.filename}: {exc}")
        try:
            run = await self._comment(run)
        except JiraError as exc:
            run = self.store.load(run.run_id)
            errors.append(str(exc))
        if (
            run.has_blockers
            and run.jira.qa_claim_status == "confirmed"
            and not run.jira.block_confirmed
        ):
            try:
                run = await self._block(run, qa_status=qa_status, blocked_status=blocked_status)
            except JiraError as exc:
                errors.append(str(exc))
        status = ("partial" if run.jira.comment_id else "failed") if errors else "published"
        return self._save(run, status=status, detail="\n".join(errors)[:3000])

    async def _block(self, run: TestRun, *, qa_status: str, blocked_status: str) -> TestRun:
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
            await self.gateway.mark_blocked(
                run.issue_key, qa_status=qa_status, blocked_status=blocked_status
            )
            return self._save(run, block_confirmed=True)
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
        if existing is not None:
            _verify_blocker_prefix(run, marker, existing, comments)
        if not matched:
            same_run = existing is not None
            blocked = run.has_blockers
            previous_text = ""
            target = next((item for item in comments if str(item.get("id")) == existing), None)
            if blocked and target is None:
                target = _latest_blocker(comments, self.store.list(), run)
                existing = _matching_id([target]) if target is not None else None
            body_format: Literal["markdown", "html"] = "markdown"
            outgoing = body
            if blocked and target is not None:
                refreshed = await self.gateway.comments(run.issue_key)
                current = next(
                    (item for item in refreshed if str(item.get("id")) == existing), None
                )
                if current is None or current.get("body") != target.get("body"):
                    raise JiraError("The Jira blocker comment changed. Retry publication.")
                if not same_run:
                    latest = _latest_blocker(refreshed, self.store.list(), run)
                    if latest is None or _matching_id([latest]) != existing:
                        raise JiraError("A newer Jira blocker comment appeared. Retry publication.")
                previous_text = " ".join(_text(target.get("body")).split())
                body_format = "html"
                outgoing = _append_blocker(target.get("body"), body)
            elif blocked and existing is None:
                outgoing = f"## {_BLOCKER_MARKER}\n\n{body}"
            self._require_first_write(run, "comment")
            old_receipt = run.jira
            changes: dict[str, object] = {
                "uncertain_writes": (*run.jira.uncertain_writes, "comment")
            }
            if previous_text:
                changes["blocker_comment_id"] = existing
                changes["blocker_previous_sha256"] = sha256(previous_text.encode()).hexdigest()
            run = self._save(run, **changes)
            try:
                await self.gateway.write_comment(
                    run.issue_key, outgoing, existing, body_format=body_format
                )
            except JiraError as exc:
                if exc.rejected:
                    self._save(
                        run,
                        uncertain_writes=tuple(
                            item for item in run.jira.uncertain_writes if item != "comment"
                        ),
                        blocker_comment_id=old_receipt.blocker_comment_id,
                        blocker_previous_sha256=old_receipt.blocker_previous_sha256,
                    )
                raise
            comments = await self.gateway.comments(run.issue_key)
            existing, matched = self._read_comment(run, marker, body, comments)
        if existing is None or not matched:
            raise JiraError("The Auto Test comment could not be verified in Jira.")
        _verify_blocker_prefix(run, marker, existing, comments)
        return self._save(
            run,
            comment_id=existing,
            uncertain_writes=tuple(item for item in run.jira.uncertain_writes if item != "comment"),
        )

    @staticmethod
    def _read_comment(
        run: TestRun, marker: str, body: str, comments: list[dict[str, object]]
    ) -> tuple[str | None, bool]:
        matches = [item for item in comments if marker in _text(item.get("body"))]
        comment_id = _matching_id(matches)
        if run.jira.comment_id is not None and comment_id != run.jira.comment_id:
            raise JiraError("The previously published Jira comment could not be verified.")
        # Jira renders Markdown as ADF. Compare a version marker that survives rendering.
        return comment_id, bool(matches and body.splitlines()[-1] in _text(matches[0].get("body")))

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
    if re.match(rf"^(?:#+\s*)?{re.escape(_BLOCKER_MARKER)}\b", text.strip(), re.I):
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


def _append_blocker(previous: object, body: str) -> str:
    return f"{_comment_html(previous)}<hr>{_result_html(body)}"


def _comment_html(value: object) -> str:
    if isinstance(value, str):
        return f"<p>{escape(value).replace(chr(10), '<br>')}</p>"
    node = _object(value)
    kind = node.get("type")
    if not isinstance(kind, str):
        raise JiraError("The existing Jira blocker comment cannot be preserved.")
    if kind == "text":
        if set(node) - {"type", "text", "marks"}:
            raise JiraError("The existing Jira blocker text cannot be preserved.")
        text = node.get("text")
        if not isinstance(text, str):
            raise JiraError("The existing Jira blocker comment cannot be preserved.")
        return _marked_text(text, node.get("marks", []))
    if kind == "mention":
        attrs = _object(node.get("attrs"))
        identifier, label = attrs.get("id"), attrs.get("text")
        if (
            set(node) != {"type", "attrs"}
            or set(attrs) != {"id", "text"}
            or not isinstance(identifier, str)
            or not isinstance(label, str)
        ):
            raise JiraError("The existing Jira blocker mention cannot be preserved.")
        return (
            f'<span data-type="mention" data-user-id="{escape(identifier, quote=True)}">'
            f"{escape(label)}</span>"
        )
    if kind == "hardBreak":
        if set(node) != {"type"}:
            raise JiraError("The existing Jira blocker break cannot be preserved.")
        return "<br>"
    if kind == "rule":
        if set(node) != {"type"}:
            raise JiraError("The existing Jira blocker separator cannot be preserved.")
        return "<hr>"
    children = node.get("content", [])
    if not isinstance(children, list):
        raise JiraError("The existing Jira blocker comment cannot be preserved.")
    inner = "".join(_comment_html(child) for child in cast(list[object], children))
    if kind == "doc":
        if set(node) - {"type", "version", "content"} or node.get("version") != 1:
            raise JiraError("The existing Jira blocker document cannot be preserved.")
        return inner
    if set(node) - {"type", "attrs", "content"}:
        raise JiraError("The existing Jira blocker comment uses unsupported formatting.")
    tags = {
        "paragraph": "p",
        "bulletList": "ul",
        "orderedList": "ol",
        "listItem": "li",
        "blockquote": "blockquote",
    }
    if kind == "heading":
        attrs = _object(node.get("attrs"))
        level = attrs.get("level")
        if not isinstance(level, int) or level not in range(1, 7) or set(attrs) != {"level"}:
            raise JiraError("The existing Jira blocker heading cannot be preserved.")
        return f"<h{level}>{inner}</h{level}>"
    if kind == "orderedList" and node.get("attrs"):
        attrs = _object(node["attrs"])
        order = attrs.get("order")
        if set(attrs) != {"order"} or not isinstance(order, int) or order < 1:
            raise JiraError("The existing Jira blocker list cannot be preserved.")
        return f'<ol start="{order}">{inner}</ol>'
    if kind not in tags or node.get("attrs"):
        raise JiraError("The existing Jira blocker comment uses unsupported formatting.")
    tag = tags[kind]
    return f"<{tag}>{inner}</{tag}>"


def _marked_text(text: str, raw_marks: object) -> str:
    if not isinstance(raw_marks, list):
        raise JiraError("The existing Jira blocker comment cannot be preserved.")
    rendered = escape(text)
    tags = {"strong": "strong", "em": "em", "strike": "s", "underline": "u", "code": "code"}
    for raw_mark in cast(list[object], raw_marks):
        mark = _object(raw_mark)
        kind = mark.get("type")
        if kind == "link":
            attrs = _object(mark.get("attrs"))
            href = attrs.get("href")
            if not isinstance(href, str) or set(attrs) != {"href"}:
                raise JiraError("The existing Jira blocker link cannot be preserved.")
            rendered = f'<a href="{escape(href, quote=True)}">{rendered}</a>'
        elif kind in tags and not mark.get("attrs"):
            tag = tags[cast(str, kind)]
            rendered = f"<{tag}>{rendered}</{tag}>"
        else:
            raise JiraError("The existing Jira blocker comment uses unsupported formatting.")
    return rendered


def _result_html(body: str) -> str:
    lines: list[str] = []
    for line in body.splitlines():
        if not line:
            continue
        if line.startswith("## "):
            lines.append(f"<h2>{escape(line[3:])}</h2>")
        else:
            prefix = "• " if line.startswith("- ") else ""
            content = line[2:] if prefix else line
            lines.append(f"<p>{prefix}{_result_inline_html(content)}</p>")
    return "".join(lines)


def _result_inline_html(line: str) -> str:
    pattern = r"\*\*([^*]+)\*\*|\[([^\]]+)\]\((https://[^\s)]+)\)"
    parts: list[str] = []
    start = 0
    for match in re.finditer(pattern, line):
        parts.append(escape(line[start : match.start()]))
        if match.group(1) is not None:
            parts.append(f"<strong>{escape(match.group(1))}</strong>")
        else:
            href = escape(match.group(3), quote=True)
            parts.append(f'<a href="{href}">{escape(match.group(2))}</a>')
        start = match.end()
    return "".join((*parts, escape(line[start:])))


def _artifact_lines(run: TestRun) -> list[str]:
    lines: list[str] = []
    for artifact in run.artifacts:
        if artifact.kind == "screenshot":
            continue
        filename = artifact.filename
        target = f" · [{artifact.target}]" if artifact.target else ""
        attachment_id = run.jira.attachments.get(filename)
        if attachment_id and attachment_id.isdecimal():
            url = f"https://{run.jira_site}/rest/api/3/attachment/content/{attachment_id}"
            lines.append(f"- [{filename}]({url}){target}")
        elif attachment_id:
            lines.append(f"- {filename}{target} · Jira attachment")
        else:
            lines.append(f"- {filename}{target} · available in Lumon")
    return lines


def comment_body(run: TestRun, marker: str) -> str:
    counts = ", ".join(
        f"{status}: {sum(item.status == status for item in run.results)}"
        for status in ("passed", "failed", "review", "blocked", "not_run")
    )
    lines = [f"## {marker}", "", f"**Results** · {counts}"]
    if run.detail:
        lines.append(f"**Run detail** · {run.detail}")
    lines.extend(("", "**Evidence**", *_artifact_lines(run)))
    if run.plan:
        if run.plan.gaps:
            lines.extend(("", "**Coverage gaps**", *(f"- {gap}" for gap in run.plan.gaps[:5])))
        for case, result in zip(run.plan.cases, run.results, strict=True):
            if result.status not in {"failed", "blocked", "review"}:
                continue
            lines.extend(
                (
                    "",
                    f"**{result.case_id} · {result.status}** · {case.title}",
                    f"Expected: {case.expected}",
                    f"Observed: {result.detail}",
                )
            )
            if result.status == "failed":
                lines.extend(
                    f"{i}. " + (f"[{step.target}] " if step.target else "") + step.action
                    for i, step in enumerate(case.steps, 1)
                )
    body = sanitize_output("\n".join(lines))
    if len(body) > 24000:
        body = f"{body[:23000]}\n\nSee the workbook for the remaining results and evidence."
    return f"{body}\n\nAuto Test revision {sha256(body.encode()).hexdigest()[:20]}"
