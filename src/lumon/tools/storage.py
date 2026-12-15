"""Private state files and SQLite connections shared by local workers."""

from __future__ import annotations

import fcntl
import os
import sqlite3
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from threading import local

from lumon.errors import PreflightError


def atomic_write(path: Path, content: bytes, mode: int = 0o600) -> None:
    temporary: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        temporary = Path(name)
        with os.fdopen(descriptor, "wb") as stream:
            os.fchmod(descriptor, mode)
            stream.write(content)
            stream.flush()
            os.fsync(descriptor)
        os.replace(temporary, path)
        temporary = None
    except OSError as exc:
        raise PreflightError(f"Unable to write Lumon state: {path}") from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@contextmanager
def file_lock(
    path: Path, *, wait: bool = True, inherited: int | None = None
) -> Generator[int | None]:
    """Close, never unlock explicitly. A worker may inherit the open file description."""
    try:
        if inherited is None:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        else:
            if inherited < 3 or not os.path.samestat(os.fstat(inherited), path.lstat()):
                raise PreflightError("Invalid worker lock.")
            fd = inherited
    except OSError as exc:
        raise PreflightError("Unable to open the Lumon lock.") from exc
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
            return
        except OSError as exc:
            raise PreflightError("Unable to acquire the Lumon lock.") from exc
        yield fd
    finally:
        os.close(fd)


class _Transactions(local):
    def __init__(self) -> None:
        self.held: set[Path] = set()


_transactions = _Transactions()


@contextmanager
def transaction(path: Path, *, wait: bool = True) -> Generator[bool]:
    """Nest synchronous store writes inside their caller's transaction. Never span an await."""
    held = _transactions.held
    if wait and path in held:
        yield True
        return
    with file_lock(path, wait=wait) as fd:
        if fd is None:
            yield False
            return
        held.add(path)
        try:
            yield True
        finally:
            held.remove(path)


def connect_sqlite(path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    target = path.as_uri() + "?mode=ro" if readonly else str(path)
    connection = sqlite3.connect(target, uri=readonly, timeout=5.0)
    try:
        connection.execute("PRAGMA busy_timeout=5000")
        if readonly:
            connection.execute("PRAGMA query_only=ON")
        elif connection.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
            # Concurrent first writers cannot both upgrade a shared SQLite lock.
            with transaction(path.with_suffix(".wal.lock")):
                connection.execute("PRAGMA journal_mode=WAL").fetchone()
        return connection
    except (sqlite3.Error, PreflightError):
        connection.close()
        raise
