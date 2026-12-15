"""Execution-scoped model usage. Only structured counters and identifiers leave a run."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import Generator
from contextlib import closing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, ValidationError

from lumon.errors import PreflightError
from lumon.scenarios import Feature as Feature
from lumon.tools.storage import connect_sqlite

_logger = logging.getLogger(__name__)


class Tokens(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True)

    input: int
    cached: int
    output: int
    reasoning: int
    cache_write: int = 0


# Standard short-context equivalents per 1M tokens (input, cache read, output).
# https://developers.openai.com/api/docs/pricing and https://learn.chatgpt.com/docs/pricing
# Snapshot equivalents at execution time. Never infer a rate from a similar model name.
_USD = {
    "gpt-6.3-astra": (8, 0.40, 40),
    "gpt-6.2-sol": (2, 0.10, 10),
    "gpt-6.1-terra": (1, 0.05, 5),
    "gpt-6-luna": (0.10, 0.01, 0.50),
}
_CREDITS = {
    "gpt-6.3-astra": (200, 10, 1000),
    "gpt-6.2-astra": (200, 10, 1000),
    "gpt-6-astra": (250, 25, 1250),
    "gpt-6.2-sol": (50, 2.5, 250),
    "gpt-6.1-sol": (50, 2.5, 250),
    "gpt-6.1-terra": (25, 1.25, 125),
    "gpt-6-sol": (50, 5, 250),
    "gpt-6-luna": (2.5, 0.25, 12.5),
    "gpt-5.6-sol": (125, 12.5, 750),
    "gpt-5.6-terra": (50, 5, 300),
    "gpt-5.6-luna": (5, 0.5, 30),
}


def _estimate(tokens: Tokens, rates: tuple[float, float, float] | None) -> float | None:
    if rates is None:
        return None
    ordinary = tokens.input - tokens.cached
    return (ordinary * rates[0] + tokens.cached * rates[1] + tokens.output * rates[2]) / 1e6


class UsageTurn(BaseModel):
    model: str
    tokens: Tokens | None
    active_ms: int
    usd: float | None
    credits: float | None


class UsageRecord(BaseModel):
    workspace_id: UUID
    run_id: str
    feature: Feature
    flow_id: str | None
    issue_key: str | None
    started_at: datetime
    duration_ms: int
    effort: str
    status: str
    turns: tuple[UsageTurn, ...]


class UsagePage(BaseModel):
    workspaces: dict[UUID, str]
    records: list[UsageRecord]
    before: int | None = None


@dataclass(slots=True)
class Turn:
    model: str
    started: float = field(default_factory=time.monotonic)
    finished: float | None = None
    tokens: Tokens | None = None
    tools: set[str] = field(default_factory=set[str])
    paused_at: float | None = None
    paused_seconds: float = 0

    def tool(self, identifier: str, *, started: bool) -> None:
        # Parallel tool calls share a single pause interval.
        if started:
            if not self.tools:
                self.paused_at = time.monotonic()
            self.tools.add(identifier)
        else:
            self.tools.discard(identifier)
            if not self.tools and self.paused_at is not None:
                self.paused_seconds += time.monotonic() - self.paused_at
                self.paused_at = None

    def snapshot(self, now: float) -> UsageTurn:
        elapsed = (self.paused_at or self.finished or now) - self.started - self.paused_seconds
        # Cache writes have duration-dependent API prices. No duration is reported here.
        usd = None
        credits = None
        if self.tokens is not None:
            if not self.tokens.cache_write:
                usd = _estimate(self.tokens, _USD.get(self.model))
            credits = _estimate(self.tokens, _CREDITS.get(self.model))
        return UsageTurn(
            model=self.model,
            tokens=self.tokens,
            active_ms=max(0, round(elapsed * 1000)),
            usd=usd,
            credits=credits,
        )


@dataclass(slots=True)
class Execution:
    model: str
    flow_id: str | None
    status: str = "failed"
    turns: list[Turn] = field(default_factory=list[Turn])


_active: ContextVar[Execution | None] = ContextVar("lumon_usage", default=None)


def start_turn() -> Turn | None:
    run = _active.get()
    if run is None:
        return None
    turn = Turn(run.model)
    run.turns.append(turn)
    return turn


@contextmanager
def record_usage(
    root: Path,
    workspace_id: UUID,
    feature: Feature,
    *,
    model: str,
    effort: str,
    run_id: str | None = None,
    flow_id: str | None = None,
    issue_key: str | None = None,
) -> Generator[Execution, None, None]:
    """Bind one logical execution across child tasks and retries, independent of other runs."""
    run = Execution(model, flow_id)
    started_at = datetime.now(UTC)
    start = time.monotonic()
    binding = _active.set(run)
    try:
        yield run
    except asyncio.CancelledError:
        run.status = "cancelled"
        raise
    finally:
        _active.reset(binding)
        if run.turns:
            end = time.monotonic()
            record = UsageRecord(
                workspace_id=workspace_id,
                feature=feature,
                run_id=run_id or str(uuid4()),
                issue_key=issue_key,
                flow_id=run.flow_id,
                started_at=started_at,
                duration_ms=round((end - start) * 1000),
                effort=effort,
                status=run.status,
                turns=tuple(turn.snapshot(end) for turn in run.turns),
            )
            _save(root, record)


def _save(root: Path, record: UsageRecord) -> None:
    path = root / "usage.sqlite3"
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.touch(mode=0o600, exist_ok=True)
        with closing(connect_sqlite(path)) as connection, connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS executions (
                     id INTEGER PRIMARY KEY, workspace TEXT NOT NULL, started TEXT NOT NULL,
                     payload TEXT NOT NULL
                   )"""
            )
            connection.execute("CREATE INDEX IF NOT EXISTS by_time ON executions(started)")
            connection.execute(
                "INSERT INTO executions (workspace, started, payload) VALUES (?, ?, ?)",
                (str(record.workspace_id), record.started_at.isoformat(), record.model_dump_json()),
            )
    except (OSError, sqlite3.Error, PreflightError):
        # An unavailable metrics store must never interrupt the user's actual work.
        _logger.warning("Could not persist Lumon token usage.")


def usage_page(
    root: Path,
    workspaces: dict[UUID, str],
    start: datetime,
    end: datetime,
    before: int | None = None,
    *,
    limit: int = 500,
) -> UsagePage:
    """Read a bounded window of registered Workspace records without creating the store."""
    path = root / "usage.sqlite3"
    page = UsagePage(workspaces=workspaces, records=[])
    if not path.is_file() or not workspaces:
        return page
    marks = ",".join("?" for _ in workspaces)
    query = f"""SELECT id, payload FROM executions WHERE workspace IN ({marks})
                AND started >= ? AND started < ? AND id < ? ORDER BY id DESC LIMIT ?"""
    params = (
        *(str(key) for key in workspaces),
        start.astimezone(UTC).isoformat(),
        end.astimezone(UTC).isoformat(),
        before if before is not None else 2**63 - 1,
        limit + 1,
    )
    with closing(connect_sqlite(path, readonly=True)) as connection:
        rows = connection.execute(query, params).fetchall()
    for _, payload in rows[:limit]:
        try:
            record = UsageRecord.model_validate_json(payload)
        except ValidationError:
            _logger.warning("Skipped an invalid usage record.")
            continue
        if record.workspace_id in workspaces:
            page.records.append(record)
    if len(rows) > limit:
        page.before = rows[limit - 1][0]
    return page
