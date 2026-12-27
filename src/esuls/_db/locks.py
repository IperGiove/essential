"""A file's write lock in an event loop, and the wait for the other writers, on the loop.
"""
import asyncio
import contextlib
import contextvars
import sqlite3
from collections.abc import Callable
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal

import sqlalchemy.exc as sa_exc

from .connections import (
    _BUSY_DELAYS,
    _WRITE_LOCK_TIMEOUT,
    _begin,
    _rollback_quietly,
    _Writer,
    _writer_of,
    _WriterConnection,
)
from .errors import _in_transaction, _is_sqlite_busy, _is_stale_connection, _wrap_db_error
from .fsync import _timed_fsync
from .state import _forget_closed_loops, _migrating, _sqlite_here, _this_loop
from .threads import _ends_within, _Guard, _own_thread_to_the_end, _WriterThread
from .turns import _AGAIN, _WAIT, _Turn

if TYPE_CHECKING:
    from .block import _TransactionConn
    from .files import _File, _InLoop
    from .writes import _Group


# The write transaction the running code is in, seen by the tasks it starts too. A
# table first used in there prepares its schema IN that transaction
# (`_ensure_schema_initialized`): in one of its own it would wait for the write lock
# the block holds.
_open_transaction: contextvars.ContextVar[_TransactionConn | None] = (
    contextvars.ContextVar("esuls_open_transaction", default=None)
)


def _transaction_here(path: str) -> _TransactionConn | None:
    """The open write transaction on `path` the running code is part of, if any."""
    tx = _open_transaction.get()
    if (
        tx is not None and not tx.done and tx.path == path
        and tx.loop is asyncio.get_running_loop()
    ):
        return tx
    return None


# A write that asks for the lock this soon after the last one gave it back is
# one of a series; and after this many that did not, there are no series.
_IN_A_ROW = 0.001
_SERIES = 3


class _WriteLock(asyncio.Lock):
    """The write lock of one file in one event loop, with what it guards: the loop's
    writer connection, the thread that works on it, and the turn among the writers.

    Two event loops are to each other what two processes are: each has a connection, a
    transaction and a place in the queue of its own, and they meet in SQLite.

    asyncio's lock gives itself in the order in which it is asked for, and that is the
    order of the loop's writes: a write asks for it with no `await` before.

    The turn is taken by `_begin_immediate`, under this lock, and outlives it while more
    writes are ready here: handing the file to another writer after each one would cost
    more than the writes.
    """

    def __init__(self, file: _File, here: _InLoop) -> None:
        super().__init__()
        self.loop = asyncio.get_running_loop()
        self.file = file
        # Kept with it: whoever has only the lock, between two attempts of a write, must
        # find it again and not a second one (`_Loop.forgotten`).
        self.here = here
        self.turn = _Turn(file)
        self.waiting = 0
        # Of the last to ask for the lock, if it is one that others can still join.
        self.last: _Group | None = None
        self._lingering = False
        self._idle_steps = 0
        self._released = 0.0
        self._series = _SERIES          # > 0: writes have been coming in series
        self.thread = _WriterThread()
        self._writer: _Writer | None = None
        # Whoever has the lock waits for the file, to BEGIN: nobody uses the connection.
        self.waits = False
        # Held by the loop while it uses a connection without the lock, to read or for a
        # point write, and by whoever closes them from another thread: the `close()` of
        # another loop, while this one goes on or is stopped. A connection closed in the
        # middle of a statement crashes the process. Reentrant: `settle()` is called
        # under it.
        self.mutex = _Guard()

    @property
    def connected(self) -> bool:
        return self._writer is not None

    def writer(self) -> _Writer:
        """The loop's connection for writing, opened if need be. For whoever is to begin a
        transaction: holding the lock, or `mutex` while nobody does."""
        with self.mutex:
            # A job that nobody waits for any more, after some Ctrl-C (`wait_for_thread`):
            # with two threads on a connection one reads the error of the other, and a BEGIN
            # that had failed passed for good.
            self.thread.wait()
            self.waits = False          # a Ctrl-C may have left it
            if self._writer is None or self._writer.opened.shut:
                self._let_go()
                _this_loop().files[self.file] = self.here      # for `close()` to find
                self._writer = _writer_of(self.file)
                self._writer.dbapi.thread = self.thread
            writer = self._writer
            if writer.opened.holed is not None:
                writer.stop_own_checkpoints()
            return writer

    def _let_go(self) -> None:
        self.turn.drop()
        self.turn.end()
        self.turn.close()
        writer, self._writer = self._writer, None
        if writer is not None:
            writer.close()

    def close(self) -> None:
        """Let go of the file; the next write opens it again. Under the lock, or once
        the loop has ended."""
        with self.mutex:
            self.thread.stop()          # idle: its jobs run under the lock
            self._let_go()

    def let_go_if_shut(self) -> _Writer | None:
        """From any thread, after another loop has closed the file. Whoever is writing
        does it at the end (`release`). Not a loop that has stopped as it waited for its
        turn, perhaps for a checkpoint nobody asked for: it may never run again, and if it
        does it opens the file anew (`_open_write`).

        An idle connection is for the caller to close, without `mutex`: the last one closed
        moves the WAL into the file, and the loop would wait for it."""
        with self.mutex:
            writer = self._writer
            if not self.locked():
                if writer is None:
                    self._let_go()      # what is left of the turn
                elif writer.opened.shut:
                    self._writer = None
                    self.close()
                    return writer
            elif (self.waits and not self.loop.is_running() and writer is not None
                    and writer.opened.shut and not _in_transaction(writer.dbapi)):
                # The turn is the loop's, which may be starting just now. So may its BEGIN on
                # this very connection, under the mutex: closed without it, a crash.
                self._writer = None
                writer.close()
            return None

    def hand_over(self) -> None:
        """From the thread of a checkpoint, when it is over: the connection goes to
        whoever writes next, or is closed if the file is. The task that has the lock, and
        waits for this thread, gives it back when its loop runs again, which may be never:
        `close()` in another loop would wait for it."""
        # The turn may be coming just now, on the loop (`_Turn._arrived`). Not for ever: see
        # `free_mutex`.
        ours = self.mutex.within(1)
        writer, self._writer = self._writer, None
        try:                            # the turn, first: `close()` waits for the writer
            self._let_go()
        finally:
            if ours:
                self.mutex.release()
            if writer is not None and not writer.leave_to_the_next():
                writer.close()

    def free_mutex(self) -> None:
        """Of a loop that has ended: a Ctrl-C may have left it held (`close_if_shut` of
        `_InLoop`), and nobody but who closes the connections takes it any more."""
        if self.mutex.within(1):
            self.mutex.release()
        else:
            self.mutex = _Guard()

    def leave_to_the_next(self) -> None:
        """The loop has ended, or is about to, with nobody writing."""
        with self.mutex:
            self.thread.stop()
            if self._writer is not None and self._writer.leave_to_the_next():
                self._writer = None
            self._let_go()

    async def acquire(self, group: _Group | None = None) -> Literal[True]:
        """`group`: the point writes it is for, which those called next join."""
        self.last = group
        if self.locked() or monotonic() - self._released < _IN_A_ROW:
            self._series = _SERIES
        elif self._series:
            self._series -= 1
        self.waiting += 1
        try:
            return await super().acquire()
        finally:
            self.waiting -= 1
            self.settle()               # cancelled: it may have been the last one

    async def acquire_from_block(self) -> None:
        """`acquire()`, not waiting for ever inside a `transaction()` on another file:
        whoever has this one may be waiting for that."""
        tx = _open_transaction.get()
        if tx is None or tx.done or not self.locked():
            await self.acquire()
        else:
            try:
                async with asyncio.timeout(_WRITE_LOCK_TIMEOUT):
                    await self.acquire()
            except TimeoutError:
                raise _locked_out(f", inside a transaction() on {tx.path}") from None

    def release(self) -> None:
        if self.loop.is_closed():
            return                      # a task destroyed after it: see `_InLoop.end`
        super().release()
        self._released = monotonic()
        writer = self.let_go_if_shut()
        if writer is not None:
            writer.close()              # another loop has closed the file, and waits
        self.settle()

    def settle(self) -> None:
        """End the turn if it is over, or if nobody here is writing or about to.

        In a series of writes "about to" includes the next two steps of the loop,
        enough for a task that yields with `sleep(0)`. Not where writes come one at
        a time: the loop may not run again for long, and the others would wait.
        """
        with self.mutex:
            if self.locked() or self.loop.is_closed():
                return
            if not self.turn.held:
                if (self.turn.place is not None
                        and not (self.waiting or self._series)):
                    # Written without the turn (`got_past`), or given up. The place
                    # is for nobody, and the turn would come to a loop that may
                    # not be running.
                    self.turn.drop()
            elif self.turn.expired():
                self.turn.end()
            elif not self.waiting:
                if not self._series:
                    self.turn.end()
                    return
                self._idle_steps = 0
                if not self._lingering:
                    self._lingering = True
                    self.loop.call_soon(self._linger)

    def _linger(self) -> None:
        with self.mutex:
            self._lingering = False
            if self.locked() or self.waiting:
                return                  # their `release()` settles it
            self._idle_steps += 1
            if self._idle_steps < 2:
                self._lingering = True
                self.loop.call_soon(self._linger)
            else:
                self.turn.end()


def _locked_out(where: str = "") -> sa_exc.OperationalError:
    return sa_exc.OperationalError(
        f"waiting for the file's write lock{where}", None,
        sqlite3.OperationalError("database is locked"),
    )


def _inside_its_own_transaction(file: _File) -> bool:
    """Whether the running code is part of a write transaction on the file."""
    return (file.here().owner is asyncio.current_task()
            or _migrating.get() == file.path or _transaction_here(file.path) is not None)


def _refuse_to_wait_for_itself(file: _File, what: str) -> None:
    """A write that takes the lock, from inside this task's own `transaction()`
    on the file, would wait for the block it is part of: forever, with the file
    locked for every other process too."""
    if _inside_its_own_transaction(file):
        # A task the block started counts as the block: `gather(db.save(a),
        # db.save(b))` in there waited forever.
        raise RuntimeError(
            f"{what} without conn= inside a write transaction() on {file.path}, or a "
            f"task it started, would wait for that transaction to end, i.e. "
            f"forever if the block waits for it: pass conn=conn to write inside it"
        )


async def _retry_while_busy(
    attempt: Callable[[], Any], deadline: float, *, in_thread: bool = False,
) -> Any:
    """Run `attempt()` until SQLite stops answering "busy", pausing on the loop
    as SQLite would (`_BUSY_DELAYS`), up to `deadline` (loop time). With
    `in_thread`, for an attempt that can wait for the disk, each in a thread."""
    loop = asyncio.get_running_loop()
    step = 0
    while True:
        try:
            if in_thread:
                return await _own_thread_to_the_end(attempt)
            return attempt()
        except sqlite3.OperationalError as e:
            if not _is_sqlite_busy(e):
                raise
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise
            pause = _BUSY_DELAYS[min(step, len(_BUSY_DELAYS) - 1)]
            await asyncio.sleep(min(pause, remaining))
            step += 1


async def _begin_immediate(
    lock: _WriteLock, dbapi: sqlite3.Connection, deadline: float,
) -> None:
    """`BEGIN IMMEDIATE` on the writer, waiting for the lock on the loop.

    It waits for this loop's turn (`_Turn`) and, if the file is locked by
    somebody who does not take turns, in pauses.

    The caller holds the lock, whose release ends the turn.
    """
    lock.waits = True
    try:
        await _begin_in_turn(lock, dbapi, deadline)
    finally:
        lock.waits = False


async def _begin_in_turn(lock: _WriteLock, dbapi: sqlite3.Connection, deadline: float) -> None:
    loop = asyncio.get_running_loop()
    turn = lock.turn
    step = 0
    while True:
        while not turn.take():
            if not await turn.queue(lock, deadline):
                break                   # it cannot queue: meet the others at BEGIN
            if turn.held:
                break
            _forget_closed_loops()      # one may have the turn, and the file
            what = turn.look(loop.time() >= deadline)
            if what is _WAIT or what is _AGAIN:
                continue
            try:
                with lock.mutex:        # `let_go_if_shut`
                    _begin(dbapi)
            except sqlite3.OperationalError as e:
                if not _is_sqlite_busy(e) or loop.time() >= deadline:
                    raise
                turn.passed = 0
                continue                # whoever holds the turn is writing
            turn.got_past(what)
            return
        try:
            with lock.mutex:
                _begin(dbapi)
            return
        except sqlite3.OperationalError as e:
            if not _is_sqlite_busy(e):
                raise
            # The next in line may have begun between our COMMIT and the end of our
            # turn, and moved to a newer generation: looked for at every attempt.
            if turn.newer():
                continue
            left = deadline - loop.time()
            if left <= 0:
                raise
        # Somebody who does not take turns, or not there yet.
        _forget_closed_loops()
        await asyncio.sleep(min(_BUSY_DELAYS[min(step, len(_BUSY_DELAYS) - 1)], left))
        step += 1


async def _ensure_wal(file: _File) -> None:
    """Put the file in WAL mode before the first connection opens it.

    On a file not yet in WAL, `PRAGMA journal_mode=WAL` asks for the write lock
    while holding a read lock, and SQLite then answers "database is locked"
    without waiting: of several processes creating a file together, all but one
    could fail. Here the switch is tried again, on the loop. Any other error is
    left for the engine's own connection to raise.

    The file is opened only THROUGH SQLite, even to look at its header. Closing
    any descriptor of it drops all the POSIX locks the process has on it: another
    process then believes it is the last one, and deletes the -wal still in use.
    """
    opened = file.opened
    if opened.in_wal:               # once from the first use to `close()`
        return

    def _switch() -> None:
        # Opened and closed in the thread: a Ctrl-C ends the wait for it, and closed on the
        # loop, under the thread that uses it, the connection crashed the process.
        probe = sqlite3.connect(file.path, timeout=0, isolation_level=None)
        with contextlib.closing(probe):
            # Closing the last connection to a file checkpoints its WAL: after a crash
            # that can be a large one, and nobody has asked for it.
            probe.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
            probe.execute("PRAGMA journal_mode=WAL").fetchone()

    def _try() -> None:
        try:
            _switch()                   # what it raises, it raises again below
        finally:
            _sqlite_here.answers = True             # however late
    if not (_sqlite_here.answers or _sqlite_here.given_up):
        _sqlite_here.given_up = not await _ends_within(_try, _WRITE_LOCK_TIMEOUT)
    if not _sqlite_here.answers:
        raise RuntimeError(
            f"{file.path} cannot be opened: SQLite does not answer in this process, forked "
            f"while another thread was using it. Fork with no thread at work on a "
            f"database, or start processes with 'spawn'")
    deadline = asyncio.get_running_loop().time() + _WRITE_LOCK_TIMEOUT
    try:
        # In a thread: a new file's switch to WAL takes four fsyncs.
        await _retry_while_busy(
            lambda: _timed_fsync(file, _switch), deadline, in_thread=True)
    except sqlite3.Error:
        return
    opened.in_wal = True


async def _open_write(
    lock: _WriteLock, deadline: float,
) -> tuple[_Writer, _WriterConnection]:
    """Take SQLite's write lock: this loop's writer, with its transaction open. The
    caller holds `lock`. Errors are SQLAlchemy's."""
    broken = 0
    while True:
        writer = lock.writer()
        try:
            await _begin_immediate(lock, writer.dbapi, deadline)
            return writer, writer.dbapi
        except sqlite3.Error as e:
            if isinstance(e, sqlite3.ProgrammingError) and _is_stale_connection(e):
                # Closed with its file as it waited (`let_go_if_shut`), or by itself: that
                # does not go on for ever.
                broken += not writer.opened.shut
                if broken < 3:
                    lock.close()
                    continue
            raise _wrap_db_error(e, "BEGIN IMMEDIATE", None, writer.dialect) from e


class _TransactionToTakeOver:
    """`_open_write`, for a transaction that SQLAlchemy's `begin()` then finds open.
    Rolled back at the end if nothing took it over, or if its COMMIT was refused.

    A class, as all that is entered around a write: `loop.shutdown_asyncgens()` closes a
    generator under the task that is inside it, and rolled a batch back while a thread was
    writing it; the rows after that were committed one by one.
    """
    def __init__(self, lock: _WriteLock, deadline: float) -> None:
        self.lock, self.deadline = lock, deadline

    async def __aenter__(self) -> tuple[_Writer, _WriterConnection]:
        writer, self.dbapi = await _open_write(self.lock, self.deadline)
        self.dbapi.begun = True
        return writer, self.dbapi

    async def __aexit__(self, *_: object) -> None:
        self.dbapi.begun = False
        if _in_transaction(self.dbapi):
            _rollback_quietly(self.dbapi)
