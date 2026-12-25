"""A file's two engines, the writer and the readers, with their PRAGMAs; and a
transaction's BEGIN, COMMIT and ROLLBACK on the raw connection.
"""
import contextlib
import re
import sqlite3
import warnings
import weakref
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

import sqlalchemy.exc as sa_exc
from loguru import logger
from sqlalchemy import create_engine, event
from sqlalchemy.engine import URL, Connection, Engine
from sqlalchemy.pool import StaticPool

from .decimals import _register_decimal_sql
from .errors import _LOST, _in_transaction, _wrap_db_error
from .json_values import _json_text
from .state import _db_state_guard, _refuse_if_open_in_the_parent

if TYPE_CHECKING:
    from .files import _File


# SQL that ends a transaction: COMMIT, END, ROLLBACK but not ROLLBACK TO (a
# savepoint's), after any comments.
_ENDS_IT = re.compile(
    r"(?:\s+|--[^\n]*(?:\n|$)|/\*.*?\*/)*(COMMIT|END|ROLLBACK(?!\s+(TRANSACTION\s+)?TO\b))\b",
    re.IGNORECASE | re.DOTALL,
)


# ─── PRAGMAs + engine factory ────────────────────────────────────────────

_PRAGMAS: tuple[str, ...] = (
    "PRAGMA journal_mode=WAL",
    "PRAGMA foreign_keys=ON",
    "PRAGMA mmap_size=268435456",     # 256 MB memory-mapped reads
    "PRAGMA temp_store=MEMORY",
    "PRAGMA cache_size=-65536",       # 64 MB (negative = KiB)
    "PRAGMA wal_autocheckpoint=1000",
)

# How long a write waits for ANOTHER PROCESS to release the file's write lock
# before giving up, in total. It is the old `busy_timeout=30000`, moved out of
# SQLite and onto the event loop — see `_begin_immediate`.
_WRITE_LOCK_TIMEOUT = 30.0
_BUSY_TIMEOUT_MS = int(_WRITE_LOCK_TIMEOUT * 1000)

# The pauses between attempts at the lock: the schedule SQLite's own busy
# handler uses (sqliteDefaultBusyCallback), so waiting on the loop instead of
# inside SQLite costs no extra latency when the lock frees up.
_BUSY_DELAYS: tuple[float, ...] = (
    0.001, 0.002, 0.005, 0.010, 0.015, 0.020, 0.025, 0.025, 0.025, 0.050, 0.050, 0.100,
)

_SYNCHRONOUS_MODES = ("NORMAL", "FULL")


class _WriterConnection(sqlite3.Connection):
    """The writer's connection, with what `_listen_on_writer` must know of it."""
    # `_begin_immediate` has already taken the transaction SQLAlchemy is about
    # to take part in.
    begun = False
    # Inside one of esuls's own transactions. SQLite ends a transaction by itself
    # on some errors, a full disk first of all, and a statement run after that
    # would commit on its own: it is refused.
    ours = False


class _Writer:
    """The one connection of the process that writes to a file.

    SQLAlchemy reaches it through `engine`, whose StaticPool holds exactly that
    one; the point writes use it directly (`dbapi`). Under the write lock, both.
    """
    __slots__ = ("engine", "dialect", "synchronous", "durable", "shares_fsync", "marker",
                 "_dbapi", "_warning", "__weakref__")

    def __init__(self, path: str, synchronous: str, marker: _EngineDisposalMarker) -> None:
        self.engine = engine = create_engine(
            _url(path),
            poolclass=StaticPool,       # one underlying conn; write lock serialises
            connect_args={"timeout": 30.0, "check_same_thread": False,
                          "factory": _WriterConnection},
        )
        self.dialect = engine.dialect
        self.synchronous = synchronous
        # Its commits must survive a power cut.
        self.durable = synchronous != "NORMAL"
        # And do so by one fsync for many (`_durability_ticket`): the file is in WAL.
        self.shares_fsync = False
        self.marker = marker
        self._dbapi: _WriterConnection | None = None
        _listen_on_writer(self)
        self._warning = _warn_if_not_disposed(engine, path, marker)

    def connect(self) -> Connection:
        return self.engine.connect()

    def dbapi(self) -> _WriterConnection:
        if self._dbapi is None:
            try:
                # Opening it runs the `connect` PRAGMAs. `raw_connection()` does not
                # wrap their errors the way `connect()` does, so do it here.
                proxied = self.engine.raw_connection()
            except sqlite3.Error as e:
                raise _wrap_db_error(e, None, None, self.dialect) from e
            try:
                self._dbapi = cast(_WriterConnection, proxied.dbapi_connection)
            finally:
                proxied.close()         # StaticPool keeps the connection open
        return self._dbapi

    def forget_dbapi(self) -> None:
        """It turned out closed (the engine was disposed)."""
        self._dbapi = None

    def leave(self) -> None:
        """To whom was writing on it, and does not run any more."""
        self._warning.detach()
        dbapi = self._dbapi
        if dbapi is None:
            return
        if _in_transaction(dbapi):
            logger.warning("an event loop ended in the middle of a write: rolled back")
            dbapi.set_authorizer(None)              # a migration's, which refuses it
            _rollback_quietly(dbapi)
            return                      # open: a task destroyed later ends it once more
        with contextlib.suppress(sqlite3.Error):
            # The last connection to a file checkpoints it: this may be on a loop.
            dbapi.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
            dbapi.close()


def _dbapi_of(conn: Connection) -> sqlite3.Connection:
    """The sqlite3 connection under SQLAlchemy's."""
    return cast(sqlite3.Connection, conn.connection.dbapi_connection)


def _on_connect(
    engine: Engine, synchronous: Callable[[bool], str], busy_timeout_ms: int,
    autocheckpoint: int | None = None,
) -> None:
    """Have each new SQLite connection of the engine set its PRAGMAs, and leave
    the transactions to the `begin` listener: `sqlite3` would COMMIT by itself
    before a DDL, and a failed migration would leave its tables behind.

    `synchronous` gives the mode, knowing whether the file is in WAL.
    """
    @event.listens_for(engine, "connect")
    def _set_up(dbapi: sqlite3.Connection, _record: Any) -> None:
        _register_decimal_sql(dbapi)
        dbapi.create_function("esuls_json_text", 1, _json_text, deterministic=True)
        cur = dbapi.cursor()
        try:
            journal = None
            for sql in _PRAGMAS:
                row = cur.execute(sql).fetchone()
                if sql.startswith("PRAGMA journal_mode"):
                    journal = row[0] if row else None
            cur.execute(f"PRAGMA synchronous={synchronous(str(journal).lower() == 'wal')}")
            if autocheckpoint is not None:
                cur.execute(f"PRAGMA wal_autocheckpoint={autocheckpoint}")
            # Last, so the PRAGMAs above still wait like any connection does.
            cur.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
        except BaseException:
            cur.close()
            dbapi.close()               # nobody else would
            raise
        cur.close()
        dbapi.isolation_level = None


def _listen_on_reader(engine: Engine, synchronous: str, marker: _EngineDisposalMarker) -> None:
    """A deferred `BEGIN`: a read never upgrades its lock, and WAL readers run
    beside the writer."""
    _on_connect(engine, lambda in_wal: synchronous, _BUSY_TIMEOUT_MS)

    @event.listens_for(engine, "begin")
    def _do_begin(conn: Connection) -> None:
        conn.exec_driver_sql("BEGIN")

    @event.listens_for(engine, "checkin")
    def _on_checkin(_dbapi: sqlite3.Connection, record: Any) -> None:
        # From a read that was running when `close()` disposed the engine: the
        # file stayed open until a garbage collection.
        if marker.disposed:
            record.invalidate()


def _listen_on_writer(writer: _Writer) -> None:
    """`BEGIN IMMEDIATE`, and with `busy_timeout=0`.

    IMMEDIATE takes the write lock at the start. A plain BEGIN takes it at the
    first write, and if another process is writing SQLite then refuses at once,
    without `busy_timeout`: two readers waiting for each other would never end.
    With 6 workers on one file, 56% of the writes failed so.

    `busy_timeout` waits inside SQLite, that is on the event loop. The writer
    paths wait in `_begin_immediate` instead, and mark the connection as `begun`:
    nothing is left to do here. For a caller who commits inside `transaction()`
    and goes on, this BEGIN waits in SQLite.
    """
    def _synchronous(in_wal: bool) -> str:
        # A durable writer on a WAL file commits without the fsync: the caller
        # waits for one fsync shared with other commits instead
        # (`_durability_ticket`). Not in WAL, SQLite keeps doing it.
        writer.shares_fsync = in_wal and writer.synchronous == "FULL"
        return "NORMAL" if writer.shares_fsync else writer.synchronous

    _on_connect(writer.engine, _synchronous, 0, _CHECKPOINT_BACKSTOP)

    @event.listens_for(writer.engine, "begin")
    def _do_begin(conn: Connection) -> None:
        dbapi = cast(_WriterConnection, _dbapi_of(conn))
        if dbapi.begun:
            dbapi.begun = False
            return
        if dbapi.ours:
            # A transaction() block whose transaction the caller ended with
            # conn.commit() or conn.rollback(): what it writes next would be
            # thrown away when the block ends.
            raise sa_exc.InvalidRequestError(
                "this transaction() block's transaction was ended by "
                "conn.commit() or conn.rollback(): a write after it would never "
                "be committed; end the block instead"
            )
        dbapi.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
        try:
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        finally:
            dbapi.execute("PRAGMA busy_timeout=0")

    @event.listens_for(writer.engine, "before_cursor_execute")
    def _refuse_outside_the_transaction(
        conn: Connection, cursor: Any, statement: str, *_: Any,
    ) -> None:
        # Only in one of esuls's transactions (`_guarded`), and not a BEGIN:
        # a caller who commits inside `transaction()` and goes on starts one.
        dbapi = cast(_WriterConnection, _dbapi_of(conn))
        if not dbapi.ours:
            return
        if not dbapi.in_transaction and statement.lstrip()[:5].upper() != "BEGIN":
            # As SQLAlchemy's own errors: raised here, before its execute,
            # a bare sqlite3 error would reach the caller unwrapped.
            raise _wrap_db_error(sqlite3.OperationalError(_LOST), statement, None, conn.dialect)
        if _ENDS_IT.match(statement):
            # SQLAlchemy would not know: the block, committed, was then told it
            # had been rolled back, and a retry wrote it twice.
            raise sa_exc.InvalidRequestError(
                f"{statement.strip()[:40]!r} inside an esuls transaction: the "
                f"block commits when it ends, or rolls back on an exception; "
                f"to end it early use conn.commit() or conn.rollback()"
            )


class _EngineDisposalMarker:
    """Shared by `close()`, which sets `disposed`, and the finalizer, which warns if
    it is not set."""
    __slots__ = ("disposed",)

    def __init__(self) -> None:
        self.disposed = False


def _maybe_warn_undisposed_engine(db_path: str, marker: _EngineDisposalMarker) -> None:
    """A `ResourceWarning` if the engine was never disposed. Run by
    `weakref.finalize`, in practice at interpreter exit: no event loop here."""
    if marker.disposed:
        return
    warnings.warn(
        f"AsyncDB engine for {db_path!r} was garbage-collected without "
        f"`await db.close()`. Its connections stayed open until process "
        f"exit. Always call `await db.close()` "
        f"or use `async with AsyncDB(...)`.",
        ResourceWarning,
        stacklevel=2,
    )


def _warn_if_not_disposed(
    engine: Engine, path: str, marker: _EngineDisposalMarker,
) -> weakref.finalize[Any, Any]:
    # It takes the marker, not what holds it, so that it survives until then.
    return weakref.finalize(engine, _maybe_warn_undisposed_engine, path, marker)


def _url(path: str) -> URL:
    """Built, not parsed: in "sqlite:///shop?1.db" the "?" starts the URL's
    query, and shop?1.db and shop?2.db were both the file "shop"."""
    return URL.create("sqlite", database=path)


def _get_engines(file: _File) -> tuple[_Writer, Engine]:
    """The process-wide writer and readers' engine of the file. Dropped without
    `close()`, they give a `ResourceWarning`: a finalizer may run anywhere, so it
    does not dispose them."""
    pair = file.opened.engines
    if pair is not None:
        return pair
    key = file.path
    _refuse_if_open_in_the_parent(key)

    synchronous = _synchronous_by_path.get(key, "NORMAL")
    marker = _EngineDisposalMarker()
    writer = _Writer(key, synchronous, marker)
    # No limit on the reader connections: a checkout happens on the event loop,
    # and would wait there for a free one. Past `pool_size` a connection is closed
    # when it is given back.
    reader = create_engine(
        _url(key),
        pool_size=4,
        max_overflow=-1,
        pool_recycle=3600,
        connect_args={"timeout": 30.0, "check_same_thread": False},
    )
    _listen_on_reader(reader, synchronous, marker)
    _warn_if_not_disposed(reader, key, marker)

    with _db_state_guard:
        # Another thread may have built the pair while we were: keep theirs and
        # drop ours, so the process never holds two engines for one file.
        existing = file.opened.engines
        if existing is not None:
            writer.engine.dispose()
            reader.dispose()
            return existing
        file.opened.engines = (writer, reader)
        file.keep()
    return writer, reader


def _replace_writer(file: _File) -> None:
    """The loop that was writing has ended, with its threads. What it left halfway, a
    task inside `transaction()` or a migration, still refers to the connection, and will
    end its transaction and restore its settings when the garbage collector destroys it,
    at any time: on a connection that nobody else uses."""
    with _db_state_guard:
        pair = file.opened.engines
    if pair is None:
        return
    left, reader = pair
    writer = _Writer(file.path, left.synchronous, left.marker)
    with _db_state_guard:
        file.opened.engines = (writer, reader)
    left.leave()


# PRAGMA synchronous per database FILE, as declared by `AsyncDB(synchronous=)`.
# Never forgotten: an AsyncDB made later without a mode takes the file's, and a
# FULL forgotten with the last one would make it NORMAL.
_synchronous_by_path: dict[str, str] = {}


def _declare_synchronous(file: _File, mode: str) -> None:
    """Record `PRAGMA synchronous` for a file. Every AsyncDB on the file shares its
    connections: two declarations must agree, and come before it is opened."""
    key = file.path
    with _db_state_guard:
        declared = _synchronous_by_path.get(key)
        if declared is not None and declared != mode:
            raise ValueError(
                f"{key}: synchronous={mode!r} conflicts with synchronous="
                f"{declared!r} declared by another AsyncDB on the same file"
            )
        pair = file.opened.engines
        if pair is not None and pair[0].synchronous != mode:
            raise ValueError(
                f"{key}: already open with synchronous="
                f"{pair[0].synchronous!r}; declare "
                f"synchronous={mode!r} on the AsyncDB instances before first use"
            )
        _synchronous_by_path[key] = mode


def _needs_shared_fsync(file: _File) -> bool:
    """True when a commit on this file is durable only once `_durability_ticket` completes."""
    pair = file.opened.engines
    return pair is not None and pair[0].shares_fsync


def _rollback_quietly(dbapi: sqlite3.Connection) -> None:
    try:
        if dbapi.in_transaction:
            dbapi.rollback()
    except Exception:
        pass


def _begin(dbapi: sqlite3.Connection) -> None:
    """`BEGIN IMMEDIATE` on the writer, by whoever holds the file's locks.

    A transaction already open there is nobody's: a Ctrl-C in the middle of a
    write, in a loop that went on (`python -m asyncio`, a notebook)."""
    try:
        dbapi.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as e:
        if "within a transaction" not in str(e):
            raise
        logger.warning("a write interrupted halfway is rolled back")
        dbapi.rollback()
        dbapi.execute("BEGIN IMMEDIATE")


# Pages in the WAL that start a checkpoint, ~16 MB. SQLite's default is 1000;
# up to 4062 pages a reader finds one in the WAL with a single lookup.
_CHECKPOINT_FRAMES = 4000


# The writer still checkpoints by itself, inside the COMMIT, past this many
# pages (~40 MB): for a loop of point writes that never gives a background
# checkpoint a turn. Not with a SQLite that has the WAL-reset bug, since that
# checkpoint runs once the write lock is let go.
def _has_wal_reset_bug(version: tuple[int, int, int]) -> bool:
    return not (version >= (3, 51, 3) or (3, 50, 7) <= version < (3, 51)
                or (3, 44, 6) <= version < (3, 45))


_CHECKPOINT_BACKSTOP = 0 if _has_wal_reset_bug(sqlite3.sqlite_version_info) else 10_000


def _changes(dbapi: sqlite3.Connection) -> int:
    """`total_changes`, or 0 on a connection closed under the transaction (its
    COMMIT then says so)."""
    try:
        return dbapi.total_changes
    except sqlite3.Error:
        return 0
