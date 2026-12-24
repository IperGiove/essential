"""A file's two engines, the writer and the readers, with their PRAGMAs; and a
transaction's BEGIN, COMMIT and ROLLBACK on the raw connection.
"""
import re
import sqlite3
import warnings
import weakref
from typing import Optional, TYPE_CHECKING

from loguru import logger
from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine, URL
from sqlalchemy.pool import StaticPool
import sqlalchemy.exc as sa_exc

from .errors import _LOST, _wrap_db_error
from .state import _db_state_guard, _refuse_if_open_in_the_parent
from .values import _register_decimal_sql

if TYPE_CHECKING:
    from .files import _File


# Writer connections inside one of esuls's own transactions, by id(). SQLite
# ends a transaction by itself on some errors, a full disk first of all, and a
# statement run after that would commit on its own: the `before_cursor_execute`
# listener refuses it (`_attach_pragmas`).
_in_our_transaction: "set[int]" = set()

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

# Writer connections whose `BEGIN IMMEDIATE` was already taken by
# `_begin_immediate`, keyed by id() (sqlite3.Connection takes no weakref). The
# `begin` listener consumes the mark instead of beginning a second time.
_pre_begun: "set[int]" = set()


def _attach_pragmas(
    engine: Engine,
    *,
    begin: str = "BEGIN",
    busy_timeout_ms: int = _BUSY_TIMEOUT_MS,
    synchronous: str = "NORMAL",
    shared_fsync: bool = False,
    autocheckpoint: Optional[int] = None,
    writer: bool = False,
) -> None:
    """Install `connect` + `begin` event listeners on the engine.

    The `connect` listener sets all PRAGMAs on each new physical SQLite
    connection (reader and writer pools see them independently — both
    must be set) and disables Python sqlite3's auto-COMMIT-before-DDL
    so SQLA can wrap CREATE TABLE / ALTER inside real transactions.

    The `begin` listener emits the actual `BEGIN` statement since
    setting `isolation_level=None` switches us to manual transaction
    control. Without this, a failing migration that issued DDL would
    leave the DDL committed even though SQLA "rolled back" the txn —
    because pysqlite had implicitly committed it first.

    ── Why the writer gets `BEGIN IMMEDIATE` ────────────────────────────
    A plain `BEGIN` is DEFERRED: the transaction takes no lock until its
    first statement, and a read-only one. A transaction that reads and
    then writes — which is nearly every interesting one, `save()` and
    `update_fields()` included — therefore has to UPGRADE a shared lock
    to an exclusive one partway through.

    SQLite refuses that upgrade with SQLITE_BUSY **immediately**, without
    consulting `busy_timeout`, whenever another connection is already
    writing. That is not a bug in SQLite: honouring the timeout there
    would deadlock, since both connections would sit holding a read lock
    waiting for the other to release one. So the caller gets "database is
    locked" with no waiting and no retry.

    Inside ONE process it never shows: the writer is a StaticPool of one
    connection, so writers already queue in Python. It appears the moment
    a second PROCESS opens the same file — N uvicorn workers, a cron job,
    a maintenance script running beside the app. Measured on a real site
    with 6 workers: 56% of writes failed and the log took 246.910 lock
    errors in 70 seconds. With `BEGIN IMMEDIATE` the lock is taken at the
    start, so there is nothing to upgrade and `busy_timeout` does its job:
    the same run finished with 0 lock errors and 40% more throughput.

    The reader keeps the deferred `BEGIN`: it never upgrades, and a
    deferred read is what lets WAL readers run beside the writer.

    ── Why the writer has `busy_timeout=0` ──────────────────────────────
    `busy_timeout` makes SQLite wait for the lock INSIDE the call, and on
    this layer that call runs on the event loop: while another process held
    the file, the whole worker — every request it was serving, reads
    included — stood still for up to 30 seconds (measured: a 3 s lock held
    elsewhere froze the loop for 3.04 s). So the writer fails fast instead,
    and `_begin_immediate` does the waiting with `asyncio.sleep`, on the
    same schedule SQLite would have used. The writer paths take the lock
    there first and mark the connection in `_pre_begun`; this listener
    then has nothing left to begin.

    A writer path that did NOT take the lock first (`close()`, or a caller
    who commits inside `transaction()` and keeps going) still works: it
    falls back to the old blocking wait for that one BEGIN, rather than
    failing on the first contention.
    """

    @event.listens_for(engine, "connect")
    def _on_connect(dbapi_conn, _record):
        _register_decimal_sql(dbapi_conn)
        cur = dbapi_conn.cursor()
        try:
            journal = None
            for sql in _PRAGMAS:
                row = cur.execute(sql).fetchone()
                if sql.startswith("PRAGMA journal_mode"):
                    journal = row[0] if row else None
            mode = synchronous
            # A durable writer on a WAL file commits without the fsync: the
            # caller waits for one fsync shared with other commits instead
            # (`_durability_ticket`). Not in WAL, SQLite keeps doing it.
            if shared_fsync and str(journal).lower() == "wal":
                mode = "NORMAL"
                _shared_fsync_writers.add(engine)
            elif shared_fsync:
                _shared_fsync_writers.discard(engine)
            cur.execute(f"PRAGMA synchronous={mode}")
            if autocheckpoint is not None:
                cur.execute(f"PRAGMA wal_autocheckpoint={autocheckpoint}")
            # Last, so the PRAGMAs above still wait like any connection does.
            cur.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
        except BaseException:
            cur.close()
            dbapi_conn.close()          # nobody else would (the audit of 0.30.0)
            raise
        cur.close()
        # Make DDL transactional. See SQLA "Serializable isolation /
        # Savepoints / Transactional DDL" recipe for pysqlite.
        try:
            dbapi_conn.isolation_level = None
        except AttributeError:
            pass

    @event.listens_for(engine, "begin")
    def _do_begin(conn):
        # With isolation_level=None we issue BEGIN ourselves so SQLA's
        # transactional semantics work for DDL too.
        dbapi = conn.connection.dbapi_connection
        if id(dbapi) in _pre_begun:
            _pre_begun.discard(id(dbapi))      # `_begin_immediate` already did it
            return
        if id(dbapi) in _in_our_transaction:
            # A transaction() block whose transaction the caller ended with
            # conn.commit() or conn.rollback(): what it writes next would be
            # thrown away when the block ends (the 0.23.1 audit, C7).
            raise sa_exc.InvalidRequestError(
                "this transaction() block's transaction was ended by "
                "conn.commit() or conn.rollback(): a write after it would never "
                "be committed; end the block instead"
            )
        if busy_timeout_ms:
            conn.exec_driver_sql(begin)
            return
        dbapi.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
        try:
            conn.exec_driver_sql(begin)
        finally:
            dbapi.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")

    if not writer:
        @event.listens_for(engine, "checkin")
        def _on_checkin(_dbapi_conn, record):
            # From a read that was running when `close()` disposed the engine:
            # the file stayed open until a garbage collection (the audit of
            # 0.30.0).
            marker = _engine_markers.get(engine)
            if marker is not None and marker.disposed:
                record.invalidate()

        return

    @event.listens_for(engine, "before_cursor_execute")
    def _refuse_outside_the_transaction(conn, cursor, statement, *_):
        # Only in one of esuls's transactions (`_guarded`), and not a BEGIN:
        # a caller who commits inside `transaction()` and goes on starts one.
        dbapi = conn.connection.dbapi_connection
        if id(dbapi) not in _in_our_transaction:
            return
        if not dbapi.in_transaction and statement.lstrip()[:5].upper() != "BEGIN":
            # As SQLAlchemy's own errors: raised here, before its execute,
            # a bare sqlite3 error would reach the caller unwrapped.
            raise _wrap_db_error(sqlite3.OperationalError(_LOST), statement, None, conn.dialect)
        if _ENDS_IT.match(statement):
            # SQLAlchemy would not know: the block, committed, was then told
            # it had been rolled back, and a retry wrote it twice (found
            # re-running the audit on 0.27.0).
            raise sa_exc.InvalidRequestError(
                f"{statement.strip()[:40]!r} inside an esuls transaction: the "
                f"block commits when it ends, or rolls back on an exception; "
                f"to end it early use conn.commit() or conn.rollback()"
            )


class _EngineDisposalMarker:
    """Mutable token shared between `close()` and the GC finalizer.

    Stored in `_engine_markers` (a WeakKeyDictionary keyed on the engine,
    because SQLA's Engine does not accept arbitrary attributes, so we can't
    private attribute). `close()` flips `disposed=True` BEFORE actually
    disposing; the GC finalizer, when it later fires, checks the flag:
    still False ⇒ the user dropped the engine without calling `close()`,
    and we emit a `ResourceWarning` so the leak doesn't go silent.
    """
    __slots__ = ("disposed",)

    def __init__(self):
        self.disposed = False


# Engine → marker map. WeakKeyDictionary auto-drops entries when the
# engine is GC'd; the marker survives until the finalizer also runs
# (the finalizer closes over the marker via its arg list).
_engine_markers: "weakref.WeakKeyDictionary[Engine, _EngineDisposalMarker]" = (
    weakref.WeakKeyDictionary()
)


def _maybe_warn_undisposed_engine(db_path: str, marker: _EngineDisposalMarker) -> None:
    """Emit ResourceWarning iff the engine reached GC without being disposed.

    Runs in `weakref.finalize` context, so it must be import-time-safe and
    not require a running event loop. We only warn — the actual fd-level
    cleanup is the OS's responsibility. The engines are registered per file
    until `close()`, so in practice this runs at interpreter exit.
    """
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


def _get_engines(file: "_File") -> tuple[Engine, Engine]:
    """Return the process-wide (writer, reader) engines of the file.

    No active disposal happens from a finalizer — a finalizer triggered at GC
    may run at an arbitrary point. Instead we register a `ResourceWarning`
    finalizer that fires only when the engine was dropped without `close()`,
    surfacing the leak instead of letting it go silent.
    """
    pair = file.opened.engines
    if pair is not None:
        return pair
    key = file.path
    _refuse_if_open_in_the_parent(key)

    # Built, not parsed: in "sqlite:///shop?1.db" the "?" starts the URL's
    # query, and shop?1.db and shop?2.db were both the file "shop" (the 0.23.1
    # audit, C12).
    url = URL.create("sqlite", database=key)
    synchronous = _synchronous_by_path.get(key, "NORMAL")
    writer = create_engine(
        url,
        poolclass=StaticPool,           # one underlying conn; write lock serialises
        connect_args={"timeout": 30.0, "check_same_thread": False},
    )
    # No limit on the reader connections: a checkout happens on the event loop,
    # and an empty pool made it wait there. A ninth `stream()` or read-only
    # transaction at once froze every task of the process for 30 s, then
    # failed (the 0.23.1 audit, B11). Past `pool_size` a connection is closed
    # when it is given back.
    reader = create_engine(
        url,
        pool_size=4,
        max_overflow=-1,
        pool_recycle=3600,
        connect_args={"timeout": 30.0, "check_same_thread": False},
    )
    # The writer takes its lock up front and waits for it on the event loop,
    # not inside SQLite (see `_attach_pragmas`); the reader stays deferred so
    # WAL readers keep running beside it.
    _attach_pragmas(writer, begin="BEGIN IMMEDIATE", busy_timeout_ms=0,
                    synchronous=synchronous, shared_fsync=synchronous == "FULL",
                    autocheckpoint=_CHECKPOINT_BACKSTOP, writer=True)
    _attach_pragmas(reader, synchronous=synchronous)
    _writer_synchronous[writer] = synchronous

    # Attach a disposal marker per engine via a WeakKeyDictionary. The
    # finalizer captures the marker in its arg list so it survives even
    # after the WKD entry is auto-cleaned on engine GC.
    for engine in (writer, reader):
        marker = _EngineDisposalMarker()
        _engine_markers[engine] = marker
        weakref.finalize(engine, _maybe_warn_undisposed_engine, key, marker)

    with _db_state_guard:
        # Another thread may have built the pair while we were: keep theirs and
        # drop ours, so the process never holds two engines for one file.
        existing = file.opened.engines
        if existing is not None:
            writer.dispose()
            reader.dispose()
            return existing
        file.opened.engines = (writer, reader)
        file.keep()
    return writer, reader


# PRAGMA synchronous per database FILE, as declared by `AsyncDB(synchronous=)`.
# Never forgotten: an AsyncDB made later without a mode takes the file's, and a
# FULL forgotten with the last one would make it NORMAL.
_synchronous_by_path: "dict[str, str]" = {}
# What each writer engine was actually built with.
_writer_synchronous: "weakref.WeakKeyDictionary[Engine, str]" = weakref.WeakKeyDictionary()


def _declare_synchronous(file: "_File", mode: str) -> None:
    """Record `PRAGMA synchronous` for a database file, refusing a conflict.

    It is a property of the file's connections, which every AsyncDB on the file
    shares, so two declarations must agree — and must come before the file is
    first opened, because an open connection is not reconfigured behind the
    back of the code already using it.
    """
    key = file.path
    with _db_state_guard:
        declared = _synchronous_by_path.get(key)
        if declared is not None and declared != mode:
            raise ValueError(
                f"{key}: synchronous={mode!r} conflicts with synchronous="
                f"{declared!r} declared by another AsyncDB on the same file"
            )
        pair = file.opened.engines
        if pair is not None and _writer_synchronous.get(pair[0], "NORMAL") != mode:
            raise ValueError(
                f"{key}: already open with synchronous="
                f"{_writer_synchronous.get(pair[0], 'NORMAL')!r}; declare "
                f"synchronous={mode!r} on the AsyncDB instances before first use"
            )
        _synchronous_by_path[key] = mode


def _is_durable(writer: Engine) -> bool:
    """True when this writer's commits must survive a power cut (synchronous=FULL)."""
    return _writer_synchronous.get(writer, "NORMAL") != "NORMAL"


# Durable writers whose file is in WAL: their commits skip the fsync.
_shared_fsync_writers: "weakref.WeakSet[Engine]" = weakref.WeakSet()


def _needs_shared_fsync(file: "_File") -> bool:
    """True when a commit on this file is durable only once `_durability_ticket` completes."""
    pair = file.opened.engines
    return pair is not None and pair[0] in _shared_fsync_writers


# The writer's sqlite3 connection, per engine. A StaticPool holds exactly one,
# and every SQLAlchemy Connection on the writer wraps that same object, so the
# point-write path can use it directly — under the write lock, like everyone.
_writer_dbapis: "weakref.WeakKeyDictionary[Engine, sqlite3.Connection]" = (
    weakref.WeakKeyDictionary()
)


def _writer_dbapi(writer: Engine) -> sqlite3.Connection:
    dbapi = _writer_dbapis.get(writer)
    if dbapi is None:
        try:
            # Opening it runs the `connect` PRAGMAs. `raw_connection()` does not
            # wrap their errors the way `writer.connect()` does, so do it here.
            proxied = writer.raw_connection()
        except sqlite3.Error as e:
            raise _wrap_db_error(e, None, None, writer.dialect) from e
        try:
            dbapi = proxied.dbapi_connection
        finally:
            proxied.close()            # StaticPool keeps the connection open
        _writer_dbapis[writer] = dbapi
    return dbapi


def _forget_writer_dbapi(writer: Engine) -> None:
    """Drop a cached connection that turned out closed (the engine was disposed)."""
    _writer_dbapis.pop(writer, None)


def _rollback_quietly(dbapi) -> None:
    try:
        if dbapi.in_transaction:
            dbapi.rollback()
    except Exception:
        pass


def _begin(dbapi) -> None:
    """`BEGIN IMMEDIATE` on the writer, by whoever holds the file's locks.

    A transaction already open there is nobody's: Ctrl-C arrived in the middle
    of a write, and the loop went on (`python -m asyncio`, a notebook). Every
    later write failed, and the other processes found the file locked (the
    audit of 0.30.0)."""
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
# pages (~40 MB). It takes a background checkpoint that never gets to run, as
# under `for x in xs: await db.save(x)`: point writes complete without giving
# the loop back, so no other task runs until the last one.
#
# Not with a SQLite that has the WAL-reset bug: that checkpoint runs after the
# COMMIT, the write lock already let go. Nothing is lost by it: such a loop
# gives way every `_YIELD_EVERY`, and the WAL stays at ~4100 pages without.
def _has_wal_reset_bug(version: "tuple[int, int, int]") -> bool:
    return not (version >= (3, 51, 3) or (3, 50, 7) <= version < (3, 51)
                or (3, 44, 6) <= version < (3, 45))


_CHECKPOINT_BACKSTOP = 0 if _has_wal_reset_bug(sqlite3.sqlite_version_info) else 10_000
