"""Choose fresh work first and verify at most one potential retry per poll."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from uuid import UUID

from lumon.delivery.index import DeliveryIndex
from lumon.delivery.model import DeliveryRun, DeliveryState
from lumon.delivery.store import DeliveryRunStore
from lumon.errors import PreflightError
from lumon.tools.jira_delivery import (
    PAGE_SIZE,
    JiraDeliveryCandidate,
    JiraDeliveryTrigger,
    JiraMatch,
    scope_delivery_query,
)
from lumon.workspace.settings import AutoDeliverySettings


def matches_jira_scope(run: DeliveryRun, settings: AutoDeliverySettings) -> bool:
    if not settings.jira_project:
        return True
    return (
        run.story_key.startswith(settings.jira_project + "-")
        and run.jira_url == f"https://{settings.jira_site}/browse/{run.story_key}"
    )


@dataclass(frozen=True, slots=True)
class Selection:
    candidate: JiraDeliveryCandidate | None = None
    previous: DeliveryRun | None = None
    more: bool = False


@dataclass(frozen=True, slots=True)
class Discovery:
    store: DeliveryRunStore
    workspace: Path
    workspace_id: UUID
    settings: AutoDeliverySettings
    trigger: JiraDeliveryTrigger
    now: datetime

    @property
    def query(self) -> str:
        return scope_delivery_query(self.settings.trigger_jql, self.settings.jira_project)

    async def select(self) -> Selection:
        index = self.store.index(self.workspace)
        ids = index.small_history()
        if len(ids) < 2:
            return await self._single(index, ids)
        site = self.settings.jira_site
        scope = hashlib.sha256(f"{self.workspace_id}:{site}:{self.query}".encode()).hexdigest()
        after = index.cursor(scope)
        head = await self.trigger.search_page(site, self.query)
        if fresh := self._fresh(index, head):
            return Selection(fresh)
        if len(head) == PAGE_SIZE:
            page = await self.trigger.search_page(site, self.query, ordered=True, after=after)
            if fresh := self._fresh(index, page):
                return Selection(fresh)
        else:
            # A short page contains the entire current scope. Rotate locally.
            page = tuple(sorted(head, key=lambda issue: issue.key))
            if after:
                page = tuple(issue for issue in page if issue.key > after) or page
        return await self._sweep(index, scope, page)

    async def _single(self, index: DeliveryIndex, ids: tuple[str, ...]) -> Selection:
        """Keep the single-result TWG fast path when at most one Story exists."""
        previous = self.store.load(self.workspace, ids[0]) if ids else None
        keys = frozenset[str]()
        if previous and previous.workspace_id in (None, self.workspace_id):
            key = previous.story_key.upper()
            if index.lookup(self.workspace_id, self.settings, [key]):
                keys = frozenset({key})
        candidate = await self.trigger.find_candidate(
            self.settings.jira_site, self.query, excluded_keys=keys
        )
        if candidate or not previous or not keys:
            return Selection(candidate)
        return await self._retry(previous, more=False)

    def _claims(self, index: DeliveryIndex, page: tuple[JiraMatch, ...]) -> dict[str, str | None]:
        project = self.settings.jira_project
        if project and any(not item.key.startswith(project + "-") for item in page):
            raise PreflightError("Jira returned a Story outside the configured project.")
        return index.lookup(self.workspace_id, self.settings, (item.key for item in page))

    def _fresh(
        self, index: DeliveryIndex, page: tuple[JiraMatch, ...]
    ) -> JiraDeliveryCandidate | None:
        claims = self._claims(index, page)
        for item in page:
            if item.key not in claims:
                return JiraDeliveryCandidate(
                    item.key, item.summary, f"https://{self.settings.jira_site}/browse/{item.key}"
                )
        return None

    async def _sweep(
        self, index: DeliveryIndex, scope: str, page: tuple[JiraMatch, ...]
    ) -> Selection:
        claims = self._claims(index, page)
        checks = index.recent_checks(scope, (key for key in claims.values() if key), self.now)
        full = len(page) == PAGE_SIZE
        for item in page:
            run_id = claims.get(item.key)
            if not run_id or (item.updated and checks.get(run_id) == item.updated.isoformat()):
                continue
            previous = self.store.load(self.workspace, run_id)
            if previous.story_key != item.key or not self._eligible(previous):
                continue
            if item.updated and previous.finished_at and item.updated <= previous.finished_at:
                continue
            # Advance before slow I/O. A single bad changelog cannot starve other cards.
            more = full or item != page[-1]
            index.advance(scope, item.key if more else None)
            selection = await self._retry(previous, more=more)
            if item.updated and not selection.candidate:
                index.remember_check(run_id, scope, item.updated, self.now)
            return selection
        index.advance(scope, page[-1].key if full else None)
        return Selection(more=full)

    def _eligible(self, run: DeliveryRun) -> bool:
        return (
            run.workspace_id in (None, self.workspace_id)
            and matches_jira_scope(run, self.settings)
            and run.finished_at is not None
            and run.state in {DeliveryState.FAILED, DeliveryState.BLOCKED, DeliveryState.STOPPED}
        )

    async def _retry(self, previous: DeliveryRun, *, more: bool) -> Selection:
        if previous.finished_at is None or not self._eligible(previous):
            return Selection(more=more)
        candidate = await self.trigger.reentered(
            self.settings.jira_site,
            self.query,
            previous.story_key,
            finished_at=previous.finished_at,
            consumed_event_id=previous.jira_reentry_id,
            require_blocker_reply=previous.state == DeliveryState.BLOCKED,
            blocker_comment_id=previous.blocker_comment_id,
            attempt_started_at=previous.attempt_started_at or previous.started_at,
        )
        return Selection(candidate, previous if candidate else None, more)
