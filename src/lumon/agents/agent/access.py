"""Feishu member and group grants shared by the local dashboard and daemon."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal
from uuid import uuid4

from lumon.agents.agent.model import InboundMessage

AccessKind = Literal["user", "group"]
AccessStatus = Literal["pending", "allowed", "ignored"]


@dataclass(frozen=True, slots=True)
class AccessEntry:
    kind: AccessKind
    subject_id: str
    status: AccessStatus
    last_seen: datetime
    name: str | None = None


@dataclass(frozen=True, slots=True)
class Admission:
    approved: InboundMessage | None = None
    missing_access: bool = False


class AgentAccess:
    """Only observed identities can be approved. A new grant never revives old work."""

    def __init__(
        self,
        connect: Callable[[], AbstractContextManager[sqlite3.Connection]],
        now: Callable[[], datetime],
    ) -> None:
        self._connect = connect
        self._now = now

    def entries(self, app_id: str) -> tuple[AccessEntry, ...]:
        with self._connect() as connection:
            rows = connection.execute(
                """SELECT kind, subject_id, status, last_seen FROM agent_access
                   WHERE app_id = ? ORDER BY last_seen DESC, subject_id""",
                (app_id,),
            )
            return tuple(
                AccessEntry(
                    row["kind"],
                    row["subject_id"],
                    row["status"],
                    datetime.fromisoformat(row["last_seen"]),
                )
                for row in rows
            )

    def update(self, app_id: str, kind: AccessKind, subject_id: str, status: AccessStatus) -> bool:
        """Return false for stale actions. Removing a grant puts it back in Pending."""
        with self._connect() as connection:
            cursor = connection.execute(
                """UPDATE agent_access SET status = ?, grant_id = ?, granted_ms = ?
                   WHERE app_id = ? AND kind = ? AND subject_id = ? AND status != ?""",
                (
                    status,
                    uuid4().hex if status == "allowed" else None,
                    int(self._now().timestamp() * 1000) if status == "allowed" else None,
                    app_id,
                    kind,
                    subject_id,
                    status,
                ),
            )
            return cursor.rowcount == 1

    def admit(self, app_id: str, message: InboundMessage) -> InboundMessage | None:
        return self.evaluate(app_id, message).approved

    def evaluate(self, app_id: str, message: InboundMessage) -> Admission:
        """Register candidates before loading quoted content. Never retain denied payloads."""
        if not app_id or not message.admitted or not message.sender_id or not message.chat_id:
            return Admission()
        subjects: list[tuple[AccessKind, str]] = [("user", message.sender_id)]
        if message.is_group:
            subjects.append(("group", message.chat_id))
        seen = self._now().isoformat()
        with self._connect() as connection:
            connection.executemany(
                """INSERT INTO agent_access(app_id, kind, subject_id, last_seen)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(app_id, kind, subject_id) DO UPDATE
                   SET last_seen = excluded.last_seen""",
                [(app_id, kind, subject, seen) for kind, subject in subjects],
            )
            return _decision(connection, app_id, message)

    def permits(self, app_id: str, message: InboundMessage) -> bool:
        if not message.access_key or not message.admitted:
            return False
        with self._connect() as connection:
            approved = _decision(connection, app_id, message).approved
            return approved is not None and approved.access_key == message.access_key


def _decision(connection: sqlite3.Connection, app_id: str, message: InboundMessage) -> Admission:
    # Read both grants in one snapshot. A group grant never implies membership.
    rows = connection.execute(
        """SELECT grant_id, granted_ms FROM agent_access
           WHERE app_id = ? AND status = 'allowed'
             AND ((kind = 'user' AND subject_id = ?) OR (kind = 'group' AND subject_id = ?))
           ORDER BY kind""",
        (app_id, message.sender_id, message.chat_id if message.is_group else None),
    ).fetchall()
    if len(rows) != (2 if message.is_group else 1):
        return Admission(missing_access=True)
    if message.sent_ms is not None and message.sent_ms <= max(row["granted_ms"] for row in rows):
        return Admission()
    key = ".".join(row["grant_id"] for row in rows)
    return Admission(approved=replace(message, access_key=key))
