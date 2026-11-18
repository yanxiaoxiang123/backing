"""Serialize paper-ledger mutations and elect one polling runner process."""

from contextlib import contextmanager
import os
from pathlib import Path
import threading

from sqlalchemy import text

from app.config import BACKEND_DIR
from app.services.market_data import digest

LOCK_BUSY_MESSAGE = "Paper ledger is being updated; retry"

_lock = threading.RLock()
#: One runner per database.  The thread lock rejects a second leader inside
#: this process; the OS/advisory lock rejects leaders in other processes.
_runner_thread_lock = threading.Lock()


class PaperLockBusy(ValueError):
    """The cross-process paper mutation lock is already held.

    Inherits ``ValueError`` so legacy callers that only catch ``ValueError``
    keep working, while new callers can translate this dedicated type without
    matching message text.
    """


def _open_lock_file(path: Path):
    """Open a one-byte lock file without writing while another process owns it.

    ``a+b`` reports position 0 even for a non-empty append file, so two
    processes racing to open the same file can both try to initialise it and
    the loser gets ``PermissionError`` on Windows as soon as the winner locks
    offset 0.  Atomic ``O_EXCL`` creation writes the byte exactly once; every
    opener then uses ``r+b`` and only touches the file through the byte-range
    lock itself.
    """

    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        pass
    else:
        try:
            os.write(descriptor, b"0")
        finally:
            os.close(descriptor)
    handle = path.open("r+b")
    if os.fstat(handle.fileno()).st_size == 0:  # pragma: no cover - crash recovery
        handle.write(b"0")
        handle.flush()
    handle.seek(0)
    return handle


def _database_identity(url) -> str:
    """Stable identity independent of credentials and the current directory."""

    backend = url.get_backend_name()
    if backend == "sqlite":
        database = url.database
        if not database or database == ":memory:":
            return "sqlite:memory"
        return f"sqlite:{Path(database).resolve()}"
    return (
        f"{backend}://{url.host or ''}:{url.port or ''}/{url.database or ''}"
    )


@contextmanager
def paper_mutation_lock(db):
    with _lock:
        dialect = db.bind.dialect.name
        if dialect == "postgresql":
            with db.bind.connect() as connection:
                key = int(digest("backing.paper.ledger")[:15], 16)
                if not connection.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": key}).scalar():
                    raise PaperLockBusy(LOCK_BUSY_MESSAGE)
                try:
                    yield
                finally:
                    connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
            return
        if dialect != "sqlite":
            raise ValueError("Paper ledger locking supports SQLite and PostgreSQL")
        if db.bind.url.database in (None, "", ":memory:"):
            yield
            return
        directory = BACKEND_DIR / "data" / "locks"
        handle = _open_lock_file(
            directory / ("paper-" + digest(str(db.bind.url)) + ".lock")
        )
        try:
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise PaperLockBusy(LOCK_BUSY_MESSAGE) from exc
            try:
                yield
            finally:
                handle.seek(0)
                if os.name == "nt":
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle, fcntl.LOCK_UN)
        finally:
            handle.close()


@contextmanager
def runner_leader_lock(db):
    """Non-blocking exclusive leader election for the polling engine.

    This lock is deliberately independent from :func:`paper_mutation_lock`: a
    follower never fetches quotes or writes fills, while short account
    mutations stay available to every process.  The name is derived from the
    normalised database identity, so two processes opening the same SQLite
    file (Windows or POSIX) or PostgreSQL database contend for one leader.
    """

    if not _runner_thread_lock.acquire(blocking=False):
        yield False
        return
    token = None
    try:
        token = _acquire_runner_lock(db)
        try:
            yield bool(token)
        finally:
            release = getattr(token, "release", None)
            if release is not None:
                release()
    finally:
        _runner_thread_lock.release()


def _acquire_runner_lock(db) -> bool:
    dialect = db.bind.dialect.name
    identity = _database_identity(db.bind.url)
    if dialect == "postgresql":
        key = int(digest(f"backing.paper.runner|{identity}")[:15], 16)
        connection = db.bind.connect()
        try:
            acquired = bool(
                connection.execute(
                    text("SELECT pg_try_advisory_lock(:key)"), {"key": key}
                ).scalar()
            )
        except Exception:
            connection.close()
            raise
        if not acquired:
            connection.close()
            return False
        # Register a release hook that runs exactly when the caller's context
        # manager exits, without holding the session/connection elsewhere.
        return _PostgresLeader(connection, key)
    if dialect != "sqlite":
        raise ValueError("Paper runner locking supports SQLite and PostgreSQL")
    if db.bind.url.database in (None, "", ":memory:"):
        # An in-memory database cannot be shared across processes; the
        # process-local thread lock is the whole leader election.
        return True
    directory = BACKEND_DIR / "data" / "locks"
    path = directory / ("runner-" + digest(identity) + ".lock")
    handle = _open_lock_file(path)
    try:
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            return False
        return _SqliteLeader(handle)
    except Exception:
        handle.close()
        raise


class _SqliteLeader:
    """Truthy leader token that releases the file lock when its context exits."""

    def __init__(self, handle):
        self.handle = handle

    def __bool__(self) -> bool:
        return True

    def release(self) -> None:
        if self.handle is None:
            return
        try:
            self.handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.handle, fcntl.LOCK_UN)
        finally:
            self.handle.close()
            self.handle = None


class _PostgresLeader:
    """Truthy leader token that releases the advisory lock on exit."""

    def __init__(self, connection, key: int):
        self.connection = connection
        self.key = key

    def __bool__(self) -> bool:
        return True

    def release(self) -> None:
        if self.connection is None:
            return
        try:
            self.connection.execute(
                text("SELECT pg_advisory_unlock(:key)"), {"key": self.key}
            )
        finally:
            self.connection.close()
            self.connection = None


__all__ = [
    "LOCK_BUSY_MESSAGE",
    "PaperLockBusy",
    "paper_mutation_lock",
    "runner_leader_lock",
]
