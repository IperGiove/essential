"""A file's write lock: the turn among the event loops of the process, and the wait
for the other processes, on the loop.
"""
import asyncio
import collections
import contextlib
import contextvars
import sqlite3
import threading
import weakref
from collections.abc import AsyncIterator, Callable
from time import monotonic
from typing import TYPE_CHECKING, Any, Literal

import sqlalchemy.exc as sa_exc

from .connections import (
    _BUSY_DELAYS,
    _WRITE_LOCK_TIMEOUT,
    _begin,
    _get_engines,
    _rollback_quietly,
    _Writer,
    _WriterConnection,
)
from .errors import _in_transaction, _is_sqlite_busy, _is_stale_connection, _wrap_db_error
from .fsync import _timed_fsync
from .state import _forget_loop, _migrating
from .threads import _in_own_thread, _own_thread_to_the_end, _wake, _WriterThread
from .turns import _AGAIN, _WAIT, _Turn

if TYPE_CHECKING:
    from .block import _TransactionConn
    from .files import _File


# ─── event loops take turns too ──────────────────────────────────────────
#
# The writer connection is one per file in the process; `_WriteLock` is an
# asyncio.Lock, one per file and EVENT LOOP. Two loops in two threads would write
# on the one connection together, one's ROLLBACK undoing the other's writes. So
# who holds a `_WriteLock` holds the file's `_Baton` too, one in the process. The
# loops queue for it, each asleep on a future of its own.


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


# How long a loop handed the baton has to take it, before it passes on.
_BATON_ANSWER = 0.1


class _Baton:
    """Which `_WriteLock`, and so which event loop, may write to a file.

    Handed over to the next waiting loop, which takes it when it runs. One that
    does not run (stopped between two `run_until_complete()`, or busy) would keep
    it from all the others: they look every `_BATON_ANSWER`, and take back a baton
    handed over longer ago than that and not taken.
    """
    __slots__ = ("_mutex", "_holder", "_waiting", "_handed", "__weakref__")

    def __init__(self) -> None:
        # Reentrant: under it the garbage collector may destroy a task left waiting in a
        # closed loop, whose clean-up comes here (`take`, `give`) in the same thread.
        self._mutex = threading.RLock()
        self._holder: _WriteLock | None = None
        self._waiting: collections.deque = collections.deque()
        # When the holder was handed the baton, until it takes it.
        self._handed: float | None = None

    def try_take(self, holder: _WriteLock) -> bool:
        with self._mutex:
            if self._holder is None:
                self._holder = holder
                self._handed = None
                return True
            return False

    async def take(self, holder: _WriteLock, timeout: float) -> None:
        """Wait for it, at most `timeout`; then "database is locked", as when
        another process keeps the file."""
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        place = None                    # ours in `_waiting`
        try:
            while True:
                with self._mutex:
                    if self._ignored() and self._holder is not holder:
                        self._leave(place)
                        place = None
                        self._holder = self._handed = None
                        self._hand_on()
                    if self._holder is None or self._holder is holder:
                        self._leave(place)
                        self._holder, self._handed = holder, None
                        return
                    if place is None or place[2].done():
                        self._leave(place)
                        place = (holder, loop, loop.create_future())
                        self._waiting.append(place)
                    left_by = self._holder.loop
                if left_by.is_closed():
                    # Closed in the middle of a write: nobody else would end it, if no
                    # loop starts (`_this_loop`).
                    _in_own_thread(_forget_loop, weakref.ref(left_by))
                left = end - loop.time()
                if left <= 0:
                    raise sa_exc.OperationalError(
                        "waiting for another event loop of this process to write",
                        None, sqlite3.OperationalError("database is locked"),
                    )
                await asyncio.wait((place[2],), timeout=min(left, _BATON_ANSWER))
        except BaseException:
            with self._mutex:
                self._leave(place)
            self.give(holder)           # if it came as we gave up: pass it on
            raise

    def _ignored(self) -> bool:
        """Handed over, and not taken since."""
        handed = self._handed
        return handed is not None and monotonic() - handed > _BATON_ANSWER

    def _leave(self, place: tuple[Any, ...] | None) -> None:
        if place in self._waiting:      # not once handed the baton
            self._waiting.remove(place)

    def lend(self, holder: _WriteLock) -> None:
        """`holder` is done with the writer, but its loop may not be running to
        say so: like a baton handed over, whoever waits may take it back."""
        with self._mutex:
            if self._holder is holder:
                self._handed = monotonic()

    def in_use_by(self, holder: _WriteLock) -> bool:
        """Whether `holder` has it, and is not done with the writer."""
        with self._mutex:
            return self._holder is holder and self._handed is None

    def taken_by_another(self, holder: _WriteLock) -> bool:
        return self._holder is not None and self._holder is not holder

    def give(self, holder: _WriteLock) -> None:
        with self._mutex:
            if self._holder is not holder:
                return
            self._holder = self._handed = None
            self._hand_on()

    def _hand_on(self) -> None:
        """To the first waiting loop still open; under `_mutex`."""
        while self._waiting:
            nxt, loop, fut = self._waiting.popleft()
            if loop.is_closed():
                continue
            try:
                loop.call_soon_threadsafe(_wake, fut)
            except RuntimeError:        # closed meanwhile
                continue
            self._holder, self._handed = nxt, monotonic()
            return


# A write that asks for the lock this soon after the last one gave it back is
# one of a series; and after this many that did not, there are no series.
_IN_A_ROW = 0.001
_SERIES = 3


class _WriteLock(asyncio.Lock):
    """The write lock of one file in one event loop, and its turn among processes.

    The turn is taken by `_begin_immediate`, under this lock, and outlives it
    while more writes are ready here: handing the file to another process after
    each one would cost more than the writes.
    """

    def __init__(self, file: _File) -> None:
        super().__init__()
        self.loop = asyncio.get_running_loop()
        self.file = file
        self.turn = _Turn(file)
        self.baton = file.baton
        self.waiting = 0
        self._lingering = False
        self._idle_steps = 0
        self._released = 0.0
        self._series = _SERIES          # > 0: writes have been coming in series
        self.pending: collections.deque = collections.deque()     # `_WriteQueue`'s
        self.thread = _WriterThread()

    async def acquire(self) -> Literal[True]:
        if self.locked() or monotonic() - self._released < _IN_A_ROW:
            self._series = _SERIES
        elif self._series:
            self._series -= 1
        self.waiting += 1
        try:
            await super().acquire()
        finally:
            self.waiting -= 1
            self.settle()               # cancelled: it may have been the last one
        if not self.baton.try_take(self):
            # Another loop writes. Its process may need the turn this loop
            # still holds from its last write.
            self.turn.end()
            try:
                await self.baton.take(self, _WRITE_LOCK_TIMEOUT)
            except BaseException:
                super().release()
                self.settle()
                raise
        return True

    async def acquire_from_block(self) -> None:
        """`acquire()`, not waiting for ever inside a `transaction()` on another file:
        whoever has this one may be waiting for that."""
        tx = _open_transaction.get()
        if tx is None or tx.done or not self.locked():
            await self.acquire()
            return
        try:
            async with asyncio.timeout(_WRITE_LOCK_TIMEOUT):
                await self.acquire()
        except TimeoutError:
            raise _locked_out(f", inside a transaction() on {tx.path}") from None

    def release(self) -> None:
        self.baton.give(self)
        super().release()
        self._released = monotonic()
        self.settle()

    def settle(self) -> None:
        """End the turn if it is over, or if nobody here is writing or about to.

        In a series of writes "about to" includes the next two steps of the loop,
        enough for a task that yields with `sleep(0)`. Not where writes come one at
        a time: the loop may not run again for long, and the others would wait.
        """
        if self.locked():
            return
        if not self.turn.held:
            if (self.turn.place is not None
                    and not (self.waiting or self.pending or self._series)):
                # Written without the turn (`got_past`), or given up. The place
                # is for nobody, and the turn would come to a loop that may
                # not be running.
                self.turn.drop()
            return
        if self.turn.expired():
            self.turn.end()
        elif not (self.waiting or self.pending):
            if not self._series:
                self.turn.end()
                return
            self._idle_steps = 0
            if not self._lingering:
                self._lingering = True
                asyncio.get_running_loop().call_soon(self._linger)

    def _linger(self) -> None:
        self._lingering = False
        if self.locked() or self.waiting or self.pending:
            return                      # their `release()` settles it
        self._idle_steps += 1
        if self._idle_steps < 2:
            self._lingering = True
            asyncio.get_running_loop().call_soon(self._linger)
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
    file: _File, writer: _Writer, dbapi: sqlite3.Connection, deadline: float,
) -> None:
    """`BEGIN IMMEDIATE` on the writer, waiting for the lock on the loop.

    It waits for this process's turn (`_Turn`) and, if the file is locked by
    somebody who does not take turns, in pauses.

    The caller holds the file's `_WriteLock`, whose release ends the turn.
    """
    loop = asyncio.get_running_loop()
    lock = file.here().lock
    turn = lock.turn
    step = 0
    while True:
        while not turn.take(writer):
            if not await turn.queue(lock, deadline):
                break                   # it cannot queue: meet the others at BEGIN
            if turn.held:
                break
            what = turn.look(loop.time() >= deadline)
            if what is _WAIT or what is _AGAIN:
                continue
            try:
                _begin(dbapi)
            except sqlite3.OperationalError as e:
                if not _is_sqlite_busy(e) or loop.time() >= deadline:
                    raise
                turn.passed = 0
                continue                # whoever holds the turn is writing
            turn.got_past(what)
            return
        try:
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
        await asyncio.sleep(min(_BUSY_DELAYS[min(step, len(_BUSY_DELAYS) - 1)], left))
        step += 1


async def _ensure_wal(file: _File) -> None:
    """Put the file in WAL mode before the engines' first connection opens it.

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
    deadline = asyncio.get_running_loop().time() + _WRITE_LOCK_TIMEOUT
    try:
        probe = sqlite3.connect(
            file.path, timeout=0, isolation_level=None, check_same_thread=False,
        )
    except sqlite3.Error:
        return
    try:
        # Closing the last connection to a file checkpoints its WAL: after a
        # crash that can be a large one, and this runs on the loop.
        probe.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
        # In a thread: a new file's switch to WAL takes four fsyncs.
        await _retry_while_busy(
            lambda: _timed_fsync(file, lambda: probe.execute("PRAGMA journal_mode=WAL").fetchone()),
            deadline, in_thread=True,
        )
    except sqlite3.Error:
        return
    finally:
        probe.close()
    opened.in_wal = True


async def _open_write(file: _File, deadline: float) -> tuple[_Writer, _WriterConnection]:
    """Take the file's write lock: the current writer, with its transaction open.

    The writer is asked of `_get_engines` at every call: another AsyncDB's
    `close()` may have disposed the one known. Errors are SQLAlchemy's.
    """
    for attempt in range(3):
        writer, _ = _get_engines(file)
        dbapi = writer.dbapi()
        try:
            await _begin_immediate(file, writer, dbapi, deadline)
            return writer, dbapi
        except sqlite3.Error as e:
            if (
                attempt < 2
                and isinstance(e, sqlite3.ProgrammingError)
                and _is_stale_connection(e)
            ):
                writer.forget_dbapi()
                continue
            raise _wrap_db_error(e, "BEGIN IMMEDIATE", None, writer.dialect) from e
    raise AssertionError("unreachable")  # pragma: no cover


@contextlib.asynccontextmanager
async def _transaction_to_take_over(
    file: _File, deadline: float,
) -> AsyncIterator[tuple[_Writer, _WriterConnection]]:
    """`_open_write`, for a transaction that SQLAlchemy's `begin()` then finds open.
    Rolled back at the end if nothing took it over, or if its COMMIT was refused."""
    writer, dbapi = await _open_write(file, deadline)
    dbapi.begun = True
    try:
        yield writer, dbapi
    finally:
        dbapi.begun = False
        if _in_transaction(dbapi):
            _rollback_quietly(dbapi)
