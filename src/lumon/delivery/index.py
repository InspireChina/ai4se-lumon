"""Rebuildable local lookup tables. JSON receipts remain authoritative."""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable, Generator, Iterable
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from lumon.delivery.model import DeliveryPoll, DeliveryPollState, DeliveryRun
from lumon.errors import PreflightError
from lumon.tools.storage import atomic_write, connect_sqlite, transaction
from lumon.workspace.settings import AutoDeliverySettings

IDLE_LIMIT = 50

type History = tuple[tuple[DeliveryRun, ...], tuple[DeliveryPoll, ...]]


def _url_hash(url: str | None) -> bytes | None:
    return hashlib.sha256(url.encode()).digest() if url else None


class DeliveryIndex:
    def __init__(self, root: Path, state_root: Path) -> None:
        self.root = root
        digest = hashlib.sha256(str(root).encode()).hexdigest()
        self.path = state_root / "delivery-index" / f"{digest}.sqlite"
        self.marker = root / ".delivery-generation"
        self.lock = root / ".delivery-index.lock"

    @contextmanager
    def _connect(self) -> Generator[sqlite3.Connection]:
        try:
            if self.path.resolve() != self.path:
                raise PreflightError("Unsafe Delivery index path.")
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not self.path.exists():
                self.path.touch(mode=0o600, exist_ok=False)
            if self.path.stat().st_nlink != 1 or any(
                self.path.with_name(self.path.name + suffix).is_symlink()
                for suffix in ("-wal", "-shm", "-journal")
            ):
                raise PreflightError("Unsafe Delivery index file.")
            with closing(connect_sqlite(self.path)) as db, db:
                db.row_factory = sqlite3.Row
                yield db
        except (OSError, sqlite3.Error) as exc:
            raise PreflightError("Unable to access the local Delivery index.") from exc

    def _current(self, db: sqlite3.Connection) -> bool:
        if self.marker.is_symlink():
            raise PreflightError("Unsafe Delivery index marker.")
        if not self.marker.exists() or db.execute("PRAGMA user_version").fetchone()[0] != 2:
            return False
        if not self.marker.is_file() or self.marker.stat().st_size != 16:
            return False
        row = db.execute("SELECT generation FROM metadata").fetchone()
        return row is not None and self.marker.read_bytes() == row[0]

    def prepare(self, history: Callable[[], History]) -> None:
        if self.root.resolve() != self.root:
            raise PreflightError("Unsafe Delivery history directory.")
        with transaction(self.lock), self._connect() as db:
            if self._current(db):
                return
            runs, polls = history()
            db.executescript("""
                CREATE TABLE IF NOT EXISTS metadata(generation BLOB, scope TEXT, after_key TEXT);
                CREATE TABLE IF NOT EXISTS claims(
                    id TEXT PRIMARY KEY, story TEXT, workspace TEXT, url BLOB, poll TEXT,
                    checked_scope TEXT, checked_revision TEXT, checked_at REAL, state TEXT);
                CREATE INDEX IF NOT EXISTS story_idx ON claims(story);
                CREATE INDEX IF NOT EXISTS poll_idx ON claims(poll);
                CREATE TABLE IF NOT EXISTS polls(
                    id TEXT PRIMARY KEY, workspace TEXT, state TEXT, started TEXT);
                CREATE INDEX IF NOT EXISTS recent_idx ON polls(workspace,state,started DESC,id);
            """)
            if "state" not in {row["name"] for row in db.execute("PRAGMA table_info(claims)")}:
                db.execute("ALTER TABLE claims ADD COLUMN state TEXT")
            db.execute(
                "CREATE INDEX IF NOT EXISTS running_claims ON claims(workspace,poll) "
                "WHERE state='running'"
            )
            db.execute("DELETE FROM claims")
            db.execute("DELETE FROM polls")
            db.execute("DELETE FROM metadata")
            for receipt in runs:
                self._record(db, receipt)
            for poll in polls:
                self._record(db, poll)
            generation = uuid4().bytes
            atomic_write(self.marker, generation)
            db.execute("INSERT INTO metadata(generation) VALUES (?)", (generation,))
            db.execute("PRAGMA user_version=2")

    @contextmanager
    def writing(self, receipt: DeliveryRun | DeliveryPoll) -> Generator[None]:
        with transaction(self.lock):
            if not self.marker.exists():
                yield
                return
            # Invalidate before replacing JSON. A crash or a different LUMON_HOME
            # leaves a mismatch and forces a rebuild before the next selection.
            with self._connect() as db:
                current = self._current(db)
                generation = uuid4().bytes
                atomic_write(self.marker, generation)
                yield
                if current:
                    self._record(db, receipt)
                    db.execute("UPDATE metadata SET generation=?", (generation,))

    @staticmethod
    def _record(db: sqlite3.Connection, receipt: DeliveryRun | DeliveryPoll) -> None:
        owner = str(receipt.workspace_id) if receipt.workspace_id else None
        if isinstance(receipt, DeliveryRun):
            db.execute(
                "INSERT OR REPLACE INTO claims(id,story,workspace,url,poll,state) "
                "VALUES (?,?,?,?,?,?)",
                (
                    receipt.run_id,
                    receipt.story_key.upper(),
                    owner,
                    _url_hash(receipt.jira_url),
                    receipt.poll_id,
                    receipt.state,
                ),
            )
        elif receipt.state in {DeliveryPollState.RUNNING, DeliveryPollState.IDLE}:
            db.execute(
                "INSERT OR REPLACE INTO polls VALUES (?,?,?,?)",
                (
                    receipt.run_id,
                    owner,
                    receipt.state,
                    receipt.started_at.astimezone(UTC).isoformat(),
                ),
            )
        else:
            db.execute("DELETE FROM polls WHERE id=?", (receipt.run_id,))

    def recovery_candidates(self, workspace_id: UUID) -> tuple[str, ...]:
        """A terminal poll can still own a running Story after an interrupted write."""
        with self._connect() as db:
            return tuple(
                row[0]
                for row in db.execute(
                    """SELECT id FROM polls WHERE workspace=? AND state='running'
                    UNION SELECT poll FROM claims
                    WHERE workspace=? AND state='running' AND poll IS NOT NULL""",
                    (str(workspace_id), str(workspace_id)),
                )
            )

    def claimed(self, poll_id: str) -> tuple[str, ...]:
        with self._connect() as db:
            return tuple(
                row[0] for row in db.execute("SELECT id FROM claims WHERE poll=?", (poll_id,))
            )

    def small_history(self) -> tuple[str, ...]:
        with self._connect() as db:
            return tuple(row[0] for row in db.execute("SELECT id FROM claims LIMIT 2"))

    def lookup(
        self, workspace_id: UUID, settings: AutoDeliverySettings, keys: Iterable[str]
    ) -> dict[str, str | None]:
        """Ambiguous claims exclude a Story but cannot authorize automatic resume."""
        matches: dict[str, str | None] = {}
        with self._connect() as db:
            for key in keys:
                rows = db.execute(
                    """SELECT id FROM claims WHERE story=? AND (workspace IS NULL OR workspace=?)
                    AND (?='' OR url IS NULL OR url=?) LIMIT 2""",
                    (
                        key,
                        str(workspace_id),
                        settings.jira_project,
                        _url_hash(f"https://{settings.jira_site}/browse/{key}"),
                    ),
                ).fetchall()
                if rows:
                    matches[key] = rows[0][0] if len(rows) == 1 else None
        return matches

    def cursor(self, scope: str) -> str | None:
        with self._connect() as db:
            row = db.execute("SELECT after_key FROM metadata WHERE scope=?", (scope,)).fetchone()
            return row[0] if row else None

    def advance(self, scope: str, key: str | None) -> None:
        with self._connect() as db:
            db.execute("UPDATE metadata SET scope=?,after_key=?", (scope, key))

    def recent_checks(self, scope: str, ids: Iterable[str], now: datetime) -> dict[str, str]:
        # Bound negative caching to one hour in case Jira indexing lags behind a write.
        keys = tuple(ids)
        if not keys:
            return {}
        marks = ",".join("?" for _ in keys)
        with self._connect() as db:
            rows = db.execute(
                f"""SELECT id,checked_revision FROM claims WHERE id IN ({marks})
                    AND checked_scope=? AND checked_at BETWEEN ? AND ?""",
                (*keys, scope, (now - timedelta(hours=1)).timestamp(), now.timestamp()),
            )
            return {row[0]: row[1] for row in rows}

    def remember_check(self, run_id: str, scope: str, updated: datetime, now: datetime) -> None:
        with self._connect() as db:
            db.execute(
                """UPDATE claims SET checked_scope=?,checked_revision=?,checked_at=?
                          WHERE id=?""",
                (scope, updated.isoformat(), now.timestamp(), run_id),
            )

    def expire_idle(self, workspace_id: UUID, remove: Callable[[str], None]) -> None:
        with transaction(self.lock), self._connect() as db:
            rows = db.execute(
                """SELECT id FROM polls WHERE workspace=? AND state='idle'
                ORDER BY started DESC,id LIMIT 64 OFFSET ?""",
                (str(workspace_id), IDLE_LIMIT),
            ).fetchall()
            for row in rows:
                if not db.execute("SELECT 1 FROM claims WHERE poll=?", (row[0],)).fetchone():
                    remove(row[0])
                db.execute("DELETE FROM polls WHERE id=?", (row[0],))
