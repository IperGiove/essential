"""A file's write lock: the turn among the event loops of the process, and the wait
for the other processes, on the loop.
"""
import asyncio
import collections
import contextlib
import contextvars
import sqlite3
import threading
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
from .state import _migrating
from .threads import _own_thread_to_the_end, _wake, _WriterThread
from .turns import _AGAIN, _WAIT, _Turn

if TYPE_CHECKING:
    from .block import _TransactionConn
    from .files import _File


# ─── event loops take turns too ──────────────────────────────────────────
#
# The writer connection is one per file in the whole process, `_WriteLock` one
# per file and EVENT LOOP: it is an asyncio.Lock. Two loops in two threads (a
# thread running `asyncio.run()` beside the main loop) each took their own and
# wrote on the one connection together: the statements of one ran inside the
# other's transaction, a ROLLBACK undid writes already confirmed, a batch was
# committed in part. So whoever holds a `_WriteLock` holds the file's `_Baton`
# too, one per file in the process. The loops queue for it in order of arrival,
# each asleep on a future of its own until the one before hands it over: no
# polling. With a single loop it is always free, and taking it costs a lock of
# the threading module.


# The write transaction the running code is in: set by `transaction()` for its
# block, and seen by the tasks the block starts, which inherit the context. A
# table used for the first time in there prepares its schema IN that
# transaction (`_ensure_schema_initialized`): with a transaction of its own it
# would wait for the write lock the block holds.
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

    Handed over to the next waiting loop, which takes it when it runs. A loop
    that does not run (stopped between two `run_until_complete()`, or busy)
    kept it: every other loop's writes failed after 30 s with the file free,
    and for good once that loop closed. So the waiting loops look every
    `_BATON_ANSWER`, and take back a baton handed over longer ago than that and
    not yet taken. The slow loop's writer finds it gone when its loop runs, and
    waits again.
    """
    __slots__ = ("_mutex", "_holder", "_waiting", "_handed", "__weakref__")

    def __init__(self) -> None:
        self._mutex = threading.Lock()
        self._holder: object | None = None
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
        entry = None
        try:
            while True:
                with self._mutex:
                    if self._holder is None or self._holder is holder:
                        self._holder, self._handed = holder, None
                        if entry is not None:
                            with contextlib.suppress(ValueError):
                                self._waiting.remove(entry)
                        return
                    if (self._handed is not None
                            and monotonic() - self._handed > _BATON_ANSWER):
                        self._holder = self._handed = None   # not taken: on to the next
                        if entry is not None:
                            with contextlib.suppress(ValueError):
                                self._waiting.remove(entry)
                        self._hand_on()
                        if self._holder is holder or self._holder is None:
                            self._holder, self._handed = holder, None
                            return
                        entry = None
                    if entry is None or entry[2].done():
                        if entry is not None:
                            with contextlib.suppress(ValueError):
                                self._waiting.remove(entry)
                        entry = (holder, loop, loop.create_future())
                        self._waiting.append(entry)
                left = end - loop.time()
                if left <= 0:
                    raise TimeoutError
                await asyncio.wait((entry[2],), timeout=min(left, _BATON_ANSWER))
        except BaseException as e:
            with self._mutex:
                handed = self._holder is holder
                if entry is not None:
                    with contextlib.suppress(ValueError):
                        self._waiting.remove(entry)
            if handed:                  # it came as we gave up: pass it on
                self.give(holder)
            if isinstance(e, TimeoutError):
                raise sa_exc.OperationalError(
                    "waiting for another event loop of this process to write",
                    None, sqlite3.OperationalError("database is locked"),
                ) from None
            raise

    def lend(self, holder: _WriteLock) -> None:
        """`holder` is done with the writer, but its loop may not be running to
        say so: like a baton handed over, whoever waits may take it back."""
        with self._mutex:
            if self._holder is holder:
                self._handed = monotonic()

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
    each one would cost more than the writes. Holding it means holding the
    file's `_Baton` as well, so no other event loop of the process writes.
    """

    def __init__(self, file: _File) -> None:
        super().__init__()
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

    def release(self) -> None:
        self.baton.give(self)
        super().release()
        self._released = monotonic()
        self.settle()

    def settle(self) -> None:
        """End the turn if it is over, or if nobody here is writing or about to.

        Where writes come in series, "about to" includes the next two steps of
        the loop, enough for a task that yields with `sleep(0)`: it would change
        process at each. Not where they come one at a time: the loop may not run
        again for long (a synchronous program between two `run_until_complete()`,
        work on the CPU), and the others paid for it, 84-94 ms a transaction.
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


def _locked_out() -> sa_exc.OperationalError:
    return sa_exc.OperationalError(
        "waiting for the file's write lock", None,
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
    """Run `attempt()` until SQLite stops answering "busy", pausing ON THE LOOP.

    The pauses are SQLite's own schedule (`_BUSY_DELAYS`). Gives up with
    SQLite's "database is locked" once `deadline` (loop time) has passed —
    however many attempts that took. With `in_thread`, each attempt runs in a
    thread of its own, for one that can wait for the disk.
    """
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
    """`BEGIN IMMEDIATE` on the writer, waiting for the lock ON THE LOOP.

    The writer runs with `busy_timeout=0`, so a lock held by another process
    fails at once instead of freezing the loop for up to 30 s. The wait happens
    here, 30 s in total: for this process's turn (`_Turn`), and, if the file is
    locked by somebody who does not take turns, in pauses as SQLite's.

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
            # The next in line may have begun in the gap between our COMMIT and
            # the end of our turn, and moved to a newer generation. Looked for
            # only once, it was not there yet: this process then met the others
            # at BEGIN, up to 30 s and "database is locked" (before 0.32.1).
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

    The `connect` listener runs `PRAGMA journal_mode=WAL` on every connection.
    On a file already in WAL that only reads the header. On a file NOT yet in
    WAL — a new file — it rewrites the header, so it needs the write lock, and
    it asks for it while already holding a read lock: the one case where
    SQLite answers "database is locked" at once, without waiting, busy_timeout
    or not (see `_listen_on_writer`). So when several processes created the same
    file together, all but the first could fail on open — measured: 15-26 of
    360 opens, with 6 processes starting at once.

    Here the switch is retried on the loop, like any wait for the write lock,
    within `_WRITE_LOCK_TIMEOUT`. Best effort: any other error, or a lock
    still busy at the deadline, is left for the engine's own connection to
    raise, as it always did.

    The file is only ever opened THROUGH SQLite, even to look at its header.
    POSIX drops every lock a process holds on a file when the process closes
    ANY descriptor of it, and only SQLite knows to postpone that close. A plain
    `open()` here (0.19.0 and 0.20.0) took away the locks of connections this
    process already had on the file; the next process to close the database
    then believed it was the last one and deleted the -wal still in use, with
    every later commit in it.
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
        # In a thread: switching a new file to WAL is a small transaction of
        # the rollback journal, three fsyncs and the directory's, which held
        # the loop 0.3 s with a 100 ms fsync; a CI runner's disk froze it
        # 0.5 s.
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

    Resolves the writer through `_get_engines` on every call, not through an
    instance's cached pair, so a writer disposed by another AsyncDB's
    `close()` is replaced instead of reused. Errors are SQLAlchemy's.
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
