"""Point writes: statements compiled once per shape, run inline or committed in
groups.
"""
import asyncio
import collections
import functools
import itertools
import sqlite3
from time import monotonic
from typing import TYPE_CHECKING, Any, NamedTuple

from .checkpoints import _after_commit
from .connections import _WRITE_LOCK_TIMEOUT, _begin, _rollback_quietly, _Writer
from .errors import _in_transaction, _is_sqlite_busy, _is_stale_connection, _wrap_db_error
from .fsync import _commits_off_loop, _durability_ticket, _note_write_time, _timed
from .locks import _locked_out, _open_write, _WriteLock
from .statements import _FastStmt
from .threads import _wait_out

if TYPE_CHECKING:
    from .files import _File


# ─── the write path ──────────────────────────────────────────────────────
#
# 1. The wait for another process's write lock happens on the event loop
#    (`_begin_immediate`), never inside SQLite.
#
# 2. Point writes (`save`, `update_fields`, `delete` by id) run a statement compiled
#    once per shape (`_FastStmt`) on the sqlite3 connection. SQLAlchemy compiles an
#    upsert at every call (`ON CONFLICT DO UPDATE` has no cache key): 334 µs a save,
#    against 15. Errors are wrapped into the SQLAlchemy exceptions callers catch.
#
# 3. Point writes that find the writer busy queue up, and the queue commits them as
#    ONE transaction (`_drain_writes`), each inside a SAVEPOINT so that one bad write
#    fails alone. With nothing in the way a write runs at once (`_try_inline_write`).


_NOT_NOW = object()

def _try_inline_write(lock: _WriteLock, stmt: _FastStmt, params: tuple) -> Any:
    """The uncontended point write: BEGIN, the statement, COMMIT, right here.

    The caller has checked that nothing in this loop holds or awaits the write
    lock, and nothing below awaits, so nothing can interleave. Returns the rowcount,
    or `_NOT_NOW` when the write has to queue: another loop or process holds the file
    or waits for its turn, or the write is durable, and in the queue it shares its
    COMMIT with others.
    """
    with lock.mutex:
        file, writer, turn = lock.file, lock.writer(), lock.turn
        in_a_series = turn.held
        if writer.durable or _commits_off_loop(file) or not turn.take():
            return _NOT_NOW
        t0 = monotonic()
        try:
            return _inline_write(file, writer, stmt, params)
        finally:
            if in_a_series:
                lock.settle()           # others wait: not after each write
            else:
                turn.end()
            _note_write_time(file, monotonic() - t0)


def _inline_write(file: _File, writer: _Writer, stmt: _FastStmt, params: tuple) -> Any:
    dbapi = writer.dbapi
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
                return _NOT_NOW         # `_open_write` opens another
        _rollback_quietly(dbapi)
        raise _wrap_db_error(
            e, what, params if what is stmt.sql else None, stmt.dialect) from e
    except BaseException:               # Ctrl-C
        _rollback_quietly(dbapi)
        raise
    _after_commit(file, writer)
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
    """Run a group of point writes in the open transaction, then COMMIT. Returns one
    `(rowcount, error)` per member.

    In a group of several each runs in its own SAVEPOINT: one that breaks a
    constraint is undone alone. If the COMMIT fails, they all fail with it.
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
                    # SQLite rolled it all back (a full disk): the writes before this one
                    # went with it, the rest have not run. They go again.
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
            cancelled = await _wait_out(fut) is not None
            return fut.result(), cancelled
        t0 = monotonic()
        outcomes = _run_group(dbapi, batch)
        _note_write_time(file, monotonic() - t0)
        return outcomes, cancelled
    except Exception as e:
        _rollback_quietly(dbapi)
        error = _wrap_db_error(e, None, None, writer.dialect)
        return [(None, error)] * len(batch), cancelled
    except BaseException:
        _rollback_quietly(dbapi)
        raise


# Apart from `_drain_writes`, which holds the lock: see `_forget_closed_loops`.

def _still_awaited(batch: list[_Queued]) -> list[_Queued]:
    return [item for item in batch if not item.fut.done()]


def _put_back_what_has_not_run(
    queue: _WriteQueue, batch: list[_Queued], outcomes: list[_Outcome],
) -> tuple[list[_Queued], list[_Outcome]]:
    if not any(error is _REQUEUED for _, error in outcomes):
        return batch, outcomes
    done = [error is not _REQUEUED for _, error in outcomes]
    queue.put_back([item for item, ran in zip(batch, done) if not ran])
    return list(itertools.compress(batch, done)), list(itertools.compress(outcomes, done))


async def _drain_writes(queue: _WriteQueue, lock: _WriteLock) -> None:
    """Commit everything queued for one database file, a group at a time.

    A task of its own: a caller cancelled while its write waits must not strand
    those behind it. A write cancelled before its group starts is skipped; after
    that it may still commit.
    """
    file, loop = lock.file, asyncio.get_running_loop()
    batch: list[_Queued] = []
    try:
        while queue.pending:
            if lock.locked() or lock.waiting:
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
                        lock, min(item.deadline for item in batch)
                    )
                except Exception as e:
                    _fail_group(queue, batch, e, loop.time())
                    batch = []
                    continue
                # Again, now that the lock is ours: a caller that gave up during the wait
                # must not be written, and what was queued meanwhile joins the group.
                batch = _still_awaited(batch)
                queue.fill(batch)
                if not batch:
                    _rollback_quietly(dbapi)
                    continue
                outcomes, cancelled = await _commit_group(lock, writer, dbapi, batch)
                batch, outcomes = _put_back_what_has_not_run(queue, batch, outcomes)
                _after_commit(file, writer)
                if writer.shares_fsync:
                    # Committed, not yet durable: the callers hear back after the
                    # fsync, while this loop already commits the next group.
                    _durability_ticket(file, writer).add_done_callback(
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
