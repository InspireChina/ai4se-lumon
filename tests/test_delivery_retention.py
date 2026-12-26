"""Fixed work per poll across scheduler processes and long-lived histories."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from lumon.delivery.discovery import Discovery
from lumon.delivery.execution import run_poll
from lumon.delivery.model import DeliveryPoll, DeliveryPollState, DeliveryRun, DeliveryState
from lumon.delivery.scheduler import delivery_lock
from lumon.delivery.store import DeliveryRunStore
from lumon.errors import PreflightError
from lumon.tools.jira_delivery import JiraDeliveryTrigger
from lumon.workspace.settings import AutoDeliverySettings

NOW = datetime(2026, 11, 10, tzinfo=UTC)
SETTINGS = AutoDeliverySettings(
    enabled=True,
    jira_site="test.atlassian.net",
    jira_project="TEST",
    trigger_jql="status = Ready ORDER BY Rank ASC",
)


def issue(number: int, *, stale: bool = False) -> dict[str, str]:
    updated = NOW - timedelta(days=1) if stale else NOW + timedelta(days=1)
    return {"key": f"TEST-{number}", "summary": "Test", "updated": updated.isoformat()}


class Search(JiraDeliveryTrigger):
    def __init__(self, numbers: range) -> None:
        super().__init__()
        self.numbers = numbers
        self.queries: list[str] = []
        self.checked: list[str] = []
        self.stale = False

    async def _read(self, *arguments: str, site: str) -> bytes:
        assert site == SETTINGS.jira_site
        assert arguments[0] == "query"
        query = arguments[2]
        self.queries.append(query)
        assert len(query) <= 8000 and "NOT IN" not in query
        if " AND key = " in query:
            self.checked.append(query.rsplit(" ", 1)[-1])
            if self.checked == ["TEST-2"]:
                raise OSError("failed")
            return b'{"data":{"issues":[]}}'
        assert "summary,updated" in arguments
        start = 0
        if "key > TEST-" in query:
            start = int(query.split("key > TEST-")[1].split()[0])
        numbers = [number for number in self.numbers if number > start][:50]
        rows = [issue(n, stale=self.stale or n == 1) for n in numbers]
        return json.dumps({"data": {"issues": rows}}).encode()


def test_seek_survives_new_process_without_rescanning_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = DeliveryRunStore()
    owner = uuid4()
    for n in range(1, 1001):
        run = DeliveryRun.claim(
            str(n),
            f"TEST-{n}",
            "Old",
            workspace_id=owner,
            jira_url=f"https://test.atlassian.net/browse/TEST-{n}",
        )
        store.save(tmp_path, replace(run, state=DeliveryState.FAILED, finished_at=NOW))
    store.delete_history(tmp_path, "1")
    trigger = Search(range(1, 51))
    trigger.stale = True
    selection = asyncio.run(Discovery(store, tmp_path, owner, SETTINGS, trigger, NOW).select())
    assert not selection.candidate and selection.more
    assert len(trigger.queries) == 2 and not trigger.checked
    assert trigger.queries[0].endswith("ORDER BY Rank ASC")

    def no_scan(self: DeliveryRunStore, workspace: Path) -> None:
        pytest.fail("A warm poll must not enumerate the history.")

    monkeypatch.setattr(DeliveryRunStore, "history", no_scan)
    monkeypatch.setattr(DeliveryRunStore, "list", no_scan)
    trigger.numbers = range(1, 1002)
    for _ in range(19):
        probe = Discovery(DeliveryRunStore(), tmp_path, owner, SETTINGS, trigger, NOW)
        assert not asyncio.run(probe.select()).candidate
    found = asyncio.run(
        Discovery(DeliveryRunStore(), tmp_path, owner, SETTINGS, trigger, NOW).select()
    )
    assert found.candidate and found.candidate.key == "TEST-1001"
    assert len(trigger.queries) == 42 and not trigger.checked


def test_retry_rotation_skips_stale_active_and_completed_even_on_error(tmp_path: Path) -> None:
    store = DeliveryRunStore()
    owner = uuid4()
    states = (
        DeliveryState.BLOCKED,
        DeliveryState.STOPPED,
        DeliveryState.COMPLETED,
        DeliveryState.RUNNING,
        DeliveryState.FAILED,
    )
    for i, state in enumerate(states, 1):
        story = DeliveryRun.claim(
            str(i),
            f"TEST-{i}",
            "Test",
            workspace_id=owner,
            jira_url=f"https://test.atlassian.net/browse/TEST-{i}",
        )
        store.save(tmp_path, replace(story, state=state, finished_at=NOW))
    trigger = Search(range(1, 6))
    with pytest.raises(PreflightError):
        asyncio.run(Discovery(store, tmp_path, owner, SETTINGS, trigger, NOW).select())
    check = Discovery(DeliveryRunStore(), tmp_path, owner, SETTINGS, trigger, NOW)
    assert not asyncio.run(check.select()).candidate
    assert trigger.checked == ["TEST-2", "TEST-5"]
    assert len(trigger.queries) == 4
    # The failed query is retried. A verified miss at the same Jira revision is cached.
    asyncio.run(check.select())
    asyncio.run(check.select())
    assert trigger.checked == ["TEST-2", "TEST-5", "TEST-2"]
    asyncio.run(replace(check, now=NOW + timedelta(hours=2)).select())
    assert len(trigger.checked) == 4


def test_large_exclusion_set_never_enters_jql() -> None:
    trigger = Search(range(1, 4))
    keys = frozenset(f"TEST-{i}" for i in range(2, 20_000))
    candidate = asyncio.run(
        trigger.find_candidate(SETTINGS.jira_site, SETTINGS.trigger_jql, excluded_keys=keys)
    )
    assert candidate and candidate.key == "TEST-1"
    assert trigger.queries == [SETTINGS.trigger_jql]


def test_idle_polls_age_out_without_losing_dashboard_activity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = DeliveryRunStore()
    owner = uuid4()
    for n in range(55):
        poll = DeliveryPoll(
            uuid4().hex,
            owner,
            DeliveryPollState.IDLE,
            NOW + timedelta(minutes=n),
            finished_at=NOW + timedelta(minutes=n + 1),
        )
        store.save_poll(tmp_path, poll)
    foreign = DeliveryPoll(uuid4().hex, uuid4(), DeliveryPollState.IDLE, NOW, finished_at=NOW)
    store.save_poll(tmp_path, foreign)

    async def empty(self: JiraDeliveryTrigger, *args: str, site: str) -> bytes:
        return b'{"data":{"issues":[]}}'

    monkeypatch.setattr(JiraDeliveryTrigger, "_read", empty)
    for _ in range(3):
        asyncio.run(run_poll(tmp_path, owner, SETTINGS))
    polls = DeliveryRunStore().list_polls(tmp_path)
    assert foreign in polls and len(polls) == 51
    assert all(store.activity(tmp_path, poll.run_id) for poll in polls[:3])
    assert len([path for path in (tmp_path / "lumon/runs").iterdir() if path.is_dir()]) == 51


def test_scheduler_after_restart_recovers_orphan_even_with_old_index(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = uuid4()
    state = tmp_path / "state"
    store = DeliveryRunStore(state)
    run = DeliveryRun.claim("one", "TEST-1", "Test", workspace_id=owner, poll_id="lost")
    store.save(tmp_path, run)
    store.save_poll(tmp_path, DeliveryPoll("lost", owner, DeliveryPollState.FAILED, NOW))
    # Keep a matching generation marker, as on an upgrade from the old poll-only index.
    with closing(sqlite3.connect(store.index(tmp_path).path)) as db:
        db.executescript("""
            DROP INDEX running_claims;
            ALTER TABLE claims DROP COLUMN state;
            PRAGMA user_version=1;
        """)

    async def empty(self: JiraDeliveryTrigger, *args: str, site: str) -> bytes:
        assert store.load(tmp_path, run.run_id).recovery == "interrupted"
        return b'{"data":{"issues":[]}}'

    async def tick() -> None:
        async with delivery_lock(state, owner):
            result = await run_poll(tmp_path, owner, SETTINGS, state_root=state)
        assert result.final_text == "AUTO_DELIVERY_IDLE"

    monkeypatch.setattr(JiraDeliveryTrigger, "_read", empty)
    asyncio.run(tick())
    recovered = store.load(tmp_path, run.run_id)
    assert recovered.state == DeliveryState.FAILED and recovered.attempt == 1
    assert recovered.finished_at is None

    def no_scan(self: DeliveryRunStore, workspace: Path) -> None:
        pytest.fail("A warm recovery check must not scan history.")

    monkeypatch.setattr(DeliveryRunStore, "history", no_scan)
    asyncio.run(tick())
    assert store.load(tmp_path, run.run_id) == recovered


def test_index_rebuild_after_different_state_root_writes(tmp_path: Path) -> None:
    first = DeliveryRunStore(tmp_path / "state")
    other = DeliveryRunStore(tmp_path / "other")
    owner = uuid4()
    first.index(tmp_path)
    story = DeliveryRun.claim("one", "TEST-1", "Example", workspace_id=owner, poll_id="poll")
    other.save(tmp_path, story)
    assert first.for_poll(tmp_path, "poll") == (story,)
    first.save(tmp_path, replace(story, poll_id="another"))
    assert other.for_poll(tmp_path, "poll") == ()
    assert first.index(tmp_path).lookup(owner, SETTINGS, ["TEST-1"]) == {"TEST-1": "one"}


def test_partial_search_cannot_report_idle(monkeypatch: pytest.MonkeyPatch) -> None:
    async def incomplete(self: JiraDeliveryTrigger, *args: str, site: str) -> bytes:
        return b'{"data":{"issues":[]},"pageInfo":{"hasNextPage":true}}'

    monkeypatch.setattr(JiraDeliveryTrigger, "_read", incomplete)
    with pytest.raises(PreflightError):
        asyncio.run(JiraDeliveryTrigger().search_page(SETTINGS.jira_site, SETTINGS.trigger_jql))
