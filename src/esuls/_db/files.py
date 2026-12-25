"""What the process keeps of each database file.

Every `AsyncDB`, event loop and thread of the process that uses a file meets at one
object: its `_File`. A connection that writes belongs to one event loop (`_WriteLock`).
"""
import asyncio
import contextlib
import math
import threading
import weakref
from typing import TYPE_CHECKING

from loguru import logger
from sqlalchemy import MetaData
from sqlalchemy.engine import Connection, Engine

from .checkpoints import _WalSync
from .connections import _WRITE_LOCK_TIMEOUT
from .fsync import _FsyncRounds, _WalFd
from .locks import _WriteLock
from .state import _db_state_guard, _forget_closed_loops, _Loop, _loops, _this_loop
from .writes import _WriteQueue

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
        "path", "shut", "reader", "marker", "synchronous", "writers", "no_writers", "spare",
        "ready", "in_wal", "moves",
        "dates_checked", "dates_looks", "dates_tasks",
        "wal_fd", "wal_sync", "flushing", "disk_fast", "off_loop_until",
        "not_looked_at", "checkpointed",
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
        self.no_writers = threading.Condition(_db_state_guard)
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


class _InLoop:
    """What one event loop keeps of a file: asyncio's locks, tasks and futures
    belong to a loop, and so does the connection its short reads share."""
    __slots__ = ("lock", "owner", "queue", "init_lock", "init_owner", "read_conn",
                 "fsyncs", "checkpoint")

    def __init__(self, file: _File) -> None:
        self.lock = _WriteLock(file)
        # The task inside a `transaction()`, or making a table: it holds the lock.
        self.owner: asyncio.Task | None = None
        self.queue = _WriteQueue(self.lock.pending)
        # Held, before the write lock, to make a table (`_ensure_schema_initialized`).
        self.init_lock = asyncio.Lock()
        self.init_owner: asyncio.Task | None = None
        self.read_conn: Connection | None = None     # `AsyncDB._loop_read_conn`
        self.fsyncs = _FsyncRounds()
        self.checkpoint: asyncio.Task | None = None

    def in_use(self) -> bool:
        return (self.lock.locked() or self.lock.waiting > 0 or self.init_lock.locked()
                or self.queue.task is not None or self.fsyncs.task is not None)

    def drop_read_conn(self) -> None:
        conn, self.read_conn = self.read_conn, None
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()

    def end(self) -> None:
        """The loop has ended, or is about to with nobody using this."""
        self.drop_read_conn()
        self.fsyncs.thread.stop(wait=self.fsyncs.task is None)      # not for the disk
        self.lock.end()


class _File:
    """One database file, for as long as something in the process refers to it: an
    `AsyncDB`, open or closed, or the write lock of an event loop.
    """
    __slots__ = ("path", "opened", "users", "metadata", "owners", "fsync_failed",
                 "generation", "given_up", "__weakref__")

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

    def here(self) -> _InLoop:
        """What the running event loop keeps of it."""
        files = _this_loop().files
        here = files.get(self)
        if here is None:
            here = files[self] = _InLoop(self)
        return here

    def let_go_in_other_loops(self, loop: asyncio.AbstractEventLoop, was: _Opened) -> None:
        """In a thread, while `loop` closes the file: have the others close what they
        keep of it, each in its own thread if it runs, and wait for their writes."""
        with _db_state_guard:
            others = [(other, kept) for other, kept in _loops.items()
                      if other is not loop and self in kept.files]

        def _let_go(kept: _Loop) -> None:
            there = kept.files.get(self)
            if there is None:
                return
            there.drop_read_conn()
            if not there.in_use():
                del kept.files[self]
            if not there.lock.locked():
                there.lock.close()              # else its `release()` does

        for other, kept in others:
            if other.is_running():
                with contextlib.suppress(RuntimeError):         # closed meanwhile
                    other.call_soon_threadsafe(_let_go, kept)
            elif not other.is_closed():
                _let_go(kept)
        _forget_closed_loops()
        with was.no_writers:
            for writer in was.spare:
                writer.close()
            if not was.no_writers.wait_for(lambda: not was.writers, _WRITE_LOCK_TIMEOUT):
                logger.warning(f"{self.path} closed, but another event loop still writes to it")

    def keep(self) -> None:
        """Open: it stays, though no AsyncDB may be left to close it."""
        _kept.add(self)

    def shut(self) -> _Opened:
        """What was open, for `close()` to dispose of."""
        with _db_state_guard:
            was, self.opened = self.opened, _Opened(self.path)
            was.shut = True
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
