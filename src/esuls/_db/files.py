"""What the process keeps of each database file.

Every `AsyncDB`, event loop and thread of the process that uses a file meets at one
object: its `_File`. A connection that writes belongs to one event loop (`_WriteLock`).
"""
import asyncio
import contextlib
import math
import sqlite3
import threading
import weakref
from time import monotonic
from typing import TYPE_CHECKING, NamedTuple

from loguru import logger
from sqlalchemy import MetaData
from sqlalchemy.engine import Connection, Engine

from .checkpoints import _WalSync
from .connections import _WRITE_LOCK_TIMEOUT
from .fsync import _FsyncRounds, _WalFd
from .locks import _WriteLock
from .state import _db_state_guard, _forget_closed_loops, _loops, _this_loop
from .threads import _Guard, _start_thread, _wait_for_threads_of

if TYPE_CHECKING:
    from .connections import _EngineDisposalMarker, _Writer
    from .moves import _Moves
    from .old_json import _Look
    from .turns import _Place


class _Opened:
    """What is true of a file from its first use to the `close()` that lets it go.

    Replaced as a whole then (`_File.shut`): there is nothing to remember to
    clear, and a thread at its last steps writes where nobody reads any more.
    """
    __slots__ = (
        "path", "shut", "reader", "marker", "synchronous", "writers", "fewer_writers",
        "spare",
        "ready", "in_wal", "moves",
        "dates_checked", "dates_looks", "dates_tasks",
        "wal_fd", "wal_sync", "flushing", "disk_fast", "off_loop_until",
        "not_looked_at", "checkpointed", "holed", "mend_after",
        "mend_pause", "emptied", "disposed",
    )

    def __init__(self, path: str) -> None:
        self.path = path
        self.shut = False
        # The readers' engine (`_open_reader`): None until the file is opened. And the
        # PRAGMA synchronous it was opened with.
        self.reader: Engine | None = None
        self.marker: _EngineDisposalMarker | None = None
        self.synchronous = "NORMAL"
        # The writers open, one per event loop that writes; and of those the ones an
        # ended loop has left, for the next that needs one: opening it costs as much
        # as `asyncio.run(db.save(x))` does.
        self.writers: set[_Writer] = set()
        self.fewer_writers = threading.Condition(_db_state_guard)
        self.spare: list[_Writer] = []
        # The `AsyncDB._db_key` whose table has been made and checked.
        self.ready: set[tuple] = set()
        self.in_wal = False             # seen in WAL mode (`_ensure_wal`)
        # By table, in lower case: what else a write to it moves (`_moves`).
        self.moves: dict[str, _Moves] = {}
        # Tables whose dates have been looked at, and rewritten if need be; those
        # being looked at, and the tasks that wait for it and rewrite
        # (`AsyncDB._check_dates_once`).
        self.dates_checked: set[str] = set()
        self.dates_looks: dict[str, _Look] = {}
        self.dates_tasks: dict[str, weakref.ref] = {}
        self.wal_fd = _WalFd()
        self.wal_sync = _WalSync()
        # Since when a thread is fsyncing the WAL (monotonic), if one is.
        self.flushing: float | None = None
        # Whether the last fsync of the WAL took less than `_SLOW_DISK`. Until one
        # has, the COMMITs made during an fsync run in the thread.
        self.disk_fast = False
        # The COMMITs run in the writer thread until this time (monotonic).
        self.off_loop_until = 0.0
        # Rows written since the last look at the WAL (`_LOOK_EVERY`): the next commit
        # looks, if infinite.
        self.not_looked_at = math.inf
        # (salts, pages) of the WAL at the end of the last checkpoint.
        self.checkpointed: tuple[bytes | None, int] = (None, 0)
        # The error of an fsync of the WAL, until it has been written again (`_mend_wal`):
        # no checkpoint before.
        self.holed: BaseException | None = None
        # The disk refused that too: when to try again (monotonic), and how long a pause.
        self.mend_after = self.mend_pause = 0.0
        # `close()` has moved the whole WAL into the file, and synced it.
        self.emptied = False
        # `close()` is done with it, one way or the other.
        self.disposed = threading.Event()


class _InLoop:
    """What one event loop keeps of a file: asyncio's locks, tasks and futures
    belong to a loop, and so does the connection its short reads share."""
    __slots__ = ("lock", "owner", "init_lock", "init_owner", "read_conn",
                 "fsyncs", "checkpoint", "__weakref__")

    def __init__(self, file: _File) -> None:
        self.lock = _WriteLock(file, self)
        # The task inside a `transaction()`, making a table, or writing a group: it has the
        # lock. Asyncio does not keep a task by itself, and nobody awaits that of a group:
        # were its loop closed, what is left of it would be destroyed before `_end_halfway`.
        self.owner: asyncio.Task | None = None
        # Held, before the write lock, to make a table (`_ensure_schema_initialized`).
        self.init_lock = asyncio.Lock()
        self.init_owner: asyncio.Task | None = None
        self.read_conn: Connection | None = None     # `AsyncDB._loop_read_conn`
        self.fsyncs = _FsyncRounds()
        self.checkpoint: asyncio.Task | None = None

    def in_use(self) -> bool:
        return (self.lock.locked() or self.lock.waiting > 0 or self.init_lock.locked()
                or self.fsyncs.task is not None)

    def holds_nothing(self) -> bool:
        """Whether the loop can forget it: what it keeps open, only this one closes."""
        return not self.connected() and not self.in_use()

    def connected(self) -> bool:
        return self.lock.connected or self.read_conn is not None

    def drop_read_conn(self) -> None:
        with self.lock.mutex:
            conn, self.read_conn = self.read_conn, None
            if conn is not None:
                with contextlib.suppress(Exception):
                    if conn.engine is not self.lock.file.opened.reader:
                        conn.invalidate()       # not back to a pool nobody will empty
                    conn.close()

    def drop_read_conn_if_shut(self) -> None:
        conn = self.read_conn
        if conn is not None and conn.engine is not self.lock.file.opened.reader:
            self.drop_read_conn()

    def close_if_shut(self) -> bool:
        """From any thread, after another loop has closed the file. False: the loop is
        using a connection. One that has stopped is not: a Ctrl-C came just as it took
        the mutex, before the `with` that gives it back, and it is held for good."""
        mutex = self.lock.mutex         # `free_mutex` may change it
        if not mutex.within(0.1):
            return not self.lock.loop.is_running()
        try:
            self.drop_read_conn_if_shut()
            writer = self.lock.let_go_if_shut()
        finally:
            mutex.release()
        if writer is not None:
            writer.close()
        return True

    def end(self) -> None:
        """The loop has ended, or is about to with nobody using this."""
        self.lock.free_mutex()
        self.fsyncs.thread.stop(wait=self.fsyncs.task is None)      # not for the disk
        if self.lock.locked():
            # A thread may still be at it, and is waited for in another: this one may be
            # an event loop's.
            _start_thread(self._end_halfway)
        else:
            self.drop_read_conn()
            self.lock.leave_to_the_next()

    def _end_halfway(self) -> None:
        """Until the connection is closed `self` refers to the task that was writing
        (`owner`): the garbage collector would destroy it, and its clean-up roll back under
        the thread."""
        _wait_for_threads_of(self.lock.loop)
        self.drop_read_conn()
        self.lock.close()


class _HotRead(NamedTuple):
    """The connection of a loop's short reads, as an `AsyncDB` keeps it at hand."""
    loop: weakref.ref[asyncio.AbstractEventLoop]    # weak: an ended loop must go
    mutex: _Guard
    conn: Connection
    dbapi: sqlite3.Connection


class _File:
    """One database file, for as long as something in the process refers to it: an
    `AsyncDB`, open or closed, or the write lock of an event loop.
    """
    __slots__ = ("path", "opened", "users", "metadata", "owners", "fsync_failed",
                 "generation", "given_up", "disposed", "__weakref__")

    def __init__(self, path: str) -> None:
        self.path = path
        self.opened = _Opened(path)
        # The AsyncDB instances using it: `close()` disposes the connections only
        # when the last of them closes, so that a request doing `async with
        # AsyncDB(...)` does not end the others' transactions. One that is garbage
        # collected leaves the set by itself.
        self.users: weakref.WeakSet = weakref.WeakSet()
        # One for all of them: SQLAlchemy looks for the table a `ForeignKey` refers
        # to in the MetaData of the child.
        self.metadata = MetaData()
        # Table -> the schema class that declared it, so a second AsyncDB claiming
        # the table can be told apart from a re-import of the same one.
        self.owners: dict[str, type] = {}
        # The error of a failed fsync of the WAL. Linux may drop the pages it was
        # writing and report success on the next fsync, with the WAL unreadable past
        # the hole. So no durable commit is confirmed on the file any more, until the
        # last AsyncDB on it closes and the next open reads what the disk has. SQLite
        # does the same for its own fsyncs.
        self.fsync_failed: BaseException | None = None
        # The newest generation this process has queued in (`_Turn`).
        self.generation = 0
        # Places in the queue given up whose thread was still asleep. Behind a
        # process stopped inside a transaction every `asyncio.run(db.save())` that
        # timed out left one more thread and descriptor.
        self.given_up: list[_Place] = []
        # The last `_Opened.disposed`.
        self.disposed: threading.Event | None = None

    def here(self) -> _InLoop:
        """What the running event loop keeps of it."""
        this = _this_loop()
        here = this.files.get(self)
        if here is None:
            for file, there in list(this.files.items()):    # those closed by another loop
                there.close_if_shut()
                if file.opened.reader is None:
                    this.forget(file)
            here = this.files[self] = this.forgotten.get(self) or _InLoop(self)
        return here

    def let_go_in_other_loops(self, loop: asyncio.AbstractEventLoop, was: _Opened) -> None:
        """In a thread, while `loop` closes the file: close what the others keep of it,
        and wait for those that are writing."""
        deadline = monotonic() + _WRITE_LOCK_TIMEOUT
        while True:
            _forget_closed_loops()
            with _db_state_guard:
                loops = list(_loops.items())
            busy = False
            for other, kept in loops:
                there = None if other is loop else kept.files.get(self)
                if there is not None and not there.close_if_shut():
                    busy = True
            with _db_state_guard:           # that of `fewer_writers`
                if was.writers.issubset(was.spare) and not busy:
                    break
                # A loop closed or stopped in the middle of a write wakes nobody.
                was.fewer_writers.wait(0.1)
            if monotonic() > deadline:
                logger.warning(f"{self.path} closed, but another event loop still writes to it")
                break

    def keep(self) -> None:
        """Open: it stays, though no AsyncDB may be left to close it."""
        _kept.add(self)

    def distrust(self, opened: _Opened, error: BaseException) -> None:
        """An fsync of its WAL has failed (`fsync_failed`). `opened` may have been closed
        since: it matters unless that has emptied the WAL."""
        with _db_state_guard:
            if not opened.emptied:
                self.fsync_failed = self.fsync_failed or error
                self.keep()

    def left_holed(self, was: _Opened, error: BaseException) -> None:
        """`close()` could not write the WAL again: whoever opens the file must."""
        with _db_state_guard:
            self.distrust(was, error)
            self.opened.holed = self.opened.holed or error

    def tell_of_hole(self, hole: BaseException) -> None:
        """To an event loop that opens the file while `close()` is at work on it."""
        with _db_state_guard:
            self.opened.holed = self.opened.holed or hole

    def mended(self, hole: BaseException) -> None:
        with _db_state_guard:
            if self.opened.holed is hole:       # no other fsync has failed since
                self.opened.holed = None

    def trust(self, was: _Opened) -> None:
        """`close()` has emptied the WAL."""
        with _db_state_guard:
            was.emptied, self.fsync_failed = True, None

    def shut(self) -> _Opened:
        """What was open, for `close()` to dispose of."""
        with _db_state_guard:
            was, self.opened = self.opened, _Opened(self.path)
            was.shut, self.opened.holed = True, was.holed
            if was.reader is not None:
                self.disposed = was.disposed
        return was

    def let_go(self) -> None:
        """Closed, unless another event loop has opened it again. Not after a failed
        fsync, which the next open must know of."""
        with _db_state_guard:
            if self.fsync_failed is None and self.opened.reader is None:
                _kept.discard(self)


_files: weakref.WeakValueDictionary[str, _File] = weakref.WeakValueDictionary()
# Those that stay with no AsyncDB referring to them.
_kept: set[_File] = set()


def _file_at(path: str) -> _File:
    with _db_state_guard:
        file = _files.get(path)
        if file is None:
            file = _files[path] = _File(path)
        return file
