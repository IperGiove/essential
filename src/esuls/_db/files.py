"""What the process keeps of each database file.

SQLite has one writer per file, so every `AsyncDB`, event loop and thread of the
process that uses a file must meet at one object: its `_File`.
"""
import asyncio
import contextlib
import threading
import weakref
from typing import Optional, TYPE_CHECKING

from sqlalchemy import MetaData
from sqlalchemy.engine import Connection, Engine

from .state import _Loop, _db_state_guard, _loops, _this_loop
from .fsync import _FsyncRounds, _WalFd
from .locks import _Baton, _WriteLock
from .checkpoints import _Checkpoints, _WalSync
from .writes import _WriteQueue

if TYPE_CHECKING:
    from .connections import _Writer
    from .moves import _Moves
    from .old_json import _Look
    from .turns import _Place


class _Opened:
    """What is true of a file from its first use to the `close()` that lets it go.

    Replaced as a whole then (`_File.shut`): there is nothing to remember to
    clear, and a thread at its last steps writes where nobody reads any more.
    """
    __slots__ = (
        "path", "engines", "ready", "in_wal", "moves",
        "dates_checked", "dates_looks", "dates_tasks",
        "wal_fd", "wal_sync", "flushing", "disk_fast", "off_loop_until", "wrote_much",
    )

    def __init__(self, path: str):
        self.path = path
        # The writer and the readers' engine (`_get_engines`).
        self.engines: "Optional[tuple[_Writer, Engine]]" = None
        # The `AsyncDB._db_key` whose table has been made and checked.
        self.ready: "set[tuple]" = set()
        self.in_wal = False             # seen in WAL mode (`_ensure_wal`)
        # By table, in lower case: what else a write to it moves (`_moves`).
        self.moves: "dict[str, _Moves]" = {}
        # Tables whose dates have been looked at, and rewritten if need be; those
        # being looked at, and the tasks that wait for it and rewrite
        # (`AsyncDB._check_dates_once`).
        self.dates_checked: "set[str]" = set()
        self.dates_looks: "dict[str, _Look]" = {}
        self.dates_tasks: "dict[str, weakref.ref]" = {}
        self.wal_fd = _WalFd()
        self.wal_sync = _WalSync()
        # Since when a thread is fsyncing the WAL (monotonic), if one is.
        self.flushing: Optional[float] = None
        # Whether the last fsync of the WAL took less than `_SLOW_DISK`. Until
        # one has, the COMMITs made during an fsync run in the thread: on a disk
        # not yet known, the first fsync held the loop up to 0.2 s, before it
        # could show the disk slow.
        self.disk_fast = False
        # The COMMITs run in the writer thread until this time (monotonic).
        self.off_loop_until = 0.0
        self.wrote_much = False         # look at the WAL at the next commit


class _InLoop:
    """What one event loop keeps of a file: asyncio's locks, tasks and futures
    belong to a loop, and so does the connection its short reads share."""
    __slots__ = ("lock", "owner", "queue", "init_lock", "init_owner", "read_conn",
                 "fsyncs", "checkpoints")

    def __init__(self, file: "_File"):
        self.lock = _WriteLock(file)
        # The task inside a `transaction()`, or making a table: it holds the lock.
        self.owner: "Optional[asyncio.Task]" = None
        self.queue = _WriteQueue(self.lock.pending)
        # Held, before the write lock, to make a table (`_ensure_schema_initialized`).
        self.init_lock = asyncio.Lock()
        self.init_owner: "Optional[asyncio.Task]" = None
        self.read_conn: Optional[Connection] = None     # `AsyncDB._loop_read_conn`
        self.fsyncs = _FsyncRounds()
        self.checkpoints = _Checkpoints()

    def in_use(self) -> bool:
        return (self.lock.locked() or self.lock.waiting > 0 or self.init_lock.locked()
                or self.queue.task is not None)

    def drop_read_conn(self) -> None:
        conn, self.read_conn = self.read_conn, None
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()

    def end(self) -> None:
        """The loop ends, or has nothing to do with the file any more."""
        self.drop_read_conn()
        lock = self.lock
        lock.baton.give(lock)           # left with it, it would block the others
        lock.turn.drop()
        lock.turn.end()
        lock.turn.close()
        lock.thread.stop()


class _File:
    """One database file, for as long as something in the process refers to it.

    An `AsyncDB` does, open or closed, and the write lock of each event loop. It
    is one object for all of them: with two, two loops wrote on the one writer
    connection together (the audit of 0.30.0).
    """
    __slots__ = ("path", "opened", "users", "metadata", "owners", "baton", "fsync_failed",
                 "generation", "given_up", "__weakref__")

    def __init__(self, path: str):
        self.path = path
        self.opened = _Opened(path)
        # The AsyncDB instances using it: `close()` disposes the connections only
        # when the last of them closes. One instance per table is the layout the
        # library encourages: a request doing `async with AsyncDB(...)` used to
        # dispose the writer under every other instance's transaction or batch.
        # Up to 0.22.0 that failed the transaction, from 0.23.0 it committed half
        # of it; a batch in its thread could also commit in part, or crash the
        # process (the 0.23.1 audit, A1). An instance that is garbage collected
        # without `close()` leaves the set by itself.
        self.users: "weakref.WeakSet" = weakref.WeakSet()
        # One MetaData for all of them, and the reason is foreign keys.
        # SQLAlchemy resolves `ForeignKey("parent.id")` by looking `parent` up in
        # the SAME MetaData as the child, so with one per AsyncDB, the natural
        # shape with one instance per table, a cross-table FK could never resolve
        # and DDL died with `NoReferencedTableError`. The file is the right
        # boundary: SQLite cannot express a constraint across two files.
        self.metadata = MetaData()
        # Table -> the schema class that declared it, so a second AsyncDB claiming
        # the table can be told apart from a re-import of the same one.
        self.owners: "dict[str, type]" = {}
        self.baton = _Baton()           # the turn among the process's event loops
        # The error of an fsync of the WAL that failed. Linux may drop the pages a
        # failed fsync was writing and report success on the next one: every
        # commit after it was confirmed as durable, and a power cut lost them all,
        # the WAL being unreadable past the hole (the 0.23.1 audit, B7). So no
        # durable commit is confirmed on the file any more, until the last AsyncDB
        # on it closes and the next open reads what the disk has. SQLite does the
        # same for its own fsyncs: after an I/O error it gives up on the file.
        self.fsync_failed: Optional[BaseException] = None
        # The newest generation this process has queued in (`_Turn`).
        self.generation = 0
        # Places in the queue given up whose thread was still asleep. Behind a
        # process stopped inside a transaction every `asyncio.run(db.save())` that
        # timed out left one more thread and descriptor (the audit of 0.30.0).
        self.given_up: "list[_Place]" = []

    def here(self) -> _InLoop:
        """What the running event loop keeps of it."""
        files = _this_loop().files
        here = files.get(self)
        if here is None:
            here = files[self] = _InLoop(self)
        return here

    def let_go_in_other_loops(self, loop) -> None:
        """In a thread, while `close()` holds the write lock in `loop`: have the
        others close what they keep of the file, each in its own thread if it runs."""
        with _db_state_guard:
            others = [(other, kept) for other, kept in _loops.items()
                      if other is not loop and self in kept.files]

        def _let_go(kept: _Loop, done: threading.Event) -> None:
            there = kept.files.get(self)
            if there is not None and not there.in_use():
                del kept.files[self]
                there.end()
            elif there is not None:
                there.drop_read_conn()
                if not there.lock.locked():
                    there.lock.turn.close()
            done.set()

        asked = []
        for other, kept in others:
            done = threading.Event()
            if other.is_running():
                with contextlib.suppress(RuntimeError):         # closed meanwhile
                    other.call_soon_threadsafe(_let_go, kept, done)
                    asked.append(done)
            elif not other.is_closed():
                _let_go(kept, done)
        for done in asked:
            done.wait(0.5)              # a busy loop does it later

    def keep(self) -> None:
        """Open: it stays, though no AsyncDB may be left to close it."""
        _kept.add(self)

    def shut(self) -> _Opened:
        """What was open, for `close()` to dispose of."""
        with _db_state_guard:
            was, self.opened = self.opened, _Opened(self.path)
        return was

    def let_go(self) -> None:
        """Closed. Not after a failed fsync, which the next open must know of."""
        if self.fsync_failed is None:
            _kept.discard(self)


_files: "weakref.WeakValueDictionary[str, _File]" = weakref.WeakValueDictionary()
# Those that stay with no AsyncDB referring to them.
_kept: "set[_File]" = set()


def _file_at(path: str) -> _File:
    with _db_state_guard:
        file = _files.get(path)
        if file is None:
            file = _files[path] = _File(path)
        return file
