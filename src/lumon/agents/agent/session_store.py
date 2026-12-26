"""SQLite persistence for Agent sessions, messages, de-duplication, and runs."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable, Generator, Mapping
from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast
from uuid import UUID, uuid4

from lumon.agents.agent.access import AgentAccess
from lumon.agents.agent.model import (
    AgentRunResult,
    AgentSession,
    InboundFile,
    InboundImage,
    InboundMessage,
    Message,
    ReplyStatus,
    unique_attachments,
)
from lumon.agents.agent.prompt import render_feishu_source
from lumon.errors import AgentRuntimeError
from lumon.tools.safety import safe_trace_url, sanitize_output
from lumon.tools.storage import connect_sqlite
from lumon.workspace.registry import UserStateLayout

DATABASE_FILENAME = "agent.sqlite3"
_LEGACY_DATABASE_FILENAME = "mark.sqlite3"


def resolve_database_path(state_root: Path | None = None) -> Path:
    """Use the new database name while retaining an existing legacy database."""

    root = UserStateLayout.from_root(state_root).root
    current = root / DATABASE_FILENAME
    legacy = root / _LEGACY_DATABASE_FILENAME
    return legacy if not current.exists() and legacy.exists() else current


class AgentSessionStore:
    """Expose a small durable interface over Agent's private SQLite database.

    A session is the durable conversation boundary: one direct chat maps to
    one session, while one group Thread maps to one session. The prompt
    payload sent to an Agent is stored on its run before execution starts.
    The native provider session ID is stored separately so later turns can
    resume the provider conversation without rebuilding its bootstrap context.
    """

    def __init__(
        self,
        state_root: Path | None = None,
        db_path: Path | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.path = (db_path or resolve_database_path(state_root)).expanduser().resolve()
        self._now = now or (lambda: datetime.now(UTC))
        self._lock = threading.RLock()
        self._prepare_database()
        self.access = AgentAccess(self._connect, self._now)

    def get_or_create_session(self, message: InboundMessage) -> AgentSession:
        """Return the stable Session for a direct chat or group Thread."""

        session_key = message.conversation_key
        timestamp = _timestamp(self._now())
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM sessions WHERE session_key = ?",
                (session_key,),
            ).fetchone()
            if row is None:
                session_id = str(uuid4())
                try:
                    connection.execute(
                        """
                        INSERT INTO sessions (
                            session_id, session_key, chat_id, chat_type,
                            thread_id, root_id, workspace_id, agent_session_id,
                            created_at, last_activity_at, status
                        ) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, 'active')
                        """,
                        (
                            session_id,
                            session_key,
                            message.chat_id,
                            message.chat_type,
                            message.thread_id,
                            message.root_id,
                            timestamp,
                            timestamp,
                        ),
                    )
                except sqlite3.IntegrityError:
                    # Another Agent process may have created this key between
                    # the SELECT and INSERT. Reuse that durable identity.
                    row = connection.execute(
                        "SELECT * FROM sessions WHERE session_key = ?",
                        (session_key,),
                    ).fetchone()
                    if row is None:
                        raise AgentRuntimeError(
                            "Unable to create the Agent conversation session."
                        ) from None
                else:
                    row = connection.execute(
                        "SELECT * FROM sessions WHERE session_id = ?",
                        (session_id,),
                    ).fetchone()
            else:
                connection.execute(
                    """
                    UPDATE sessions
                    SET last_activity_at = ?,
                        thread_id = COALESCE(thread_id, ?),
                        root_id = COALESCE(root_id, ?)
                    WHERE session_id = ?
                    """,
                    (timestamp, message.thread_id, message.root_id, row["session_id"]),
                )
                row = connection.execute(
                    "SELECT * FROM sessions WHERE session_id = ?",
                    (row["session_id"],),
                ).fetchone()
            if row is None:
                raise AgentRuntimeError("Agent SQLite session disappeared during creation.")
            return _session_from_row(row)

    def get_session(self, session_id: str) -> AgentSession | None:
        """Return one durable conversation session by its Lumon ID."""

        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
        return _session_from_row(row) if row is not None else None

    def bind_agent_session(
        self, session_id: str, agent_session_id: str, *, codex_home: Path | None = None
    ) -> None:
        """Persist the provider-native session used by one Lumon Session."""

        normalized = agent_session_id.strip()
        if not normalized:
            return
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                UPDATE sessions
                SET agent_session_id = ?, agent_session_home = ?, last_activity_at = ?
                WHERE session_id = ?
                """,
                (
                    normalized,
                    str(codex_home) if codex_home else None,
                    _timestamp(self._now()),
                    session_id,
                ),
            )

    def clear_agent_session(self, session_id: str) -> None:
        """Forget a provider session so the next turn starts a new bootstrap."""

        with self._lock, self._connect() as connection:
            connection.execute(
                """
                UPDATE sessions
                SET agent_session_id = NULL, agent_session_home = NULL, last_activity_at = ?
                WHERE session_id = ?
                """,
                (_timestamp(self._now()), session_id),
            )

    def claim_event(self, event_id: str, message: InboundMessage | None = None) -> bool:
        """Queue an event by ID, returning ``False`` for duplicates."""

        message = replace(message, event_id=event_id) if message else _placeholder_message(event_id)
        return self._claim_message(message, status="queued", use_shared_context=False) is not None

    def accept_message(
        self, message: InboundMessage, *, use_shared_context: bool
    ) -> tuple[InboundMessage, str] | None:
        """Hold a source or queue a request with the sender's waiting sources."""

        if message.should_defer:
            return self._claim_message(message, status="deferred", use_shared_context=False)
        return self._claim_message(message, status="queued", use_shared_context=use_shared_context)

    def _claim_message(
        self,
        message: InboundMessage,
        *,
        status: Literal["queued", "deferred"],
        use_shared_context: bool,
    ) -> tuple[InboundMessage, str] | None:
        if not message.event_id.strip():
            return None
        session = self.get_or_create_session(message)
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT OR IGNORE INTO events (
                    event_id, message_id, session_id, conversation_key, chat_id,
                    chat_type, thread_id, root_id, text, sender_id, sender_type, sender_union_id,
                    received_at, status, request_text, attachments, access_key, mentioned_agent
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    message.event_id,
                    message.message_id,
                    session.session_id,
                    message.conversation_key,
                    message.chat_id,
                    message.chat_type,
                    message.thread_id,
                    message.root_id,
                    sanitize_output(message.text),
                    message.sender_id,
                    message.sender_type,
                    message.sender_union_id,
                    _timestamp(self._now()),
                    status,
                    _sanitized_request(message),
                    _stored_attachments(message),
                    message.access_key,
                    message.mentioned_agent,
                ),
            )
            if cursor.rowcount != 1:
                return None
            if use_shared_context:
                message = _consume_shared_context(connection, message)
        return message, session.session_id

    def record_message(self, message: Message) -> None:
        """Persist one transcript message without returning its content to callers."""

        with self._lock, self._connect() as connection:
            if message.message_id is not None:
                existing = connection.execute(
                    """
                    SELECT 1
                    FROM messages
                    WHERE conversation_key = ? AND direction = ? AND message_id = ?
                    LIMIT 1
                    """,
                    (message.conversation_key, message.direction, message.message_id),
                ).fetchone()
                if existing is not None:
                    return
            connection.execute(
                """
                INSERT INTO messages (
                    conversation_key, session_id, direction, message_id,
                    workspace_id, text, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    message.conversation_key,
                    message.session_id,
                    message.direction,
                    message.message_id,
                    str(message.workspace_id) if message.workspace_id else None,
                    sanitize_output(message.text),
                    message.created_at,
                ),
            )

    def load_history(
        self,
        session_id: str,
        limit: int = 20,
        *,
        conversation_key: str | None = None,
        legacy_conversation_key: str | None = None,
    ) -> tuple[Message, ...]:
        """Load recent history for a Session, with a legacy-key fallback.

        The fallback keeps transcripts written by older Lumon versions usable
        while all new rows are associated with the explicit Session ID.
        """

        if limit < 1:
            return ()
        history_key = conversation_key or session_id
        conversation_keys = [history_key]
        if legacy_conversation_key and legacy_conversation_key not in conversation_keys:
            conversation_keys.append(legacy_conversation_key)
        placeholders = ", ".join("?" for _ in conversation_keys)
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT conversation_key, session_id, direction, message_id,
                       workspace_id, text, created_at
                FROM messages
                WHERE recalled = 0
                  AND (session_id = ? OR conversation_key IN ({placeholders}))
                ORDER BY id DESC
                LIMIT ?
                """,
                (session_id, *conversation_keys, limit),
            ).fetchall()
        return tuple(_message_from_row(row) for row in reversed(rows))

    def mark_event_status(self, event_id: str, status: str) -> None:
        """Update an event lifecycle state used by restart recovery."""

        if status not in {
            "queued",
            "deferred",
            "merged",
            "processing",
            "cancel_requested",
            "cancelled",
            "succeeded",
            "failed",
            "timed_out",
        }:
            raise AgentRuntimeError(f"Invalid Agent event status: {status}")
        with self._lock, self._connect() as connection:
            connection.execute(
                "UPDATE events SET status = ? WHERE event_id = ?", (status, event_id)
            )

    def bind_event_session(self, event_id: str, session_id: str) -> None:
        """Backfill the Session link for events created by an older schema."""

        with self._lock, self._connect() as connection:
            connection.execute(
                """
                UPDATE events
                SET session_id = COALESCE(session_id, ?)
                WHERE event_id = ?
                """,
                (session_id, event_id),
            )

    def request_write_control(self, session_id: str, event_id: str, *, pause: bool) -> None:
        """Keep an explicit user hold across process failures and session resume."""

        with self._lock, self._connect() as connection:
            connection.execute(
                """UPDATE sessions SET write_control_event_id = ?,
                writes_paused = CASE WHEN ? THEN 1 ELSE writes_paused END
                WHERE session_id = ?""",
                (event_id, int(pause), session_id),
            )

    def is_current_write_control(self, session_id: str, event_id: str) -> bool:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT write_control_event_id FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
        return row is not None and row["write_control_event_id"] == event_id

    def confirm_write_resume(self, session_id: str, event_id: str) -> None:
        """An older resume must never clear a newer stop, including after restart."""

        with self._lock, self._connect() as connection:
            connection.execute(
                """UPDATE sessions SET writes_paused = 0
                WHERE session_id = ? AND write_control_event_id = ?""",
                (session_id, event_id),
            )

    def writes_paused(self, session_id: str) -> bool:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT writes_paused FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
        return row is not None and bool(row["writes_paused"])

    def request_message_cancellation(self, message_id: str) -> str | None:
        """Request cancellation for the active event carrying a message ID."""

        if not message_id.strip():
            return None
        with self._lock, self._connect() as connection:
            row = connection.execute(
                """
                SELECT event_id, status
                FROM events
                WHERE message_id = ?
                  AND status IN (
                      'queued', 'deferred', 'merged', 'processing', 'cancel_requested', 'cancelled'
                  )
                ORDER BY received_at DESC
                LIMIT 1
                """,
                (message_id,),
            ).fetchone()
            if row is None:
                # A recalled request must also invalidate a saved, undelivered reply.
                connection.execute(
                    """UPDATE messages SET recalled = 1
                       WHERE message_id = ? AND direction = 'inbound'
                         AND EXISTS (
                             SELECT 1 FROM events e JOIN runs r ON r.event_id = e.event_id
                             WHERE e.message_id = messages.message_id
                               AND e.conversation_key = messages.conversation_key
                               AND r.reply_status IN ('failed', 'unknown')
                         )""",
                    (message_id,),
                )
                return None
            event_id = str(row["event_id"])
            if str(row["status"]) in {"queued", "deferred", "merged", "processing"}:
                connection.execute(
                    "UPDATE events SET status = 'cancel_requested' WHERE event_id = ?",
                    (event_id,),
                )
            return event_id

    def is_cancellation_requested(self, event_id: str) -> bool:
        """Return whether an event is cancelled or awaiting cancellation."""

        with self._lock, self._connect() as connection:
            row = connection.execute(
                """
                SELECT 1
                FROM events
                WHERE event_id = ? AND status IN ('cancel_requested', 'cancelled')
                """,
                (event_id,),
            ).fetchone()
        return row is not None

    def mark_event_cancelled(self, event_id: str) -> None:
        """Finalize user-requested cancellation and exclude its message from history."""

        with self._lock, self._connect() as connection:
            connection.execute(
                """
                UPDATE messages
                SET recalled = 1
                WHERE direction = 'inbound'
                  AND message_id IN (
                      SELECT message_id FROM events WHERE event_id = ?
                  )
                """,
                (event_id,),
            )
            connection.execute(
                """
                UPDATE events
                SET status = 'cancelled'
                WHERE event_id = ?
                  AND status IN ('queued', 'deferred', 'processing', 'cancel_requested')
                """,
                (event_id,),
            )

    def mark_run_cancelled(
        self,
        run_id: str,
        ended_at: str,
        *,
        reason: Literal["message_recalled", "access_revoked"] = "message_recalled",
    ) -> None:
        """Close an in-flight run with its cancellation reason."""

        with self._lock, self._connect() as connection:
            connection.execute(
                """
                UPDATE runs
                SET status = 'cancelled', error_code = ?, ended_at = ?
                WHERE run_id = ? AND status = 'running'
                """,
                (reason, ended_at, run_id),
            )

    def attach_workspace(self, event_id: str, workspace_id: UUID) -> None:
        """Associate the resolved Workspace with an event, message, and Session."""

        with self._lock, self._connect() as connection:
            row = connection.execute(
                """
                SELECT conversation_key, message_id, session_id
                FROM events
                WHERE event_id = ?
                """,
                (event_id,),
            ).fetchone()
            if row is None:
                return
            workspace_value = str(workspace_id)
            connection.execute(
                "UPDATE events SET workspace_id = ? WHERE event_id = ?",
                (workspace_value, event_id),
            )
            connection.execute(
                """
                UPDATE messages
                SET workspace_id = ?
                WHERE conversation_key = ? AND message_id = ? AND direction = 'inbound'
                """,
                (workspace_value, str(row["conversation_key"]), str(row["message_id"])),
            )
            if row["session_id"]:
                connection.execute(
                    "UPDATE sessions SET workspace_id = ? WHERE session_id = ?",
                    (workspace_value, str(row["session_id"])),
                )

    def count_session_runs(self, session_id: str, *, workspace_id: UUID | None = None) -> int:
        """Return how many runs have started in this Session (optionally within one Workspace)."""

        with self._lock, self._connect() as connection:
            if workspace_id is None:
                row = connection.execute(
                    "SELECT COUNT(*) FROM runs WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
            else:
                row = connection.execute(
                    "SELECT COUNT(*) FROM runs WHERE session_id = ? AND workspace_id = ?",
                    (session_id, str(workspace_id)),
                ).fetchone()
        return int(row[0]) if row is not None else 0

    def record_run_started(
        self,
        *,
        run_id: str,
        event_id: str,
        session_id: str,
        conversation_key: str,
        workspace_id: UUID,
        agent_provider: str,
        prompt_text: str,
        started_at: str,
        trace_url: str | None = None,
    ) -> None:
        """Persist the exact Agent prompt before starting the external process."""

        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT OR REPLACE INTO runs (
                    run_id, event_id, session_id, conversation_key, workspace_id,
                    agent_provider, status, error_code, started_at, ended_at,
                    final_text, prompt_text, flow_id, trace_url
                ) VALUES (?, ?, ?, ?, ?, ?, 'running', NULL, ?, ?, NULL, ?, NULL, ?)
                """,
                (
                    run_id,
                    event_id,
                    session_id,
                    conversation_key,
                    str(workspace_id),
                    agent_provider,
                    started_at,
                    started_at,
                    prompt_text,
                    safe_trace_url(trace_url),
                ),
            )

    def record_result(self, result: AgentRunResult, *, reply_text: str | None = None) -> None:
        """Persist a terminal run result and close the associated event."""

        final_text = sanitize_output(result.final_text) if result.final_text else None
        with self._lock, self._connect() as connection:
            updated = connection.execute(
                """
                UPDATE runs
                SET event_id = ?,
                    session_id = COALESCE(?, session_id),
                    conversation_key = ?,
                    workspace_id = ?,
                    agent_provider = COALESCE(?, agent_provider),
                    status = ?,
                    error_code = ?,
                    failure_diagnostic = ?,
                    started_at = ?,
                    ended_at = ?,
                    final_text = ?,
                    flow_id = COALESCE(?, flow_id),
                    prompt_text = COALESCE(?, prompt_text),
                    trace_url = COALESCE(?, trace_url)
                WHERE run_id = ?
                """,
                (
                    result.event_id,
                    result.session_id,
                    result.conversation_key,
                    str(result.workspace_id) if result.workspace_id else None,
                    result.agent_provider,
                    result.status,
                    result.error_code,
                    result.failure_diagnostic,
                    result.started_at,
                    result.ended_at,
                    final_text,
                    result.flow_id,
                    result.prompt_text,
                    safe_trace_url(result.trace_url),
                    result.run_id,
                ),
            ).rowcount
            if updated == 0:
                connection.execute(
                    """
                    INSERT INTO runs (
                        run_id, event_id, session_id, conversation_key, workspace_id,
                        agent_provider, status, error_code, started_at, ended_at,
                        final_text, prompt_text, failure_diagnostic, flow_id, trace_url
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        result.run_id,
                        result.event_id,
                        result.session_id,
                        result.conversation_key,
                        str(result.workspace_id) if result.workspace_id else None,
                        result.agent_provider,
                        result.status,
                        result.error_code,
                        result.started_at,
                        result.ended_at,
                        final_text,
                        result.prompt_text,
                        result.failure_diagnostic,
                        result.flow_id,
                        safe_trace_url(result.trace_url),
                    ),
                )
            connection.execute(
                "UPDATE events SET status = ? WHERE event_id = ?",
                (result.status, result.event_id),
            )
            if reply_text is not None:
                # Close execution before contacting Feishu. A crash during delivery must
                # neither replay the Agent nor make an uncertain reply eligible to resend.
                notice = sanitize_output(reply_text) if result.status != "succeeded" else None
                connection.execute(
                    "UPDATE runs SET reply_status = 'unknown', reply_notice = ? WHERE run_id = ?",
                    (notice, result.run_id),
                )

    def record_reply(self, run_id: str, status: ReplyStatus) -> None:
        """Only acknowledged answers belong in the Agent's conversation context."""
        with self._lock, self._connect() as connection:
            updated = connection.execute(
                "UPDATE runs SET reply_status = ? WHERE run_id = ? AND reply_status = 'unknown'",
                (status, run_id),
            )
            if updated.rowcount != 1 or status != "sent":
                return
            connection.execute(
                """INSERT INTO messages (
                       conversation_key, session_id, direction, workspace_id, text, created_at
                   )
                   SELECT conversation_key, session_id, 'outbound', workspace_id, final_text, ?
                   FROM runs WHERE run_id = ? AND status = 'succeeded'
                     AND final_text IS NOT NULL""",
                (_timestamp(self._now()), run_id),
            )

    def claim_failed_reply(
        self, workspace_id: UUID, run_id: str, app_id: str
    ) -> tuple[InboundMessage, str] | None:
        """Claim a single manual send using the original route and the original grants."""
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT e.event_id, e.message_id, e.chat_id, e.chat_type, e.thread_id, e.root_id,
                       e.sender_id, e.sender_type, e.sender_union_id,
                       e.access_key, e.mentioned_agent,
                       '' AS text, NULL AS request_text, NULL AS attachments,
                       COALESCE(r.reply_notice, r.final_text) AS reply_text
                FROM runs r JOIN events e ON e.event_id = r.event_id
                WHERE r.run_id = ? AND r.workspace_id = ? AND e.workspace_id = r.workspace_id
                  AND e.conversation_key = r.conversation_key AND e.session_id = r.session_id
                  AND r.reply_status = 'failed' AND e.status = r.status
                  AND r.status IN ('succeeded', 'failed', 'timed_out')
                  AND NOT EXISTS (
                      SELECT 1 FROM messages m WHERE m.message_id = e.message_id
                        AND m.conversation_key = e.conversation_key AND m.direction = 'inbound'
                        AND m.recalled = 1
                  )
                """,
                (run_id, str(workspace_id)),
            ).fetchone()
            if row is None or not row["reply_text"]:
                return None
            message = _inbound_from_row(row)
            if not self.access.permits(app_id, message):
                return None
            connection.execute(
                "UPDATE runs SET reply_status = 'unknown' WHERE run_id = ?", (run_id,)
            )
            return message, str(row["reply_text"])

    def mark_run_interrupted(self, run_id: str, ended_at: str) -> None:
        """Close an in-flight run after service cancellation without closing its event."""

        with self._lock, self._connect() as connection:
            connection.execute(
                """
                UPDATE runs
                SET status = 'interrupted', error_code = 'interrupted', ended_at = ?
                WHERE run_id = ? AND status = 'running'
                """,
                (ended_at, run_id),
            )

    def recover_pending(self) -> tuple[InboundMessage, ...]:
        """Return queued or interrupted events, making interrupted work runnable again."""

        timestamp = _timestamp(self._now())
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                UPDATE runs
                SET status = 'interrupted', error_code = 'interrupted', ended_at = ?
                WHERE status = 'running'
                  AND event_id IN (
                      SELECT event_id FROM events WHERE status = 'processing'
                  )
                """,
                (timestamp,),
            )
            connection.execute(
                """
                UPDATE runs
                SET status = 'cancelled', error_code = 'message_recalled', ended_at = ?
                WHERE status = 'running'
                  AND event_id IN (
                      SELECT event_id FROM events WHERE status = 'cancel_requested'
                  )
                """,
                (timestamp,),
            )
            connection.execute(
                """
                UPDATE messages
                SET recalled = 1
                WHERE direction = 'inbound'
                  AND message_id IN (
                      SELECT message_id FROM events WHERE status = 'cancel_requested'
                  )
                """
            )
            connection.execute(
                "UPDATE events SET status = 'cancelled' WHERE status = 'cancel_requested'"
            )
            connection.execute("UPDATE events SET status = 'queued' WHERE status = 'processing'")
            rows = connection.execute(
                """
                SELECT event_id, message_id, chat_id, chat_type, text, sender_id,
                       sender_type, sender_union_id, thread_id, root_id, request_text,
                       attachments, access_key, mentioned_agent
                FROM events
                WHERE status = 'queued'
                ORDER BY received_at ASC
                """
            ).fetchall()
        return tuple(_inbound_from_row(row) for row in rows)

    def known_direct_chats(self, app_id: str) -> dict[str, datetime]:
        """Return direct chats and the time Lumon first received a message in each."""

        with self._lock, self._connect() as connection:
            rows = connection.execute(
                """
                SELECT chat_id, MIN(received_at) AS first_received_at
                FROM events JOIN agent_access ON grant_id = access_key
                WHERE app_id = ? AND kind = 'user' AND subject_id = sender_id
                  AND lower(chat_type) IN ('p2p', 'private', 'dm')
                  AND lower(sender_type) = 'user'
                GROUP BY chat_id
                ORDER BY MAX(received_at) DESC
                """,
                (app_id,),
            ).fetchall()
        return {
            str(row["chat_id"]): datetime.fromisoformat(row["first_received_at"]) for row in rows
        }

    def event_status(self, event_id: str) -> str | None:
        """Return one event's status for diagnostics and tests."""

        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT status FROM events WHERE event_id = ?", (event_id,)
            ).fetchone()
        return str(row["status"]) if row else None

    def _prepare_database(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.parent.chmod(0o700)
            if self.path.exists():
                self.path.chmod(0o600)
            with self._connect() as connection:
                connection.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS agent_access (
                        app_id TEXT NOT NULL,
                        kind TEXT NOT NULL CHECK(kind IN ('user', 'group')),
                        subject_id TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'pending'
                            CHECK(status IN ('pending', 'allowed', 'ignored')),
                        last_seen TEXT NOT NULL,
                        grant_id TEXT,
                        granted_ms INTEGER,
                        PRIMARY KEY(app_id, kind, subject_id),
                        CHECK((status = 'allowed') =
                              (grant_id IS NOT NULL AND granted_ms IS NOT NULL))
                    );
                    CREATE TABLE IF NOT EXISTS sessions (
                        session_id TEXT PRIMARY KEY,
                        session_key TEXT NOT NULL UNIQUE,
                        chat_id TEXT NOT NULL,
                        chat_type TEXT NOT NULL,
                        thread_id TEXT,
                        root_id TEXT,
                        workspace_id TEXT,
                        agent_session_id TEXT,
                        agent_session_home TEXT,
                        created_at TEXT NOT NULL,
                        last_activity_at TEXT NOT NULL,
                        status TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS events (
                        event_id TEXT PRIMARY KEY,
                        message_id TEXT NOT NULL,
                        session_id TEXT,
                        conversation_key TEXT NOT NULL,
                        chat_id TEXT NOT NULL,
                        chat_type TEXT NOT NULL,
                        thread_id TEXT,
                        root_id TEXT,
                        workspace_id TEXT,
                        text TEXT NOT NULL,
                        sender_id TEXT NOT NULL,
                        sender_type TEXT NOT NULL,
                        sender_union_id TEXT,
                        received_at TEXT NOT NULL,
                        status TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS messages (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        conversation_key TEXT NOT NULL,
                        session_id TEXT,
                        direction TEXT NOT NULL,
                        message_id TEXT,
                        workspace_id TEXT,
                        text TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        recalled INTEGER NOT NULL DEFAULT 0
                    );
                    CREATE TABLE IF NOT EXISTS runs (
                        run_id TEXT PRIMARY KEY,
                        event_id TEXT NOT NULL,
                        session_id TEXT,
                        conversation_key TEXT NOT NULL,
                        workspace_id TEXT,
                        agent_provider TEXT,
                        status TEXT NOT NULL,
                        error_code TEXT,
                        started_at TEXT NOT NULL,
                        ended_at TEXT NOT NULL,
                        final_text TEXT,
                        prompt_text TEXT,
                        failure_diagnostic TEXT,
                        flow_id TEXT,
                        trace_url TEXT
                    );
                    """
                )
                _ensure_column(connection, "events", "workspace_id", "TEXT")
                _ensure_column(connection, "events", "session_id", "TEXT")
                _ensure_column(connection, "sessions", "agent_session_id", "TEXT")
                _ensure_column(connection, "sessions", "agent_session_home", "TEXT")
                _ensure_column(connection, "sessions", "write_control_event_id", "TEXT")
                _ensure_column(connection, "events", "sender_union_id", "TEXT")
                _ensure_column(connection, "events", "request_text", "TEXT")
                _ensure_column(connection, "events", "attachments", "TEXT")
                _ensure_column(connection, "events", "access_key", "TEXT")
                _ensure_column(
                    connection, "events", "mentioned_agent", "INTEGER NOT NULL DEFAULT 0"
                )
                _ensure_column(
                    connection, "sessions", "writes_paused", "INTEGER NOT NULL DEFAULT 0"
                )
                _ensure_column(connection, "messages", "session_id", "TEXT")
                _ensure_column(
                    connection,
                    "messages",
                    "recalled",
                    "INTEGER NOT NULL DEFAULT 0",
                )
                _ensure_column(connection, "runs", "agent_provider", "TEXT")
                _ensure_column(connection, "runs", "session_id", "TEXT")
                _ensure_column(connection, "runs", "prompt_text", "TEXT")
                _ensure_column(connection, "runs", "failure_diagnostic", "TEXT")
                _ensure_column(connection, "runs", "flow_id", "TEXT")
                _ensure_column(connection, "runs", "trace_url", "TEXT")
                _ensure_column(connection, "runs", "reply_status", "TEXT")
                _ensure_column(connection, "runs", "reply_notice", "TEXT")
                connection.executescript(
                    """
                    CREATE INDEX IF NOT EXISTS sessions_activity_idx
                        ON sessions (last_activity_at);
                    CREATE INDEX IF NOT EXISTS events_status_idx
                        ON events (status, received_at);
                    CREATE INDEX IF NOT EXISTS events_session_idx
                        ON events (session_id, received_at);
                    CREATE INDEX IF NOT EXISTS messages_conversation_idx
                        ON messages (conversation_key, id);
                    CREATE INDEX IF NOT EXISTS messages_session_idx
                        ON messages (session_id, id);
                    CREATE INDEX IF NOT EXISTS runs_session_idx
                        ON runs (session_id, started_at);
                    """
                )
            self.path.chmod(0o600)
        except OSError as exc:
            raise AgentRuntimeError(
                f"Unable to prepare Agent SQLite database: {self.path}"
            ) from exc
        except sqlite3.Error as exc:
            raise AgentRuntimeError(
                f"Unable to initialize Agent SQLite database: {self.path}"
            ) from exc

    @contextmanager
    def _connect(self) -> Generator[sqlite3.Connection]:
        try:
            connection = connect_sqlite(self.path)
        except sqlite3.Error as exc:
            raise AgentRuntimeError(f"Unable to open Agent SQLite database: {self.path}") from exc
        connection.row_factory = sqlite3.Row
        with closing(connection), connection:
            yield connection


def _ensure_column(
    connection: sqlite3.Connection,
    table: str,
    column: str,
    definition: str,
) -> None:
    columns = {
        str(row["name"]) for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
    }
    if column not in columns:
        connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _placeholder_message(event_id: str) -> InboundMessage:
    return InboundMessage(
        event_id=event_id,
        message_id=event_id,
        chat_id=f"event:{event_id}",
        chat_type="p2p",
        text="",
        sender_id="",
        sender_type="user",
    )


def _session_from_row(row: sqlite3.Row) -> AgentSession:
    raw_workspace_id = row["workspace_id"]
    workspace_id = UUID(str(raw_workspace_id)) if raw_workspace_id else None
    return AgentSession(
        session_id=str(row["session_id"]),
        session_key=str(row["session_key"]),
        chat_id=str(row["chat_id"]),
        chat_type=str(row["chat_type"]),
        thread_id=str(row["thread_id"]) if row["thread_id"] else None,
        root_id=str(row["root_id"]) if row["root_id"] else None,
        workspace_id=workspace_id,
        agent_session_id=(str(row["agent_session_id"]) if row["agent_session_id"] else None),
        created_at=str(row["created_at"]),
        last_activity_at=str(row["last_activity_at"]),
        status=str(row["status"]),
        agent_session_home=str(row["agent_session_home"]) if row["agent_session_home"] else None,
    )


def _message_from_row(row: sqlite3.Row) -> Message:
    raw_workspace_id = row["workspace_id"]
    workspace_id = UUID(str(raw_workspace_id)) if raw_workspace_id else None
    direction = str(row["direction"])
    if direction not in {"inbound", "outbound"}:
        raise AgentRuntimeError("Agent SQLite database contains an invalid message direction.")
    return Message(
        conversation_key=str(row["conversation_key"]),
        direction=direction,  # type: ignore[arg-type]
        message_id=str(row["message_id"]) if row["message_id"] else None,
        workspace_id=workspace_id,
        text=str(row["text"]),
        created_at=str(row["created_at"]),
        session_id=str(row["session_id"]) if row["session_id"] else None,
    )


def _consume_shared_context(
    connection: sqlite3.Connection, message: InboundMessage
) -> InboundMessage:
    scope = (message.conversation_key, message.sender_id, message.access_key)
    rows = connection.execute(
        """
        SELECT event_id, message_id, chat_id, chat_type, text, sender_id,
               sender_type, sender_union_id, thread_id, root_id, request_text,
               attachments, access_key, mentioned_agent
        FROM events
        WHERE conversation_key = ? AND sender_id = ? AND access_key IS ? AND status = 'deferred'
        ORDER BY received_at, rowid
        """,
        scope,
    ).fetchall()
    if not rows:
        return message

    shared = tuple(_inbound_from_row(row) for row in rows)
    message = _with_shared_context(message, shared)
    connection.execute(
        "UPDATE events SET text = ?, request_text = ?, attachments = ? WHERE event_id = ?",
        (
            sanitize_output(message.text),
            _sanitized_request(message),
            _stored_attachments(message),
            message.event_id,
        ),
    )
    connection.execute(
        """
        UPDATE events SET status = 'merged'
        WHERE conversation_key = ? AND sender_id = ? AND access_key IS ? AND status = 'deferred'
        """,
        scope,
    )
    return message


def _with_shared_context(
    message: InboundMessage, shared: tuple[InboundMessage, ...]
) -> InboundMessage:
    previews = tuple(
        render_feishu_source("feishu-shared-context", source.text)
        for source in shared
        if source.text.strip()
        and render_feishu_source("feishu-quoted-message", source.text) not in message.text
    )
    sources = (*shared, message)
    images = unique_attachments(
        replace(image, source_message_id=image.source_message_id or source.message_id)
        for source in sources
        for image in source.images
    )
    files = unique_attachments(
        replace(file, source_message_id=file.source_message_id or source.message_id)
        for source in sources
        for file in source.files
    )
    return replace(
        message,
        text="\n\n".join((*previews, message.text)),
        request_text=message.user_text,
        images=images,
        files=files,
    )


def _sanitized_request(message: InboundMessage) -> str | None:
    request = message.user_text
    return sanitize_output(request) if request != message.text else None


def _stored_attachments(message: InboundMessage) -> str | None:
    if not message.images and not message.files:
        return None
    return json.dumps(
        {
            "images": [asdict(image) for image in message.images],
            "files": [asdict(file) for file in message.files],
        },
        ensure_ascii=False,
    )


def _restore_attachments[Attachment: (InboundImage, InboundFile)](
    records: object, attachment_type: type[Attachment]
) -> tuple[Attachment, ...]:
    if not isinstance(records, list):
        return ()
    attachments: list[Attachment] = []
    for record in cast(list[object], records):
        if not isinstance(record, dict):
            continue
        fields = cast(Mapping[str, object], record)
        file_key = fields.get("file_key")
        if not isinstance(file_key, str) or not file_key:
            continue
        name = fields.get("file_name")
        source_id = fields.get("source_message_id")
        attachments.append(
            attachment_type(
                file_key,
                name if isinstance(name, str) else None,
                source_id if isinstance(source_id, str) else None,
            )
        )
    return tuple(attachments)


def _inbound_from_row(row: sqlite3.Row) -> InboundMessage:
    encoded: object = row["attachments"]
    decoded: object = json.loads(encoded) if isinstance(encoded, str) else None
    attachments: Mapping[str, object] = (
        cast(Mapping[str, object], decoded) if isinstance(decoded, dict) else {}
    )
    request_text: object = row["request_text"]
    return InboundMessage(
        event_id=str(row["event_id"]),
        message_id=str(row["message_id"]),
        chat_id=str(row["chat_id"]),
        chat_type=str(row["chat_type"]),
        text=str(row["text"]),
        sender_id=str(row["sender_id"]),
        sender_type=str(row["sender_type"]),
        access_key=row["access_key"],
        mentioned_agent=bool(row["mentioned_agent"]),
        thread_id=str(row["thread_id"]) if row["thread_id"] else None,
        root_id=str(row["root_id"]) if row["root_id"] else None,
        sender_union_id=str(row["sender_union_id"]) if row["sender_union_id"] else None,
        request_text=request_text if isinstance(request_text, str) else None,
        images=_restore_attachments(attachments.get("images"), InboundImage),
        files=_restore_attachments(attachments.get("files"), InboundFile),
    )


def _timestamp(now: datetime) -> str:
    return now.astimezone(UTC).isoformat()


def compact_sessions(state_root: Path, before: datetime, *, apply: bool) -> int:
    """Drop replay payloads only for dormant, detached conversations.

    Keep message history, the event idempotency ledger and all control state.
    The dry run must not initialize or migrate an Agent database.
    """
    path = resolve_database_path(state_root)
    if not path.is_file() or path.resolve() != path or path.stat().st_nlink != 1:
        return 0
    wal = path.with_name(path.name + "-wal")
    shm = path.with_name(path.name + "-shm")
    if wal.is_symlink() or shm.is_symlink():
        raise AgentRuntimeError("Unsafe Agent database sidecar.")
    try:
        # A read-only WAL connection may create -wal and -shm files. Use a
        # snapshot for preview when there is no active shared memory.
        if not apply and not shm.exists():
            connection = sqlite3.connect(path.as_uri() + "?immutable=1", uri=True)
        else:
            connection = connect_sqlite(path, readonly=not apply)
        with closing(connection) as db, db:
            if apply:
                db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                """
                SELECT s.session_id FROM sessions s
                WHERE julianday(s.last_activity_at) < julianday(?)
                  AND s.agent_session_id IS NULL AND s.writes_paused=0
                  AND s.write_control_event_id IS NULL
                  AND NOT EXISTS (
                    SELECT 1 FROM events e WHERE e.session_id=s.session_id
                    AND (e.status NOT IN ('succeeded','failed','timed_out','cancelled','merged')
                         OR COALESCE(julianday(e.received_at) >= julianday(?),1)))
                  AND NOT EXISTS (
                    SELECT 1 FROM runs r WHERE r.session_id=s.session_id
                    AND (r.status NOT IN ('succeeded','failed','timed_out','cancelled')
                         OR COALESCE(julianday(r.ended_at) >= julianday(?),1)))
                  AND (EXISTS (SELECT 1 FROM runs r WHERE r.session_id=s.session_id
                               AND (r.prompt_text IS NOT NULL OR r.failure_diagnostic IS NOT NULL))
                    OR EXISTS (SELECT 1 FROM events e WHERE e.session_id=s.session_id
                               AND (e.request_text IS NOT NULL OR e.attachments IS NOT NULL)))
            """,
                (_timestamp(before),) * 3,
            ).fetchall()
            if apply:
                db.executemany(
                    """UPDATE runs SET prompt_text=NULL,failure_diagnostic=NULL
                                  WHERE session_id=?""",
                    rows,
                )
                db.executemany(
                    """UPDATE events SET request_text=NULL,attachments=NULL
                                  WHERE session_id=?""",
                    rows,
                )
            return len(rows)
    except sqlite3.Error as exc:
        raise AgentRuntimeError("Cannot compact the Agent session database.") from exc
