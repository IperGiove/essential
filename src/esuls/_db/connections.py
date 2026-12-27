"""A file's connections, the writers and the readers, with their PRAGMAs; and a
transaction's BEGIN and ROLLBACK on the raw connection.
"""
import asyncio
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
from .state import _db_state_guard, _ReaderConnection, _refuse_if_open_in_the_parent

if TYPE_CHECKING:
    from .files import _File, _Opened
    from .threads import _WriterThread


# What SQLite skips between two words: spaces, U+FEFF, comments. Not `\s`: any other
# character past ASCII is part of a name. `++` never goes back: with `+` each space of an
# indented statement doubled the time to look at it.
_GAP = r"(?:[ \t-\r\ufeff]|--[^\n]*|/\*.*?\*/)++"
# And before the first word: `;` too.
_BEFORE_SQL = rf"(?:;|{_GAP})*+"
# Not ROLLBACK TO, of a savepoint. TRANSACTION takes a name, so `TO$` is no TO.
_ROLLBACK = rf"ROLLBACK(?!{_GAP}(?:TRANSACTION{_GAP})?TO(?![\w$]|[^\x00-\x7f]))"

# SQL that ends a transaction.
_ENDS_IT = re.compile(
    rf"{_BEFORE_SQL}(COMMIT|END|{_ROLLBACK})\b",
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
    # Rolled back, since the block began.
    undone = False
    # Of the event loop that writes with it (`_WriteLock.thread`).
    thread: _WriterThread | None = None

    def wait_for_thread(self) -> None:
        """Until the job under way on it has ended. After a second Ctrl-C the tasks no longer
        wait for that: it went on after the ROLLBACK, and each row it wrote was committed by
        itself. If a third stops this too, the transaction is left open, and whoever writes
        next undoes it (`_begin`)."""
        if self.thread is not None:
            self.thread.wait()

    def rollback(self) -> None:
        self.wait_for_thread()
        self.undone = True
        super().rollback()


# Writers kept for the event loops to come (`_Opened.spare`).
_SPARE_WRITERS = 4


class _Writer:
    """An event loop's connection for writing to a file.

    SQLAlchemy reaches it through `engine`, whose StaticPool holds exactly that
    one; the point writes use it directly (`dbapi`). Both under the loop's
    `_WriteLock`, which opens it and closes it.
    """
    __slots__ = ("engine", "dialect", "opened", "durable", "shares_fsync", "dbapi", "rows",
                 "checkpoints")

    def __init__(self, opened: _Opened) -> None:
        self.opened = opened
        self.engine = engine = create_engine(
            _url(opened.path),
            poolclass=StaticPool,       # one underlying conn; write lock serialises
            pool_reset_on_return=None,  # every transaction is ended where it began
            connect_args={"timeout": 30.0, "check_same_thread": False,
                          "factory": _WriterConnection},
        )
        self.dialect = engine.dialect
        # Its commits must survive a power cut.
        self.durable = opened.synchronous != "NORMAL"
        # And do so by one fsync for many (`_durability_ticket`): the file is in WAL.
        self.shares_fsync = False
        self.rows = 0                   # `total_changes`, at its last commit
        self.checkpoints = True         # SQLite's own, in a COMMIT (`_CHECKPOINT_BACKSTOP`)
        _listen_on_writer(self)
        try:
            # Opening it runs the `connect` PRAGMAs. `raw_connection()` does not
            # wrap their errors the way `connect()` does, so do it here.
            proxied = engine.raw_connection()
        except sqlite3.Error as e:
            raise _wrap_db_error(e, None, None, self.dialect) from e
        self.dbapi = cast(_WriterConnection, proxied.dbapi_connection)
        proxied.close()                 # StaticPool keeps the connection open

    def connect(self) -> Connection:
        return self.engine.connect()

    def stop_own_checkpoints(self) -> None:
        """They would not write the WAL again before (`_mend_wal`)."""
        if self.checkpoints:
            with contextlib.suppress(sqlite3.Error):        # closed: `_open_write` sees it
                self.dbapi.execute("PRAGMA wal_autocheckpoint=0")
            self.checkpoints = False

    def leave_to_the_next(self) -> bool:
        """To the next event loop that writes: this one ended with nobody writing. False
        if there are enough, or the file has been closed."""
        if _in_transaction(self.dbapi):         # a Ctrl-C, inside a point write
            return False
        with _db_state_guard:
            spare = self.opened.spare
            if self.opened.shut or len(spare) >= _SPARE_WRITERS:
                return False
            spare.append(self)
            return True

    def close(self) -> None:
        """Whatever was left halfway is undone, by an event loop that ended there. The
        task that was writing refers to the connection for as long as it is not
        destroyed: closed, it refuses what its clean-up still writes."""
        with contextlib.suppress(sqlite3.Error):
            if _in_transaction(self.dbapi):
                logger.warning("an event loop ended in the middle of a write: rolled back")
                self.dbapi.set_authorizer(None)     # a migration's, which refuses it
                self.dbapi.rollback()   # first: a cursor left open keeps the file locked
        with contextlib.suppress(sqlite3.Error):
            # The last connection to a file moves its WAL into it as it is closed, and an
            # event loop would stand still meanwhile. Set here, not when it is opened: a
            # program that ends without `close()` would leave its rows in the -wal.
            # Nor may it move a WAL with a hole (`_mend_wal`).
            if _on_a_loop() or self.opened.holed is not None:
                self.dbapi.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
            self.dbapi.close()
        with _db_state_guard:
            self.opened.writers.discard(self)
            self.opened.fewer_writers.notify_all()


def _on_a_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _writer_of(file: _File) -> _Writer:
    """For an event loop that has none: one that an ended loop left, or a new one."""
    while True:
        opened = _open(file)
        with _db_state_guard:
            if opened.spare and not opened.shut:
                return opened.spare.pop()
        writer = _Writer(opened)
        with _db_state_guard:
            if not opened.shut:
                opened.writers.add(writer)      # for its `close()` to wait for
                return writer
        writer.close()                  # closed by another loop meanwhile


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
        writer.shares_fsync = in_wal and writer.durable
        return "NORMAL" if writer.shares_fsync else writer.opened.synchronous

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


def _url(path: str) -> URL:
    """Built, not parsed: in "sqlite:///shop?1.db" the "?" starts the URL's
    query, and shop?1.db and shop?2.db were both the file "shop"."""
    return URL.create("sqlite", database=path)


def _open(file: _File) -> _Opened:
    """The file, with its readers' engine: one for the process, made if need be. Dropped
    without `close()`, it gives a `ResourceWarning`: a finalizer may run anywhere, so it
    does not dispose it."""
    opened = file.opened
    if opened.reader is not None:
        return opened
    key = file.path
    _refuse_if_open_in_the_parent(key)
    marker = _EngineDisposalMarker()
    # No limit on the connections: a checkout happens on the event loop, and would
    # wait there for a free one. Past `pool_size` a connection is closed when it is
    # given back.
    reader = create_engine(
        _url(key),
        pool_size=4,
        max_overflow=-1,
        pool_recycle=3600,
        connect_args={
            "timeout": 30.0, "check_same_thread": False, "factory": _ReaderConnection},
    )
    with _db_state_guard:
        # Another thread may have opened it while we were: then ours is dropped.
        opened = file.opened
        if opened.reader is None:
            opened.synchronous = _synchronous_by_path.get(key, "NORMAL")
            opened.marker = marker
            _listen_on_reader(reader, opened.synchronous, marker)
            weakref.finalize(reader, _maybe_warn_undisposed_engine, key, marker)
            opened.reader = reader
            file.keep()
    return opened


def _open_reader(file: _File) -> Engine:
    reader = _open(file).reader
    assert reader is not None
    return reader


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
        opened = file.opened
        if opened.reader is not None and opened.synchronous != mode:
            raise ValueError(
                f"{key}: already open with synchronous="
                f"{opened.synchronous!r}; declare "
                f"synchronous={mode!r} on the AsyncDB instances before first use"
            )
        _synchronous_by_path[key] = mode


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
