"""Read Jira trigger candidates through TWG, without starting an Agent turn."""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from lumon.errors import InvalidInputError, PreflightError
from lumon.tools.safety import sanitize_output
from lumon.tools.twg_jira import QueryError, query_failure, run_twg_jira
from lumon.workspace.settings import (
    JiraSettings,
    validate_delivery_jira_site,
    validate_delivery_jql,
)


@dataclass(frozen=True, slots=True)
class JiraDeliveryCandidate:
    """One validated Story identity; Jira content does not authorize additional work."""

    key: str
    title: str
    url: str
    reentry_id: str | None = None
    blocker_reply_ids: tuple[str, ...] = ()


PAGE_SIZE = 50


class JiraMatch(BaseModel):
    model_config = ConfigDict(strict=True)

    key: str = Field(pattern=r"^[A-Z][A-Z0-9_]*-[1-9][0-9]*$", max_length=128)
    summary: str = Field(min_length=1, max_length=500)
    updated: AwareDatetime | None = None


class _PageInfo(BaseModel):
    hasNextPage: bool
    nextCursor: str | None = None


class _Page(BaseModel):
    model_config = ConfigDict(strict=True)

    issues: list[JiraMatch] = Field(max_length=PAGE_SIZE)
    isLast: bool | None = None


class _Response(BaseModel):
    model_config = ConfigDict(strict=True)

    data: _Page
    pageInfo: _PageInfo | None = None
    ok: bool = True
    errors: list[object] = Field(default_factory=list[object], max_length=0)

    def matches(self, limit: int) -> list[JiraMatch]:
        issues = self.data.issues
        more = self.data.isLast is False or (self.pageInfo and self.pageInfo.hasNextPage)
        if not self.ok or len(issues) > limit or (more and len(issues) < limit):
            raise ValueError("Invalid or incomplete Jira search.")
        return issues


class _Status(BaseModel):
    id: str


class _CurrentIssue(BaseModel):
    key: str
    status: _Status


class _CurrentResponse(BaseModel):
    data: list[_CurrentIssue] = Field(min_length=1, max_length=1)
    errors: list[object] = Field(default_factory=list[object], max_length=0)


class _Change(BaseModel):
    field: str
    to: str | None = None
    from_id: str | None = Field(default=None, alias="from")


class _Author(BaseModel):
    accountType: str


class _History(BaseModel):
    id: str
    created: datetime
    items: list[_Change]
    author: _Author | None = None


class _HistoryResponse(BaseModel):
    data: list[_History]
    pageInfo: _PageInfo
    errors: list[object] = Field(default_factory=list[object], max_length=0)


class _Comment(BaseModel):
    id: str = Field(pattern=r"^[0-9]+$")
    created: AwareDatetime
    updated: AwareDatetime | None = None
    author: _Author | None = None
    parent_id: str | None = Field(default=None, alias="parentId", coerce_numbers_to_str=True)


class _CommentResponse(BaseModel):
    data: list[_Comment]
    pageInfo: _PageInfo
    errors: list[object] = Field(default_factory=list[object], max_length=0)


def split_jql(jql: str) -> tuple[str, str]:
    """Split the predicate from its sort, ignoring ORDER BY inside quoted values."""

    # Ignore ORDER BY inside quoted JQL values, including escaped quotes.
    tokens = re.finditer(
        r"'[^'\\]*(?:\\.[^'\\]*)*'|\"[^\"\\]*(?:\\.[^\"\\]*)*\"|\border\s+by\b", jql, re.I
    )
    order = next((token.start() for token in tokens if token.group()[0] not in "'\""), len(jql))
    return jql[:order].strip(), jql[order:]


def scope_delivery_query(jql: str, project: str) -> str:
    if not jql or not project:
        return jql
    predicate, sort = split_jql(jql)
    if not predicate:
        raise PreflightError("Auto Delivery needs a Jira trigger predicate.")
    return f"({predicate}) AND project = {project} {sort}".strip()


@dataclass(frozen=True, slots=True)
class PreviewIssue:
    key: str
    summary: str


@dataclass(frozen=True, slots=True)
class JqlPreview:
    issues: tuple[PreviewIssue, ...] = ()
    error: QueryError | Literal["configuration", "missing"] | None = None


def _preview_summary(summary: str) -> str:
    clean = re.sub(
        r"""(?i)\b(token|secret|password|key)\s*[:=]\s*(['"]).*?\2""",
        r"\1: [REDACTED]",
        " ".join(summary.split()),
    )
    clean = sanitize_output(clean)
    clean = re.sub(
        r"(?i)\b(?:bearer\s+|secret\s*[:=]\s*)\S+|https?://\S+|\S+@\S+"
        r"|\b(?:gh[pousr]_|github_pat_|sk-)[\w-]{16,}",
        "[REDACTED]",
        clean,
    )
    return clean if len(clean) <= 180 else clean[:179] + "…"


async def preview_jql(settings: JiraSettings, draft: str) -> JqlPreview:
    """Read the first five project matches before either workflow applies claim history."""
    try:
        clause = validate_delivery_jql(draft)
        if not clause:
            return JqlPreview(error="syntax")
        scoped = validate_delivery_jql(scope_delivery_query(clause, settings.project))
    except (InvalidInputError, PreflightError):
        return JqlPreview(error="syntax")
    try:
        async with asyncio.timeout(15):
            code, payload = await run_twg_jira(
                "twg",
                "workitem",
                "query",
                "--jql",
                scoped,
                "--fields",
                "summary",
                "--first",
                "5",
                site=settings.site,
                environment=dict(os.environ, TWG_AGENT_DEFAULTS="1"),
                max_bytes=128 * 1024,
            )
        failure = query_failure(payload)
        if code or failure:
            return JqlPreview(error=failure or "unavailable")
        issues = _Response.model_validate_json(payload).matches(5)
    except FileNotFoundError:
        return JqlPreview(error="missing")
    except TimeoutError:
        return JqlPreview(error="timeout")
    except (OSError, ValueError):
        return JqlPreview(error="unavailable")
    keys = {issue.key for issue in issues}
    if len(keys) != len(issues) or any(key.rsplit("-", 1)[0] != settings.project for key in keys):
        return JqlPreview(error="unavailable")
    return JqlPreview(
        tuple(PreviewIssue(item.key, _preview_summary(item.summary)) for item in issues)
    )


def _exclude_claimed(jql: str, keys: frozenset[str]) -> str:
    if not keys:
        return jql
    if len(keys) > 32:
        return jql
    if any(not re.fullmatch(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*", key) for key in keys):
        raise ValueError("Invalid receipt key")
    clause, sorting = split_jql(jql)
    excluded = ", ".join(sorted(keys))
    filtered = f"({clause}) AND key NOT IN ({excluded}) {sorting}".strip()
    return filtered if len(filtered) <= 8000 else jql


class JiraDeliveryTrigger:
    """Bounded read-only Jira search, reusing the locally authenticated TWG CLI."""

    def __init__(
        self,
        binary: str = "twg",
        *,
        timeout_seconds: float = 30,
        environment: Mapping[str, str] | None = None,
    ) -> None:
        self.binary = binary
        self.timeout_seconds = timeout_seconds
        self.environment = dict(environment) if environment is not None else None

    async def find_candidate(
        self,
        jira_site: str,
        trigger_jql: str,
        *,
        excluded_keys: frozenset[str],
    ) -> JiraDeliveryCandidate | None:
        """Return the first unclaimed match, never treating an incomplete search as idle."""

        site = validate_delivery_jira_site(jira_site)
        jql = validate_delivery_jql(trigger_jql)
        if not site or not jql:
            raise PreflightError("Configure Auto Delivery's Jira site and trigger JQL in Settings.")
        try:
            return await asyncio.wait_for(
                self._find(site, jql, excluded_keys),
                timeout=self.timeout_seconds,
            )
        except TimeoutError as exc:
            raise PreflightError(
                "Auto Delivery Jira detection timed out; Codex was not started."
            ) from exc
        except OSError as exc:
            raise PreflightError(
                "Cannot start TWG for Jira detection. Check the local TWG installation."
            ) from exc
        except (ValidationError, ValueError) as exc:
            raise PreflightError(
                "Jira detection returned an invalid response; Codex was not started."
            ) from exc

    async def _find(
        self, site: str, jql: str, excluded_keys: frozenset[str]
    ) -> JiraDeliveryCandidate | None:
        filtered = _exclude_claimed(jql, excluded_keys)
        if excluded_keys and filtered == jql:
            matches = await self.search_page(site, jql)
            for match in matches:
                if match.key not in excluded_keys:
                    return JiraDeliveryCandidate(
                        match.key, match.summary, f"https://{site}/browse/{match.key}"
                    )
            if len(matches) == PAGE_SIZE:
                raise PreflightError("Jira search needs another page.")
            return None
        page = await self._search(site, filtered)
        if not page.issues:
            return None
        issue = page.issues[0]
        if issue.key in excluded_keys:
            raise ValueError("Jira returned an excluded key")
        return JiraDeliveryCandidate(issue.key, issue.summary, f"https://{site}/browse/{issue.key}")

    async def _search(self, site: str, jql: str) -> _Page:
        payload = await self._read(
            "query", "--jql", jql, "--fields", "summary", "--first", "1", site=site
        )
        reply = _Response.model_validate_json(payload)
        reply.matches(1)
        return reply.data

    async def search_page(
        self, jira_site: str, trigger_jql: str, *, ordered: bool = False, after: str | None = None
    ) -> tuple[JiraMatch, ...]:
        """TWG may omit paging metadata. Seek by key in a separate ordered sweep."""
        site = validate_delivery_jira_site(jira_site)
        jql = validate_delivery_jql(trigger_jql)
        if not site or not jql:
            raise PreflightError("Configure Auto Delivery's Jira site and trigger JQL in Settings.")
        if ordered:
            predicate, _ = split_jql(jql)
            if after is not None:
                if not re.fullmatch(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*", after):
                    raise PreflightError("Invalid Delivery search position.")
                predicate = f"({predicate}) AND key > {after}"
            jql = validate_delivery_jql(f"{predicate} ORDER BY key ASC")
        try:
            payload = await self._read(
                "query",
                "--jql",
                jql,
                "--fields",
                "summary,updated",
                "--first",
                str(PAGE_SIZE),
                site=site,
            )
            issues = _Response.model_validate_json(payload).matches(PAGE_SIZE)
            keys = {issue.key for issue in issues}
            if len(keys) != len(issues) or after in keys:
                raise ValueError("Jira search did not advance.")
            return tuple(issues)
        except (OSError, ValueError) as exc:
            raise PreflightError("Unable to read the Jira candidate page.") from exc

    async def reentered(
        self,
        jira_site: str,
        trigger_jql: str,
        key: str,
        *,
        finished_at: datetime,
        consumed_event_id: str | None = None,
        require_blocker_reply: bool = False,
        blocker_comment_id: str | None = None,
        attempt_started_at: datetime | None = None,
    ) -> JiraDeliveryCandidate | None:
        """Require a complete, newer status transition AND a current match to all entry gates."""

        site = validate_delivery_jira_site(jira_site)
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*-[1-9][0-9]*", key):
            raise PreflightError("Invalid Delivery Jira key.")
        clause = validate_delivery_jql(trigger_jql)
        predicate = re.sub(r"'[^'\\]*(?:\\.[^'\\]*)*'|\"[^\"\\]*(?:\\.[^\"\\]*)*\"", "?", clause)
        if re.search(r"\bstatus\s*(?:=|in\s*\()", predicate, re.I) is None:
            return None  # No explicit entry state: a move to Block must not authorize a retry.
        query, _ = split_jql(clause)
        scoped = f"({query}) AND key = {key}"
        try:
            async with asyncio.timeout(self.timeout_seconds):
                match = await self._search(site, validate_delivery_jql(scoped))
                if not match.issues:
                    return None
                if match.issues[0].key != key:
                    raise ValueError("Jira returned a different resume candidate.")
                current = _CurrentResponse.model_validate_json(
                    await self._read("get", key, "--fields", "status", site=site)
                ).data[0]
                if current.key != key:
                    raise ValueError("Jira returned a different workitem.")
                latest = await self._latest_status_change(site, key)
                if latest is None or latest.created <= finished_at:
                    return None
                if latest.id == consumed_event_id:
                    return None
                if latest.author is None or latest.author.accountType != "atlassian":
                    return None
                if not any(
                    item.field == "status"
                    and item.to == current.status.id
                    and item.to != item.from_id
                    for item in latest.items
                ):
                    return None
                replies: tuple[str, ...] = ()
                if require_blocker_reply:
                    replies = await self._blocker_replies(
                        site, key, blocker_comment_id, finished_at, attempt_started_at
                    )
                    if not replies:
                        return None
                issue = match.issues[0]
                return JiraDeliveryCandidate(
                    key, issue.summary, f"https://{site}/browse/{key}", latest.id, replies
                )
        except (OSError, TimeoutError, ValueError) as exc:
            raise PreflightError(
                "Unable to verify Jira re-entry; Delivery was not resumed."
            ) from exc

    async def _latest_status_change(self, site: str, key: str) -> _History | None:
        cursor: str | None = None
        latest: _History | None = None
        for _ in range(20):
            arguments = ("--after", cursor) if cursor else ()
            page = _HistoryResponse.model_validate_json(
                await self._read(
                    "changelog", "query", "--issue-id", key, "--first", "100", *arguments, site=site
                )
            )
            for history in page.data:
                if history.created.utcoffset() is None:
                    raise ValueError("Jira changelog timestamp has no timezone.")
                if any(item.field == "status" for item in history.items) and (
                    latest is None or history.created > latest.created
                ):
                    latest = history
            if not page.pageInfo.hasNextPage:
                return latest
            next_cursor = page.pageInfo.nextCursor
            if not next_cursor or next_cursor == cursor:
                raise ValueError("Incomplete Jira status history.")
            cursor = next_cursor
        raise ValueError("Jira status history exceeds the detection limit.")

    async def _blocker_replies(
        self,
        site: str,
        key: str,
        blocker_comment_id: str | None,
        finished_at: datetime,
        attempt_started_at: datetime | None,
    ) -> tuple[str, ...]:
        comments = await self._comments(site, key)
        blocker = next((comment for comment in comments if comment.id == blocker_comment_id), None)
        since = finished_at
        if blocker is not None:
            posted_at = blocker.updated or blocker.created
            # An unchanged comment from an older attempt cannot make its replies fresh again.
            if attempt_started_at is None or posted_at >= attempt_started_at:
                since = posted_at
        return tuple(
            comment.id
            for comment in sorted(comments, key=lambda item: item.created)
            if comment.id != blocker_comment_id
            and comment.created > since
            and comment.author is not None
            and comment.author.accountType == "atlassian"
            and comment.parent_id in {None, blocker_comment_id}
        )

    async def _comments(self, site: str, key: str) -> list[_Comment]:
        cursor: str | None = None
        comments: list[_Comment] = []
        for _ in range(20):
            arguments = ("--after", cursor) if cursor else ()
            page = _CommentResponse.model_validate_json(
                await self._read(
                    "comment", "query", "--issue-id", key, "--first", "100", *arguments, site=site
                )
            )
            comments.extend(page.data)
            if not page.pageInfo.hasNextPage:
                return comments
            next_cursor = page.pageInfo.nextCursor
            if not next_cursor or next_cursor == cursor:
                raise ValueError("Incomplete Jira comments.")
            cursor = next_cursor
        raise ValueError("Jira comments exceed the detection limit.")

    async def _read(self, *arguments: str, site: str) -> bytes:
        code, payload = await run_twg_jira(
            self.binary, "workitem", *arguments, site=site, environment=self.environment
        )
        if code:
            raise PreflightError(
                "Jira detection failed. Check TWG access and the trigger JQL; "
                "Codex was not started."
            )
        return payload
