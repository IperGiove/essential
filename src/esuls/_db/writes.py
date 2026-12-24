"""Point writes: statements compiled once per shape, run inline or committed in
groups.
"""
import asyncio
import collections
import functools
import sqlite3
from time import monotonic
from typing import Any, Dict, List, Optional, TYPE_CHECKING

from sqlalchemy.engine import Engine
from sqlalchemy.sql import operators as sa_operators

from .errors import (
    _in_transaction, _is_sqlite_busy, _is_stale_connection, _wrap_db_error,
)
from .threads import _wait_out
from .connections import (
    _WRITE_LOCK_TIMEOUT, _begin, _forget_writer_dbapi, _get_engines, _is_durable,
    _rollback_quietly, _shared_fsync_writers, _writer_dbapi,
)
from .fsync import _commits_off_loop, _durability_ticket, _note_write_time, _timed
from .locks import _WriteLock, _locked_out, _open_write
from .checkpoints import _after_commit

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

    def __init__(self, compiled, dialect):
        if compiled.positiontup is None:  # pragma: no cover - sqlite is qmark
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

    def bind(self, values: Dict[str, Any]) -> tuple:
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

    def __init__(self, stmt, dialect):
        compiled = stmt.compile(dialect=dialect)
        self.query = _FastStmt(compiled, dialect)
        # Parameters SQLAlchemy put there with a value of their own — SQLite's
        # compiler writes `OFFSET 0` as `OFFSET ?` when there is no offset.
        self.fixed: Dict[str, Any] = {
            k: b.effective_value for k, b in compiled.binds.items() if not b.required
        }
        columns = stmt.selected_columns
        self.keys: tuple[str, ...] = tuple(c.key for c in columns)
        self.processors = tuple(
            (i, proc)
            for i, c in enumerate(columns)
            if (proc := c.type.dialect_impl(dialect).result_processor(dialect, None))
            is not None
        )

    def rows(self, dbapi, values: Dict[str, Any]) -> List[Dict[str, Any]]:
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

    def objects(self, dbapi, values: Dict[str, Any], make) -> list:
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
_FAST_FILTER_OPS: Dict[str, Any] = {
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


def _try_inline_write(lock: _WriteLock, stmt: _FastStmt, params: tuple):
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
    if _is_durable(writer) or _commits_off_loop(file):
        return _NOT_NOW
    dbapi = _writer_dbapi(writer)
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


def _inline_write(file: "_File", writer: Engine, dbapi, stmt: _FastStmt, params: tuple):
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
                _forget_writer_dbapi(writer)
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


class _WriteQueue:
    """Point writes waiting for one database file, in one event loop."""
    __slots__ = ("pending", "task", "timer")

    def __init__(self):
        self.pending: "collections.deque[tuple[_FastStmt, tuple, asyncio.Future]]" = (
            collections.deque()
        )
        self.task: "Optional[asyncio.Task]" = None
        self.timer: "Optional[asyncio.TimerHandle]" = None


def _expire_at_deadline(queue: _WriteQueue, loop) -> None:
    """While the drain waits for the write lock: fail each write queued at its
    own deadline. Behind transactions that came later, a `save()` waited up to
    twice its 30 s (the audit of 0.30.0)."""
    now = loop.time()
    at = now + _WRITE_LOCK_TIMEOUT      # nothing queued later ends before
    for item in queue.pending:
        if not item[2].done():
            if item[3] > now:
                at = item[3]
                break
            item[2].set_exception(_locked_out())
    queue.timer = loop.call_at(at, _expire_at_deadline, queue, loop)


def _run_group(dbapi, batch: list) -> list:
    """Run a group of point writes in the open transaction, then COMMIT.

    Returns one `(rowcount, error)` per member. Each member of a multi-write
    group runs inside its own SAVEPOINT, so a constraint violation undoes that
    write alone and the rest still commit — the same outcome each caller got
    when every write had its own transaction. What the members DO share is the
    COMMIT: if it fails, every write in the group fails with it.
    """
    outcomes: list = []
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
                    # again; every one was told "no such savepoint", the
                    # disk's error hidden (found re-running the audit on 0.27.0).
                    done = len(outcomes)
                    return [*[(None, _AGAIN)] * done, (None, own),
                            *[(None, _AGAIN)] * (len(batch) - done - 1)]
                dbapi.execute("ROLLBACK TO esuls_write")
                outcomes.append((None, own))
            else:
                outcomes.append((rowcount, None))
            dbapi.execute("RELEASE esuls_write")
    try:
        dbapi.commit()
    except Exception as e:
        _rollback_quietly(dbapi)
        dialect = batch[0][0].dialect
        return [
            (None, own if own is not None else _wrap_db_error(e, "COMMIT", None, dialect))
            for _, own in outcomes
        ]
    return outcomes


# A member of a group whose transaction SQLite ended: queued again.
_AGAIN = object()


def _settle_when_durable(batch: list, outcomes: list, ticket: "asyncio.Future") -> None:
    """`_settle`, once the fsync covering the group's COMMIT has run."""
    if ticket.cancelled():
        for item in batch:
            if not item[2].done():
                item[2].cancel()
        return
    error = ticket.exception()
    if error is not None:
        outcomes = [(None, own if own is not None else error) for _, own in outcomes]
    _settle(batch, outcomes)


def _settle(batch: list, outcomes: list) -> None:
    for (_, _, fut, *_), (result, error) in zip(batch, outcomes):
        if fut.done():                 # its caller was cancelled meanwhile
            continue
        if error is None:
            fut.set_result(result)
        else:
            fut.set_exception(error)


async def _drain_writes(queue: _WriteQueue, lock: _WriteLock) -> None:
    """Commit everything queued for one database file, a group at a time.

    A task of its own, not one of the callers': a caller cancelled while its
    write waits must not strand the writes queued behind it. A write whose
    caller was cancelled before its group started is skipped; one cancelled
    after that may still commit (the caller has stopped listening, the
    database has not).
    """
    file, loop = lock.file, asyncio.get_running_loop()
    batch: list = []
    try:
        while queue.pending:
            if lock.locked() or lock.waiting or lock.baton.taken_by_another(lock):
                _expire_at_deadline(queue, loop)
            async with lock:
                if queue.timer is not None:
                    queue.timer.cancel()
                    queue.timer = None
                batch = []
                now = loop.time()
                while queue.pending and len(batch) < _MAX_GROUP:
                    item = queue.pending.popleft()
                    if item[2].done():
                        continue
                    if item[3] <= now:          # waited its 30 s already
                        item[2].set_exception(_locked_out())
                        continue
                    batch.append(item)
                if not batch:
                    continue
                try:
                    # Until the first deadline: with the last, the oldest write
                    # waited up to twice its 30 s (found re-running the audit
                    # on 0.27.0). The others go back in the queue.
                    writer, dbapi = await _open_write(
                        file, min(item[3] for item in batch)
                    )
                except Exception as e:
                    now = loop.time()
                    if "database is locked" in str(e):
                        later = [item for item in batch if item[3] > now and not item[2].done()]
                        _settle([i for i in batch if i not in later],
                                [(None, e)] * (len(batch) - len(later)))
                        queue.pending.extendleft(reversed(later))
                    else:
                        _settle(batch, [(None, e)] * len(batch))
                    batch = []
                    continue
                # Again, now that the lock is ours: the wait for it can be long,
                # and a caller that gave up meanwhile must not be written. What
                # was queued meanwhile joins the group: a write that came a
                # step of the loop later (`_YIELD_EVERY`) made a COMMIT of its
                # own.
                batch = [item for item in batch if not item[2].done()]
                while queue.pending and len(batch) < _MAX_GROUP:
                    item = queue.pending.popleft()
                    if not item[2].done():
                        batch.append(item)
                if not batch:
                    _rollback_quietly(dbapi)
                    continue
                cancelled = False
                try:
                    if (_is_durable(writer) or _commits_off_loop(file)
                            or any(item[4] for item in batch)):
                        fut = lock.thread.submit(
                            functools.partial(_timed, file, _run_group, dbapi, batch)
                        )
                        cancelled = await _wait_out(fut)
                        outcomes = fut.result()
                    else:
                        t0 = monotonic()
                        outcomes = _run_group(dbapi, batch)
                        _note_write_time(file, monotonic() - t0)
                except Exception as e:
                    _rollback_quietly(dbapi)
                    err = _wrap_db_error(e, None, None, writer.dialect)
                    outcomes = [(None, err)] * len(batch)
                except BaseException:   # Ctrl-C
                    _rollback_quietly(dbapi)
                    raise
                if any(out[1] is _AGAIN for out in outcomes):
                    queue.pending.extendleft(reversed(
                        [item for item, out in zip(batch, outcomes) if out[1] is _AGAIN]))
                    kept = [(item, out) for item, out in zip(batch, outcomes)
                            if out[1] is not _AGAIN]
                    batch, outcomes = [k[0] for k in kept], [k[1] for k in kept]
                _after_commit(file, dbapi)
                if writer in _shared_fsync_writers:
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
        for _, _, fut, *_ in [*batch, *queue.pending]:
            if fut.done():
                continue
            if isinstance(e, Exception):
                fut.set_exception(e)
            else:
                fut.cancel()
        queue.pending.clear()
        if not isinstance(e, Exception):
            raise                       # else its callers have it; nobody awaits this task
    finally:
        if queue.timer is not None:
            queue.timer.cancel()
            queue.timer = None
        queue.task = None
        lock.settle()
