"""The connection of a `transaction()`, and how its results are read.
"""
import asyncio
import contextlib
import sqlite3
import threading
import weakref
from typing import Optional, TYPE_CHECKING, Union

from sqlalchemy.engine import Connection, Engine
from sqlalchemy.engine.cursor import (
    BufferedRowCursorFetchStrategy, CursorFetchStrategy,
    FullyBufferedCursorFetchStrategy,
)
import sqlalchemy.exc as sa_exc

from .errors import _LOST, _in_transaction, _wrap_db_error
from .connections import _in_our_transaction, _pre_begun

if TYPE_CHECKING:
    from .threads import _WriterThread


class _AwaitableConn:
    """A synchronous `Connection` that still answers `await conn.execute(...)`.

    The connection handed to `transaction()` and to a migration's `upgrade()`
    is now synchronous, but every caller in the wild writes
    `await conn.execute(text(...))` — including migration files sitting in
    other repositories, which this package cannot edit and must not break. So
    `execute` stays a coroutine function that does its work inline and hands
    back the very same `CursorResult` the async API returned (SQLAlchemy's
    async `execute` buffers into a sync result anyway, so `.fetchall()`,
    `.scalar()`, `.mappings()` and `.rowcount` behave identically).

    Everything else is proxied straight through, so `conn.begin()`,
    `conn.in_transaction()`, `conn.exec_driver_sql()` keep working.
    """

    __slots__ = ("_conn",)

    def __init__(self, conn: Connection):
        self._conn = conn

    async def execute(self, *args, **kwargs):
        return self._conn.execute(*args, **kwargs)

    async def run_sync(self, fn, *args, **kwargs):
        """Mirror of AsyncConnection.run_sync — the connection IS sync now."""
        return fn(self._conn, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._conn, name)


class _FetchInBlock(CursorFetchStrategy):
    """How the results of a `transaction()` block are read: as they were, and
    from memory once the block has ended (`_TransactionConn.buffer_results`)."""

    def __init__(self, cursor, how: CursorFetchStrategy):
        self.cursor, self.how = cursor, how

    def buffer(self) -> None:
        how = self.how
        if isinstance(how, FullyBufferedCursorFetchStrategy):
            return                      # `insert().returning()` of many: there already
        # `yield_per` and `stream_results` read some rows ahead.
        rows = list(how._rowbuffer) if isinstance(how, BufferedRowCursorFetchStrategy) else []
        cursor = self.cursor
        rows += cursor.fetchall()
        self.how = FullyBufferedCursorFetchStrategy(cursor, initial_buffer=rows)
        cursor.close()

    def soft_close(self, result, dbapi_cursor):
        self.how.soft_close(result, dbapi_cursor)

    def hard_close(self, result, dbapi_cursor):
        self.how.hard_close(result, dbapi_cursor)

    def yield_per(self, result, dbapi_cursor, num):
        # The plain one would put another strategy in the place of this.
        if type(self.how) is not CursorFetchStrategy:
            self.how.yield_per(result, dbapi_cursor, num)

    def fetchone(self, result, dbapi_cursor, hard_close=False):
        return self.how.fetchone(result, dbapi_cursor, hard_close)

    def fetchmany(self, result, dbapi_cursor, size=None):
        return self.how.fetchmany(result, dbapi_cursor, size)

    def fetchall(self, result, dbapi_cursor):
        return self.how.fetchall(result, dbapi_cursor)

    def handle_exception(self, result, dbapi_cursor, err):
        self.how.handle_exception(result, dbapi_cursor, err)


class _TransactionConn(_AwaitableConn):
    """The connection of a write `transaction()`: SQLAlchemy's only if asked for.

    `BEGIN IMMEDIATE` has already run on the sqlite3 connection. Point writes
    (`save`, `update_fields`, `delete` with `conn=`) run on it directly, with
    the statements and the type conversion they have outside a transaction
    (`_FastStmt`, `_run_on`). SQLAlchemy's Connection and Transaction objects
    cost as much as the writes themselves, all of it under the write lock:
    measured, one trade took 159 µs with them and 90 without.

    Anything else (`execute(text(...))`, a batch, any other attribute) goes
    through `_conn`: a SQLAlchemy Connection made on first use, over the same
    sqlite3 connection and the same open transaction. From then on the point
    writes use it as well, so it knows of everything that happens on it.

    One statement at a time. A long batch runs in the thread (`off_loop`), and
    beside it a `save(conn=)` of another task landed in the SAVEPOINT of a batch
    that then failed: undone, after it had been told True; and the batch, though
    right, failed with "bad parameter or other API misuse" (0.28.0 to 0.31.0). So
    the block's tasks wait for it, in order of arrival.
    """

    __slots__ = (
        "_writer", "_dbapi", "_sa", "_trans", "_lost", "path", "loop", "done", "on_commit",
        "_results", "_thread", "_keeping", "_user",
    )

    def __init__(self, writer: Engine, dbapi: sqlite3.Connection, path: str,
                 thread: "_WriterThread"):
        self._writer = writer
        self._thread = thread           # free: the block holds the write lock
        # None once SQLAlchemy has taken over, or the transaction is over: a
        # late `save(conn=)` must not land in somebody else's.
        self._dbapi: Optional[sqlite3.Connection] = dbapi
        self._sa: Optional[Connection] = None
        self._trans = None
        # SQLite rolled the transaction back by itself, as it does on some
        # errors (a full disk). What the block still writes would commit on its
        # own, and `save()` may have swallowed the error: nothing runs any more,
        # and the block ends in an error.
        self._lost = False
        self.path = path
        self.loop = asyncio.get_running_loop()
        self.done = False
        # Held by a task that keeps the connection over an `await`; made for
        # the first one. And the thread that uses the connection then.
        self._keeping: "Optional[asyncio.Lock]" = None
        self._user: Optional[int] = None
        # Run once the transaction has committed.
        self.on_commit: list = []
        self._results: list = []        # by weak reference: what `execute` returned

    @property
    def busy(self) -> bool:
        return self._keeping is not None and self._keeping.locked()

    async def free(self) -> None:
        """Wait until nobody keeps the connection. The caller must do what it
        has to without another `await`."""
        if self.busy:
            async with self._keeping:
                pass

    async def settled(self) -> bool:
        """`free()` to its end: True if a cancellation came meanwhile."""
        cancelled = False
        while self.busy:
            try:
                await self.free()
            except asyncio.CancelledError:
                cancelled = True
        return cancelled

    @contextlib.asynccontextmanager
    async def alone(self):
        """Keep the connection from the block's other tasks, over an `await`."""
        if self._keeping is None:
            self._keeping = asyncio.Lock()
        async with self._keeping:
            if self.done:
                raise sa_exc.ResourceClosedError("This Connection is closed")
            yield

    async def off_loop(self, fn):
        """`fn()` in the writer thread, alone on the connection."""
        def _run():
            self._user = threading.get_ident()
            try:
                return fn()
            finally:
                self._user = None
        async with self.alone():
            return await self._thread.run(_run)

    async def execute(self, *args, **kwargs):
        # On the loop, whatever it reads. In a thread (0.32.0) it had to be
        # looked at first, which reset `changes()`, and its rows read ahead,
        # which lost some; and at the `await` other tasks wrote in a savepoint
        # opened by this one.
        if self.busy:
            await self.free()
        return self._kept(self._conn.execute(*args, **kwargs))

    async def run_sync(self, fn, *args, **kwargs):
        if self.busy:
            await self.free()
        return fn(self._conn, *args, **kwargs)

    def exec_driver_sql(self, *args, **kwargs):
        return self._kept(self._conn.exec_driver_sql(*args, **kwargs))

    def __getattr__(self, name):
        if name in ("dialect", "engine", "info", "closed") and self._sa is not None:
            return getattr(self._sa, name)      # beside a batch too: they run nothing
        return getattr(self._conn, name)

    def _kept(self, result):
        if result.returns_rows and result.cursor is not None:
            how = result.cursor_strategy = _FetchInBlock(result.cursor, result.cursor_strategy)
            self._results.append(weakref.ref(how))
        return result

    def buffer_results(self) -> None:
        """Read to its end what the block did not, before the transaction ends.

        A result still open keeps the connection on the old snapshot: once
        another process had written, every write here failed "database is
        locked" for as long as somebody kept it (the audit of 0.30.0). Read,
        it still gives its rows after the block, as with SQLAlchemy's async."""
        for ref in self._results:
            how = ref()
            if how is not None:
                with contextlib.suppress(Exception):    # read to its end, or closed
                    how.buffer()
        self._results.clear()

    @property
    def _conn(self) -> Connection:
        if self.busy and self._user != threading.get_ident():
            # `conn.commit()`, or anything else that cannot wait.
            raise sa_exc.InvalidRequestError(
                "another task of this transaction() is running a statement: await it first")
        if self._lost:
            raise sa_exc.ResourceClosedError(_LOST)
        if self._sa is None:
            if self._dbapi is None:
                raise sa_exc.ResourceClosedError("This Connection is closed")
            dbapi, self._dbapi = self._dbapi, None
            _pre_begun.add(id(dbapi))
            try:
                conn = self._writer.connect()
                try:
                    # The writer may have been disposed under the transaction:
                    # a new connection would run the rest of the block in
                    # autocommit, each statement committed by itself.
                    if conn.connection.dbapi_connection is not dbapi:
                        raise sa_exc.ResourceClosedError(
                            "the connection of this transaction was closed"
                        )
                    self._trans = conn.begin()      # takes over the open transaction
                except BaseException:
                    conn.close()
                    raise
            except BaseException:
                self._lost = True       # closing it rolls the transaction back
                raise
            finally:
                _pre_begun.discard(id(dbapi))
            self._sa = conn
            # SQLAlchemy's statements are checked from here on, the point
            # writes' own by `_run_on` (see `_in_our_transaction`).
            _in_our_transaction.add(id(dbapi))
        return self._sa


@contextlib.contextmanager
def _guarded(dbapi):
    _in_our_transaction.add(id(dbapi))
    try:
        yield
    finally:
        _in_our_transaction.discard(id(dbapi))


def _still_open(dbapi, dialect) -> None:
    """Raise unless `dbapi` is still in the transaction it began: before a
    COMMIT, which would otherwise succeed on nothing."""
    if not _in_transaction(dbapi):
        raise _wrap_db_error(sqlite3.OperationalError(_LOST), "COMMIT", None, dialect)


ConnLike = Union[Connection, _AwaitableConn]


def _raw_conn(conn: "ConnLike") -> Connection:
    """Unwrap a caller-supplied connection to the synchronous one underneath."""
    return conn._conn if isinstance(conn, _AwaitableConn) else conn


# Keywords of the methods that take column names as keywords too. A column
# with one of these names was not filtered on: `delete_many(status="failed",
# max_retries=3)` took max_retries as the method's own and deleted every
# failed row (the 0.23.1 audit, C1). Writes route `max_retries`, and a `conn`
# that is no connection, to the column; reads keep their parameter, and
# `name__eq=` filters on the column.
_READ_KEYWORDS = frozenset({
    "order_by", "limit", "offset", "batch_size", "group_by", "count",
    "count_distinct", "sum", "avg", "min", "max", "having",
})


def _is_connection(value) -> bool:
    return isinstance(value, (Connection, _AwaitableConn))
