"""The connection of a `transaction()`, and how its results are read.
"""
import asyncio
import contextlib
import sqlite3
import threading
import weakref
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any, NoReturn

import sqlalchemy.exc as sa_exc
from sqlalchemy.engine import Connection, CursorResult, Dialect, RootTransaction
from sqlalchemy.engine.cursor import (
    BufferedRowCursorFetchStrategy,
    CursorFetchStrategy,
    FullyBufferedCursorFetchStrategy,
    ResultFetchStrategy,
)

from .connections import _changes, _dbapi_of, _rollback_quietly, _Writer, _WriterConnection
from .errors import _LOST, _in_transaction, _wrap_db_error
from .threads import _Cancellations

if TYPE_CHECKING:
    from .threads import _WriterThread


class _AwaitableConn:
    """A synchronous `Connection` that still answers `await conn.execute(...)`.

    It is what `transaction()` and a migration's `upgrade()` receive, and their
    callers write `await conn.execute(text(...))`, in migration files of other
    repositories too. So `execute` is a coroutine function that works inline and
    returns the `CursorResult`. Everything else is SQLAlchemy's.
    """

    __slots__ = ("_conn",)

    def __init__(self, conn: Connection) -> None:
        self._conn = conn

    async def execute(self, *args: Any, **kwargs: Any) -> CursorResult[Any]:
        return self._conn.execute(*args, **kwargs)

    async def run_sync[T](self, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """Mirror of AsyncConnection.run_sync — the connection IS sync now."""
        return fn(self._conn, *args, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


_ONE_MOMENT = (
    "a transaction(read_only=True) block reads the file as it was at its first read, until "
    "it ends; to read what was written since, open another block")


class _SnapshotConn(_AwaitableConn):
    """Of a `transaction(read_only=True)` block, which nothing ends before its end."""

    __slots__ = ()

    def commit(self) -> NoReturn:
        raise sa_exc.InvalidRequestError(f"conn.commit(): {_ONE_MOMENT}")

    def rollback(self) -> NoReturn:
        raise sa_exc.InvalidRequestError(f"conn.rollback(): {_ONE_MOMENT}")


def _read_at_once(result: CursorResult[Any]) -> CursorResult[Any]:
    """Where one may write, the rows of a statement are those of when it ran, as with
    SQLAlchemy's AsyncConnection: read little by little, a loop over a SELECT that updated
    its rows met them again, for ever. Not those of `yield_per` and `stream_results`, which
    ask for it."""
    how = result.cursor_strategy
    if result.returns_rows and type(how) is CursorFetchStrategy:
        cursor = result.cursor
        try:
            rows = cursor.fetchall()
        except Exception as e:
            how.handle_exception(result, cursor, e)
        result.cursor_strategy = FullyBufferedCursorFetchStrategy(cursor, initial_buffer=rows)
    return result


class _FetchInBlock(CursorFetchStrategy):
    """How a `transaction()` block reads what it asked for little by little: so, and from
    memory once the block has ended (`_TransactionConn.buffer_results`)."""

    def __init__(self, cursor: Any, how: BufferedRowCursorFetchStrategy) -> None:
        self.cursor = cursor
        self.how: ResultFetchStrategy = how

    def buffer(self) -> None:
        how, cursor = self.how, self.cursor
        if not isinstance(how, BufferedRowCursorFetchStrategy):
            return
        rows = [*how._rowbuffer, *cursor.fetchall()]
        self.how = FullyBufferedCursorFetchStrategy(cursor, initial_buffer=rows)
        cursor.close()

    def soft_close(self, result: Any, dbapi_cursor: Any) -> None:
        self.how.soft_close(result, dbapi_cursor)

    def hard_close(self, result: Any, dbapi_cursor: Any) -> None:
        self.how.hard_close(result, dbapi_cursor)

    def yield_per(self, result: Any, dbapi_cursor: Any, num: int) -> None:
        self.how.yield_per(result, dbapi_cursor, num)

    def fetchone(self, result: Any, dbapi_cursor: Any, hard_close: bool = False) -> Any:
        return self.how.fetchone(result, dbapi_cursor, hard_close)

    def fetchmany(self, result: Any, dbapi_cursor: Any, size: int | None = None) -> Any:
        return self.how.fetchmany(result, dbapi_cursor, size)

    def fetchall(self, result: Any, dbapi_cursor: Any) -> Any:
        return self.how.fetchall(result, dbapi_cursor)

    def handle_exception(self, result: Any, dbapi_cursor: Any, err: BaseException) -> NoReturn:
        self.how.handle_exception(result, dbapi_cursor, err)


class _Alone:
    """`_TransactionConn.alone()`."""
    __slots__ = ("conn", "keeping")

    def __init__(self, conn: _TransactionConn, keeping: asyncio.Lock) -> None:
        self.conn, self.keeping = conn, keeping

    async def __aenter__(self) -> None:
        self.conn.take_back()
        await self.keeping.acquire()
        self.conn.keeper = asyncio.current_task()
        if self.conn.done:
            await self.__aexit__()
            raise sa_exc.ResourceClosedError("This Connection is closed")

    async def __aexit__(self, *_: object) -> None:
        self.conn.keeper = None
        self.keeping.release()


class _TransactionConn(_AwaitableConn):
    """The connection of a write `transaction()`: SQLAlchemy's only if asked for.

    `BEGIN IMMEDIATE` has already run on the sqlite3 connection. Point writes
    (`save`, `update_fields`, `delete` with `conn=`) run on it directly (`_run_on`):
    SQLAlchemy's Connection and Transaction would nearly double the time under the
    write lock.

    Anything else (`execute(text(...))`, a batch, any other attribute) goes
    through `_conn`: a SQLAlchemy Connection made on first use, over the same
    connection and transaction. From then on the point writes use it as well, so it
    knows of everything that happens on it.

    One statement at a time: while a long batch runs in the thread (`in_turn`), the
    block's other tasks wait, in order of arrival. A `save(conn=)` beside it would
    land in the batch's SAVEPOINT, and be undone with it.
    """

    __slots__ = (
        "writer", "sqlite", "_dbapi", "_sa", "_trans", "_lost", "path", "loop", "done",
        "on_commit", "_results", "_thread", "_keeping", "keeper", "_user",
        "_changes_before",
    )

    def __init__(self, writer: _Writer, dbapi: _WriterConnection, path: str,
                 thread: _WriterThread) -> None:
        self.writer = writer
        self.sqlite = dbapi
        self._changes_before = dbapi.total_changes
        dbapi.undone = False
        self._thread = thread           # free: the block holds the write lock
        # None once SQLAlchemy has taken over, or the transaction is over: a
        # late `save(conn=)` must not land in somebody else's.
        self._dbapi: _WriterConnection | None = dbapi
        self._sa: Connection | None = None
        self._trans: RootTransaction | None = None
        # SQLite rolled the transaction back by itself, as it does on some errors (a
        # full disk). What the block still writes would commit on its own: nothing
        # runs any more, and the block ends in an error.
        self._lost = False
        self.path = path
        self.loop = asyncio.get_running_loop()
        self.done = False
        # Held by a task that keeps the connection over an `await`; made for
        # the first one. And the thread that uses the connection then.
        self._keeping: asyncio.Lock | None = None
        self.keeper: asyncio.Task | None = None
        self._user: int | None = None
        # Run once the transaction has committed.
        self.on_commit: list = []
        self._results: list = []        # by weak reference: what `execute` returned

    @property
    def busy(self) -> bool:
        return self._keeping is not None and self._keeping.locked()

    @property
    def changes(self) -> int:
        """The rows the block has written."""
        return _changes(self.sqlite) - self._changes_before

    @property
    def saved_early(self) -> bool:
        """By the caller, with `conn.commit()`."""
        trans = self._trans
        return (trans is not None and not trans.is_active and not self.sqlite.undone
                and not _in_transaction(self.sqlite))       # SQLite refused it

    async def end(self) -> None:
        """Before the COMMIT: over for the tasks the block started too, which during a
        durable one, in a thread, made a first use on its connection. Not for what
        one of them has under way in the thread."""
        self.done = True
        await self.free()
        self.buffer_results()
        self._dbapi = None

    def commit_now(self) -> None:
        """COMMIT, through SQLAlchemy if it takes part."""
        self.sqlite.wait_for_thread()
        trans = self._trans
        ended = trans is not None and not trans.is_active       # by the caller
        try:
            # SQLite may have rolled the transaction back by itself (a full disk):
            # a COMMIT would succeed on nothing, after what the block ran since was
            # committed statement by statement.
            if self._lost or not (ended or self.sqlite.in_transaction):
                raise sqlite3.OperationalError(_LOST)
            if trans is None:
                self.sqlite.commit()
            elif not ended:
                trans.commit()
        except sqlite3.Error as e:
            raise _wrap_db_error(e, "COMMIT", None, self.writer.dialect) from e

    async def undo(self) -> asyncio.CancelledError | None:
        """ROLLBACK, once nobody uses the connection any more; the cancellation that came
        meanwhile, if one did."""
        self.done = True
        cancelled = await self.settled()
        self._dbapi = None
        self.buffer_results()
        if self._trans is not None and self._trans.is_active:
            with contextlib.suppress(sa_exc.DBAPIError):        # closed: undone
                self._trans.rollback()
        # Without SQLAlchemy; and after a COMMIT that SQLite refused (a deferred
        # foreign key), which leaves the transaction open while SQLAlchemy considers
        # it over.
        _rollback_quietly(self.sqlite)
        return cancelled

    def let_go(self) -> None:
        self.done = True
        if self._sa is not None:
            self.sqlite.ours = False
            self._sa.close()

    @property
    def awaited(self) -> bool:
        """Kept by a task, or about to be: one that waited has been woken, and has not
        run yet."""
        keeping = self._keeping
        return keeping is not None and (keeping.locked() or bool(keeping._waiters))

    async def free(self) -> None:
        """Wait for those who keep the connection, or came before. The caller must do what
        it has to without another `await`."""
        if self._keeping is not None and self.awaited:
            self.take_back()
            async with self._keeping:
                pass

    def take_back(self) -> None:
        """Give the connection back for a task that a Ctrl-C ended, or took past its
        release: nobody else would, and the ROLLBACK of the block waited for ever. Whoever
        has it writes in `keeper` that it does before any other task runs."""
        keeping, keeper = self._keeping, self.keeper
        if (keeping is not None and keeping.locked()
                and (keeper is None or keeper.done() or keeper is asyncio.current_task())):
            self.sqlite.wait_for_thread()       # at its job still
            keeping.release()

    async def settled(self) -> asyncio.CancelledError | None:
        """`free()` to its end: the cancellation that came meanwhile, if one did."""
        came = _Cancellations()
        while self.busy:
            try:
                await self.free()
            except asyncio.CancelledError as e:
                came.add(e)
        return came.error

    def alone(self) -> _Alone:
        """Keep the connection from the block's other tasks, over an `await`."""
        if self._keeping is None:
            self._keeping = asyncio.Lock()
        return _Alone(self, self._keeping)

    async def in_turn[T](self, ready: Callable[[], tuple[Callable[[], T], bool]]) -> T:
        """Once nobody else uses the connection, what `ready()` gives: run here or, if it
        is long, in the writer thread.

        One turn for all of it. A batch that waited for the others, and then queued to use
        the thread, went behind what had come after it: it wrote over newer values."""
        async with self.alone():
            self._user = threading.get_ident()
            try:
                fn, long = ready()
                if not long:
                    return fn()
            finally:
                self._user = None

            def _run() -> T:
                self._user = threading.get_ident()
                try:
                    return fn()
                finally:
                    self._user = None
            return await self._thread.run(_run)

    async def execute(self, *args: Any, **kwargs: Any) -> CursorResult[Any]:
        # On the loop, whatever it reads: at an `await`, other tasks would write in
        # a savepoint opened by this statement.
        if self.awaited:
            await self.free()
        return self._kept(self._conn.execute(*args, **kwargs))

    async def run_sync[T](self, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        if self.awaited:
            await self.free()
        return fn(self._conn, *args, **kwargs)

    def exec_driver_sql(self, *args: Any, **kwargs: Any) -> CursorResult[Any]:
        return self._kept(self._conn.exec_driver_sql(*args, **kwargs))

    def __getattr__(self, name: str) -> Any:
        if name in ("dialect", "engine", "info", "closed") and self._sa is not None:
            return getattr(self._sa, name)      # beside a batch too: they run nothing
        return getattr(self._conn, name)

    def _kept(self, result: CursorResult[Any]) -> CursorResult[Any]:
        how = _read_at_once(result).cursor_strategy
        if isinstance(how, BufferedRowCursorFetchStrategy):
            in_block = result.cursor_strategy = _FetchInBlock(result.cursor, how)
            self._results.append(weakref.ref(in_block))
        return result

    def buffer_results(self) -> None:
        """Read to its end what the block did not, before the transaction ends: a
        result still open keeps the connection on the old snapshot, and once another
        process has written every write here fails. It still gives its rows after the
        block."""
        for ref in self._results:
            how = ref()
            if how is not None:
                with contextlib.suppress(Exception):    # read to its end, or closed
                    how.buffer()
        self._results.clear()

    @property
    def _conn(self) -> Connection:      # type: ignore[override]  # made on first use
        if self.done:
            # Also while the COMMIT runs in its thread: a write would be in it, or not.
            raise sa_exc.ResourceClosedError("This Connection is closed")
        if self.busy and self._user != threading.get_ident():
            # `conn.commit()`, or anything else that cannot wait.
            raise sa_exc.InvalidRequestError(
                "another task of this transaction() is running a statement: await it first")
        if self._lost:
            raise sa_exc.ResourceClosedError(_LOST)
        if self._sa is None:
            dbapi, self._dbapi = self._dbapi, None
            assert dbapi is not None    # else `done`, or `_lost`
            dbapi.begun = True
            try:
                conn = self.writer.connect()
                try:
                    # The writer may have been disposed under the transaction:
                    # a new connection would run the rest of the block in
                    # autocommit, each statement committed by itself.
                    if _dbapi_of(conn) is not dbapi:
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
                dbapi.begun = False
            self._sa = conn
            # SQLAlchemy's statements are checked from here on, the point
            # writes' own by `_run_on` (see `_WriterConnection.ours`).
            dbapi.ours = True
        return self._sa


@contextlib.contextmanager
def _guarded(dbapi: _WriterConnection) -> Iterator[None]:
    dbapi.ours = True
    try:
        yield
    finally:
        dbapi.ours = False


def _still_open(dbapi: sqlite3.Connection, dialect: Dialect) -> None:
    """Raise unless `dbapi` is still in the transaction it began: before a
    COMMIT, which would otherwise succeed on nothing."""
    if not _in_transaction(dbapi):
        raise _wrap_db_error(sqlite3.OperationalError(_LOST), "COMMIT", None, dialect)


ConnLike = Connection | _AwaitableConn


def _raw_conn(conn: ConnLike) -> Connection:
    """Unwrap a caller-supplied connection to the synchronous one underneath."""
    return conn._conn if isinstance(conn, _AwaitableConn) else conn


# Keywords of the methods that take column names as keywords too. A column can have
# one of these names, and ignoring that filter would delete too much. Writes route
# `max_retries`, and a `conn` that is no connection, to the column; reads keep their
# parameter, and `name__eq=` filters on the column.
_READ_KEYWORDS = frozenset({
    "order_by", "limit", "offset", "batch_size", "group_by", "count",
    "count_distinct", "sum", "avg", "min", "max", "having",
})


def _is_connection(value: Any) -> bool:
    return isinstance(value, (Connection, _AwaitableConn))
