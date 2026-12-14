"""Resolve Jira board labels to project workflow statuses for Auto Test."""

from __future__ import annotations

import asyncio
import os
from collections import defaultdict

from pydantic import BaseModel, Field

from lumon.auto_test.config import (
    DEFAULT_BLOCKED_STATUS,
    DEFAULT_DONE_STATUS,
    DEFAULT_QA_STATUS,
    JiraStatusName,
    jira_status_matches,
)
from lumon.auto_test.model import Record
from lumon.errors import PreflightError
from lumon.tools.twg_jira import run_twg_jira


class JiraColumn(Record):
    label: str
    status: JiraStatusName
    aliases: tuple[str, ...]


class _Reply[T](BaseModel):
    data: T
    error: object | None = None
    errors: list[object] | None = None
    ok: bool | None = None


class _Board(BaseModel):
    id: int = Field(gt=0)


class _Boards(BaseModel):
    boards: list[_Board]
    startAt: int
    isLast: bool


class _StatusRef(BaseModel):
    id: str


class _Status(_StatusRef):
    name: JiraStatusName


class _Statuses(BaseModel):
    statuses: list[_Status]


class _Column(BaseModel):
    name: str = Field(min_length=1)
    statuses: list[_StatusRef]


class _ColumnConfig(BaseModel):
    columns: list[_Column]


class _Scope(_Board):
    columnConfig: _ColumnConfig


async def _read[T](model: type[_Reply[T]], site: str, namespace: str, *args: str) -> T:
    code, payload = await run_twg_jira(
        "twg", namespace, *args, site=site, environment=dict(os.environ, TWG_AGENT_DEFAULTS="1")
    )
    reply = model.model_validate_json(payload)
    if code or reply.ok is False or reply.error or reply.errors:
        raise PreflightError("Cannot read Jira board columns. Check the Jira connection.")
    return reply.data


async def _board_ids(site: str, project: str) -> list[int]:
    ids: list[int] = []
    for _ in range(20):
        page = await _read(
            _Reply[_Boards],
            site,
            "board",
            "query",
            "--project",
            project,
            "--start-at",
            str(len(ids)),
            "--max-results",
            "50",
        )
        if page.startAt != len(ids) or len(page.boards) > 50:
            break
        ids.extend(board.id for board in page.boards)
        if page.isLast:
            return list(dict.fromkeys(ids))
        if not page.boards:
            break
    raise PreflightError("Jira returned an incomplete board list.")


async def _columns(site: str, project: str, board_id: int) -> list[_Column]:
    scope = await _read(
        _Reply[_Scope],
        site,
        "board",
        "scope",
        "query",
        "--id",
        str(board_id),
        "--project",
        project,
    )
    if scope.id != board_id:
        raise PreflightError("Jira returned a different board.")
    return scope.columnConfig.columns


def _options(columns: list[_Column], project: _Statuses) -> tuple[JiraColumn, ...]:
    # Cross-project boards can include statuses that this project cannot use.
    statuses = {item.id: item.name for item in project.statuses}
    labels: dict[str, list[str]] = defaultdict(list)
    targets: dict[str, set[str]] = defaultdict(set)
    for column in columns:
        for ref in column.statuses:
            name = statuses.get(ref.id)
            if name and column.name not in labels[name]:
                labels[name].append(column.name)
                targets[column.name].add(name)

    options: list[JiraColumn] = []
    for status, names in labels.items():
        label = " / ".join(names)
        if any(len(targets[name]) > 1 for name in names):
            label = f"{label} · {status}"
        aliases = tuple(
            old
            for old in (DEFAULT_QA_STATUS, DEFAULT_BLOCKED_STATUS, DEFAULT_DONE_STATUS)
            if old not in labels and jira_status_matches(status, old)
        )
        options.append(JiraColumn(label=label, status=status, aliases=aliases))
    return tuple(options)


async def jira_columns(site: str, project: str) -> tuple[JiraColumn, ...]:
    if not site or not project:
        raise PreflightError("Configure the Workspace Jira site and project first.")
    try:
        async with asyncio.timeout(25):
            async with asyncio.TaskGroup() as lookups:
                board_ids = lookups.create_task(_board_ids(site, project))
                statuses = lookups.create_task(
                    _read(
                        _Reply[_Statuses], site, "space", "status", "query", "--id-or-key", project
                    )
                )
            boards = board_ids.result()
            columns: list[_Column] = []
            for offset in range(0, len(boards), 4):
                batch = boards[offset : offset + 4]
                async with asyncio.TaskGroup() as lookups:
                    scopes = [
                        lookups.create_task(_columns(site, project, board)) for board in batch
                    ]
                for scope in scopes:
                    columns.extend(scope.result())
            return _options(columns, statuses.result())
    except (TimeoutError, ExceptionGroup) as exc:
        raise PreflightError("Cannot read Jira board columns. Check the Jira connection.") from exc
