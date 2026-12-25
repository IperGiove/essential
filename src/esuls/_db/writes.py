"""Point writes: statements compiled once per shape, run inline or committed in
groups.
"""
import asyncio
import collections
import functools
import itertools
import sqlite3
from collections.abc import Callable
from time import monotonic
from typing import TYPE_CHECKING, Any, NamedTuple

from sqlalchemy import Select
from sqlalchemy.engine import Compiled, Dialect
from sqlalchemy.sql import operators as sa_operators
from sqlalchemy.sql.compiler import SQLCompiler

from .checkpoints import _after_commit
from .connections import _WRITE_LOCK_TIMEOUT, _begin, _get_engines, _rollback_quietly, _Writer
from .errors import _in_transaction, _is_sqlite_busy, _is_stale_connection, _wrap_db_error
from .fsync import _commits_off_loop, _durability_ticket, _note_write_time, _timed
from .locks import _locked_out, _open_write, _WriteLock
from .threads import _wait_out

if TYPE_CHECKING:
    from .files import _File


# ─── the write path: lock wait, precompiled statements, group commit ─────
#
# Three things happen here, each one measured before it was written:
#
# 1. The wait for ANOTHER PROCESS's write lock happens on the event loop
#    (`_begin_immediate`), never inside SQLite. A worker waiting for the file
#    keeps serving everything else.
#
# 2. Point writes (`save`, `update_fields`, `delete` by id) run a statement
#    compiled ONCE per shape (`_FastStmt`) on the raw sqlite3 connection.
#    SQLAlchemy could not cache the upsert (`ON CONFLICT DO UPDATE` has no cache
#    key), so it rebuilt and recompiled it on every save: 334 µs per save
#    against 15 µs for the same upsert + COMMIT in sqlite3. Errors are wrapped
#    back into the SQLAlchemy exceptions callers already catch.
#
# 3. Point writes that find the writer busy queue up per database file, and
#    the queue commits them as ONE transaction (`_drain_writes`), each inside a
#    SAVEPOINT so one bad write fails alone. Under `synchronous=FULL` a commit
#    waits for the disk (~1.1 ms here); one per write capped the file at ~900
#    writes/s, one per group does not. With nothing in the way a write never
#    queues: it runs at once, as before (`_try_inline_write`).


class _FastStmt:
    """A write statement compiled ONCE, executed with positional parameters.

    The SQL is SQLAlchemy's own compilation of the statement the slow path
    built, and each value goes through the same bind processor SQLAlchemy would
    apply (`TypeDecorator.process_bind_param` and the dialect's own), so the
    bytes stored are identical; only the per-call rebuilding is gone.
    """
    __slots__ = ("sql", "keys", "processors", "dialect", "_plain")

    def __init__(self, compiled: Compiled, dialect: Dialect) -> None:
        if not isinstance(compiled, SQLCompiler) or compiled.positiontup is None:
            # Never on SQLite, whose parameters are question marks.
            raise RuntimeError("the fast write path needs a positional dialect")
        self.sql: str = compiled.string
        self.keys: tuple[str, ...] = tuple(compiled.positiontup)
        self.processors = tuple(
            compiled.binds[k].type.dialect_impl(dialect).bind_processor(dialect)
            for k in self.keys
        )
        self.dialect = dialect
        # Nothing to convert: the values as they are, in order.
        self._plain = all(p is None for p in self.processors)

    def bind(self, values: dict[str, Any]) -> tuple:
        """The positional parameters for `values`, converted for sqlite3.

        A value its type rejects raises `StatementError`, as it did when
        SQLAlchemy converted it during execute.
        """
        try:
            if self._plain:
                return tuple([values[k] for k in self.keys])
            return tuple([
                values[k] if proc is None else proc(values[k])
                for k, proc in zip(self.keys, self.processors)
            ])
        except Exception as e:
            raise _wrap_db_error(e, self.sql, values, self.dialect) from e


class _FastRead:
    """A SELECT compiled ONCE, run on the raw sqlite3 connection.

    The parameters go through `_FastStmt`, so they are bound exactly as
    SQLAlchemy binds them; each column of each row goes through the result
    processor SQLAlchemy would apply (`TypeDecorator.process_result_value` and
    the dialect's own), so the rows are the ones `.mappings()` returned. What
    is gone is the per-call work around the query: building the statement,
    deriving its cache key, the execution context, the BEGIN and ROLLBACK the
    shared read connection paid for every read — measured, 37 of the 44 µs of
    a `get_by_id`, for 7 µs of SQLite.
    """
    __slots__ = ("query", "fixed", "keys", "processors")

    def __init__(self, stmt: Select[Any], dialect: Dialect) -> None:
        compiled = stmt.compile(dialect=dialect)
        self.query = _FastStmt(compiled, dialect)
        # Parameters SQLAlchemy put there with a value of their own — SQLite's
        # compiler writes `OFFSET 0` as `OFFSET ?` when there is no offset.
        self.fixed: dict[str, Any] = {
            k: b.effective_value for k, b in compiled.binds.items() if not b.required
        }
        columns = stmt.selected_columns
        self.keys: tuple[str, ...] = tuple(str(c.key) for c in columns)
        self.processors = tuple(
            (i, proc)
            for i, c in enumerate(columns)
            if (proc := c.type.dialect_impl(dialect).result_processor(dialect, None))
            is not None
        )

    def rows(self, dbapi: sqlite3.Connection, values: dict[str, Any]) -> list[dict[str, Any]]:
        """The rows for `values`, as dicts keyed like `.mappings()`.

        With the connection in autocommit, the SELECT runs in a read
        transaction of its own that ends when `fetchall` has consumed it: no
        snapshot outlives the call, and none is left to roll back.
        """
        params = self.query.bind({**self.fixed, **values} if self.fixed else values)
        try:
            raw = dbapi.execute(self.query.sql, params).fetchall()
        except sqlite3.Error as e:
            raise _wrap_db_error(e, self.query.sql, params, self.query.dialect) from e
        keys, processors = self.keys, self.processors
        if not processors:
            return [dict(zip(keys, r)) for r in raw]
        out = []
        for r in raw:
            r = list(r)
            for i, proc in processors:
                r[i] = proc(r[i])
            out.append(dict(zip(keys, r)))
        return out

    def objects[T](
        self, dbapi: sqlite3.Connection, values: dict[str, Any], make: Callable[..., T],
    ) -> list[T]:
        """The rows for `values` as `make(*row)`: no dict in between."""
        params = self.query.bind({**self.fixed, **values} if self.fixed else values)
        try:
            raw = dbapi.execute(self.query.sql, params).fetchall()
        except sqlite3.Error as e:
            raise _wrap_db_error(e, self.query.sql, params, self.query.dialect) from e
        processors = self.processors
        if not processors:
            return [make(*r) for r in raw]
        out = []
        for r in raw:
            r = list(r)
            for i, proc in processors:
                r[i] = proc(r[i])
            out.append(make(*r))
        return out


# Off only in tests, to compare the compiled read path with SQLAlchemy's.
_FAST_READS = True

# The `find()` filters the compiled path takes, and the SQLAlchemy operator
# each one compares with — the one `coerce_compared_value` is asked about.
_FAST_FILTER_OPS: dict[str, Any] = {
    "eq": sa_operators.eq, "neq": sa_operators.ne,
    "gt": sa_operators.gt, "gte": sa_operators.ge,
    "lt": sa_operators.lt, "lte": sa_operators.le,
    "like": sa_operators.like_op, "between": sa_operators.and_,
    "is_null": None, "not_null": None,
}


_NOT_NOW = object()

# Bind name for the primary key in point UPDATE / DELETE. Starts with a digit,
# so no column can share it (identifiers must start with a letter or `_`):
# in an UPDATE the SET binds are named after the columns.
_PK_BIND = "0pk"


def _try_inline_write(lock: _WriteLock, stmt: _FastStmt, params: tuple) -> Any:
    """The uncontended point write: BEGIN, the statement, COMMIT, right here.

    The caller has checked that nothing in this process holds or awaits the
    write lock, and nothing below awaits, so nothing can interleave. Returns
    the rowcount, or `_NOT_NOW` when the write has to queue instead: another
    process holds the lock or waits for its turn, or the write is durable. A durable write waits for
    the disk anyway, and in the queue it shares its COMMIT with the others:
    measured, committing each one here instead wrote the same pages to the WAL
    once per write, and 64 concurrent writers fell from 7,890 to 4,926/s.
    """
    file = lock.file
    writer, _ = _get_engines(file)
    if writer.durable or _commits_off_loop(file):
        return _NOT_NOW
    dbapi = writer.dbapi()
    if not lock.baton.try_take(lock):  # another event loop is writing
        return _NOT_NOW
    try:
        if not lock.turn.take(writer):
            return _NOT_NOW
        t0 = monotonic()
        try:
            return _inline_write(file, writer, dbapi, stmt, params)
        finally:
            lock.turn.end()
            _note_write_time(file, monotonic() - t0)
    finally:
        lock.baton.give(lock)


def _inline_write(
    file: _File, writer: _Writer, dbapi: sqlite3.Connection, stmt: _FastStmt, params: tuple,
) -> Any:
    what = "BEGIN IMMEDIATE"
    try:
        try:
            dbapi.execute(what)
        except sqlite3.OperationalError as e:
            if "within a transaction" not in str(e):
                raise
            _begin(dbapi)
        what = stmt.sql
        rowcount = dbapi.execute(what, params).rowcount
        what = "COMMIT"
        dbapi.commit()
    except Exception as e:
        if what == "BEGIN IMMEDIATE":
            if isinstance(e, sqlite3.OperationalError) and _is_sqlite_busy(e):
                return _NOT_NOW
            if isinstance(e, sqlite3.ProgrammingError) and _is_stale_connection(e):
                writer.forget_dbapi()
                return _NOT_NOW
        _rollback_quietly(dbapi)
        raise _wrap_db_error(
            e, what, params if what is stmt.sql else None, stmt.dialect) from e
    except BaseException:               # Ctrl-C
        _rollback_quietly(dbapi)
        raise
    _after_commit(file, dbapi)
    return rowcount


# A group's members run on the loop when the commit does (synchronous=NORMAL):
# the cap bounds how long one group can hold it, at a few µs per member.
_MAX_GROUP = 256


class _Queued(NamedTuple):
    """A point write waiting for its group."""
    stmt: _FastStmt
    params: tuple
    fut: asyncio.Future             # its caller's: the rowcount, or the error
    deadline: float                 # on the loop's clock
    long: bool                      # its group runs in the writer's thread


# What became of a member of a group: its rowcount, or the error.
type _Outcome = tuple[int | None, Any]


class _WriteQueue:
    """Point writes waiting for one database file, in one event loop."""
    __slots__ = ("pending", "task", "timer")

    def __init__(self, pending: collections.deque[_Queued]) -> None:
        self.pending = pending          # the `_WriteLock`'s, which looks at it
        self.task: asyncio.Task | None = None
        self.timer: asyncio.TimerHandle | None = None

    def fill(self, batch: list[_Queued], now: float = 0.0) -> None:
        """Move to `batch` as many writes as a group takes. Not those whose caller
        gave up; those whose deadline is before `now` fail."""
        while self.pending and len(batch) < _MAX_GROUP:
            item = self.pending.popleft()
            if item.fut.done():
                continue
            if item.deadline <= now:
                item.fut.set_exception(_locked_out())
                continue
            batch.append(item)

    def put_back(self, items: list[_Queued]) -> None:
        """To run before those queued since."""
        self.pending.extendleft(reversed(items))

    def stop_timer(self) -> None:
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None


def _expire_at_deadline(queue: _WriteQueue, loop: asyncio.AbstractEventLoop) -> None:
    """While the drain waits for the write lock: fail each write queued at its
    own deadline. Behind transactions that came later, a `save()` waited up to
    twice its 30 s."""
    now = loop.time()
    at = now + _WRITE_LOCK_TIMEOUT      # nothing queued later ends before
    for item in queue.pending:
        if not item.fut.done():
            if item.deadline > now:
                at = item.deadline
                break
            item.fut.set_exception(_locked_out())
    queue.timer = loop.call_at(at, _expire_at_deadline, queue, loop)


def _run_group(dbapi: sqlite3.Connection, batch: list[_Queued]) -> list[_Outcome]:
    """Run a group of point writes in the open transaction, then COMMIT.

    Returns one `(rowcount, error)` per member. Each member of a multi-write
    group runs inside its own SAVEPOINT, so a constraint violation undoes that
    write alone and the rest still commit — the same outcome each caller got
    when every write had its own transaction. What the members DO share is the
    COMMIT: if it fails, every write in the group fails with it.
    """
    outcomes: list[_Outcome] = []
    if len(batch) == 1:
        stmt, params, *_ = batch[0]
        try:
            outcomes.append((dbapi.execute(stmt.sql, params).rowcount, None))
        except Exception as e:
            _rollback_quietly(dbapi)
            return [(None, _wrap_db_error(e, stmt.sql, params, stmt.dialect))]
    else:
        for stmt, params, *_ in batch:
            dbapi.execute("SAVEPOINT esuls_write")
            try:
                rowcount = dbapi.execute(stmt.sql, params).rowcount
            except Exception as e:
                own = _wrap_db_error(e, stmt.sql, params, stmt.dialect)
                if not _in_transaction(dbapi):
                    # SQLite rolled it all back (a full disk): the writes before
                    # this one went with it, the rest have not run. They go
                    # again; every one was told "no such savepoint", the disk's
                    # error hidden.
                    done = len(outcomes)
                    return [*[(None, _REQUEUED)] * done, (None, own),
                            *[(None, _REQUEUED)] * (len(batch) - done - 1)]
                dbapi.execute("ROLLBACK TO esuls_write")
                outcomes.append((None, own))
            else:
                outcomes.append((rowcount, None))
            dbapi.execute("RELEASE esuls_write")
    try:
        dbapi.commit()
    except Exception as e:
        _rollback_quietly(dbapi)
        dialect = batch[0].stmt.dialect
        return [
            (None, own if own is not None else _wrap_db_error(e, "COMMIT", None, dialect))
            for _, own in outcomes
        ]
    return outcomes


# A member of a group whose transaction SQLite ended: queued again.
_REQUEUED = object()


def _settle_when_durable(
    batch: list[_Queued], outcomes: list[_Outcome], ticket: asyncio.Future[None],
) -> None:
    """`_settle`, once the fsync covering the group's COMMIT has run."""
    if ticket.cancelled():
        for item in batch:
            if not item.fut.done():
                item.fut.cancel()
        return
    error = ticket.exception()
    if error is not None:
        outcomes = [(None, own if own is not None else error) for _, own in outcomes]
    _settle(batch, outcomes)


def _settle(batch: list[_Queued], outcomes: list[_Outcome]) -> None:
    for item, (result, error) in zip(batch, outcomes):
        fut = item.fut
        if fut.done():                 # its caller was cancelled meanwhile
            continue
        if error is None:
            fut.set_result(result)
        else:
            fut.set_exception(error)


def _fail_group(
    queue: _WriteQueue, batch: list[_Queued], error: Exception, now: float,
) -> None:
    """The group's transaction did not begin. When the file was locked, only the
    writes whose deadline has come have waited enough."""
    if "database is locked" in str(error):
        queue.put_back([i for i in batch if i.deadline > now and not i.fut.done()])
        batch = [i for i in batch if i.deadline <= now]
    _settle(batch, [(None, error)] * len(batch))


async def _commit_group(
    lock: _WriteLock, writer: _Writer, dbapi: sqlite3.Connection, batch: list[_Queued],
) -> tuple[list[_Outcome], bool]:
    """`_run_group`, on the loop or in the writer's thread: its outcomes, and
    whether this task was cancelled meanwhile."""
    file, cancelled = lock.file, False
    try:
        if writer.durable or _commits_off_loop(file) or any(item.long for item in batch):
            fut = lock.thread.submit(functools.partial(_timed, file, _run_group, dbapi, batch))
            cancelled = await _wait_out(fut)
            return fut.result(), cancelled
        t0 = monotonic()
        outcomes = _run_group(dbapi, batch)
        _note_write_time(file, monotonic() - t0)
        return outcomes, cancelled
    except Exception as e:
        _rollback_quietly(dbapi)
        error = _wrap_db_error(e, None, None, writer.dialect)
        return [(None, error)] * len(batch), cancelled
    except BaseException:               # Ctrl-C
        _rollback_quietly(dbapi)
        raise


async def _drain_writes(queue: _WriteQueue, lock: _WriteLock) -> None:
    """Commit everything queued for one database file, a group at a time.

    A task of its own, not one of the callers': a caller cancelled while its
    write waits must not strand the writes queued behind it. A write whose
    caller was cancelled before its group started is skipped; one cancelled
    after that may still commit (the caller has stopped listening, the
    database has not).
    """
    file, loop = lock.file, asyncio.get_running_loop()
    batch: list[_Queued] = []
    try:
        while queue.pending:
            if lock.locked() or lock.waiting or lock.baton.taken_by_another(lock):
                _expire_at_deadline(queue, loop)
            async with lock:
                queue.stop_timer()
                batch = []
                queue.fill(batch, loop.time())
                if not batch:
                    continue
                try:
                    # Until the first deadline: with the last, the oldest write
                    # waited up to twice its 30 s.
                    writer, dbapi = await _open_write(
                        file, min(item.deadline for item in batch)
                    )
                except Exception as e:
                    _fail_group(queue, batch, e, loop.time())
                    batch = []
                    continue
                # Again, now that the lock is ours: the wait for it can be long,
                # and a caller that gave up meanwhile must not be written. What
                # was queued meanwhile joins the group: a write that came a
                # step of the loop later (`_YIELD_EVERY`) made a COMMIT of its
                # own.
                batch = [item for item in batch if not item.fut.done()]
                queue.fill(batch)
                if not batch:
                    _rollback_quietly(dbapi)
                    continue
                outcomes, cancelled = await _commit_group(lock, writer, dbapi, batch)
                if any(error is _REQUEUED for _, error in outcomes):
                    done = [error is not _REQUEUED for _, error in outcomes]
                    queue.put_back([item for item, ran in zip(batch, done) if not ran])
                    batch = list(itertools.compress(batch, done))
                    outcomes = list(itertools.compress(outcomes, done))
                _after_commit(file, dbapi)
                if writer.shares_fsync:
                    # Committed, not yet durable: the callers hear back after the
                    # fsync, while this loop already commits the next group.
                    _durability_ticket(file).add_done_callback(
                        functools.partial(_settle_when_durable, batch, outcomes)
                    )
                else:
                    _settle(batch, outcomes)
                batch = []
                if cancelled:
                    raise asyncio.CancelledError()
    except BaseException as e:
        # Loop shutting down, or a bug: never leave a caller waiting forever.
        for item in (*batch, *queue.pending):
            if item.fut.done():
                continue
            if isinstance(e, Exception):
                item.fut.set_exception(e)
            else:
                item.fut.cancel()
        queue.pending.clear()
        if not isinstance(e, Exception):
            raise                       # else its callers have it; nobody awaits this task
    finally:
        queue.stop_timer()
        queue.task = None
        lock.settle()
