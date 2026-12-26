"""What the process keeps of each event loop, and what the running code is part of.
Of each file: `files`."""
import asyncio
import contextlib
import contextvars
import functools
import os
import sqlite3
import weakref
from collections.abc import AsyncGenerator, Callable
from typing import TYPE_CHECKING, Any

from .threads import _Guard

if TYPE_CHECKING:
    from .files import _File, _InLoop


# ─── the connections are synchronous ─────────────────────────────────────
#
# A point SELECT on a warm page cache takes 4 µs. Through an async driver it took 247: a
# trip to a thread and back, and SQLAlchemy's greenlets, to keep the loop free during a
# wait that does not exist.
#
# So they are SQLAlchemy's synchronous ones, and bounded work (by a primary key, an index,
# a LIMIT) runs inline, on the loop. What can touch a whole table goes to a thread: see
# `_Reading._bounded`.
#
# The readers' engine is the process's. A connection that writes is an event loop's, and
# so is its lock.

# Taken after a loop's `_WriteLock.mutex`, never before it. Reentrant: `close()` closes
# under it the writers nobody uses (`_Writer.close`), and the garbage collector may run
# any clean-up there.
_db_state_guard = _Guard()


class _Loop:
    """What the process keeps of an event loop, until it ends (`_forget`)."""
    __slots__ = ("files", "forgotten", "end")

    def __init__(self) -> None:
        self.files: dict[_File, _InLoop] = {}         # `_File.here`
        # Those let go of, for as long as a task has one still. Never two for a file:
        # with a lock each, two tasks wrote on one connection.
        self.forgotten: weakref.WeakValueDictionary[_File, _InLoop] = (
            weakref.WeakValueDictionary())
        self.end: AsyncGenerator | None = None       # `_when_the_generators_end`

    def forget(self, file: _File) -> None:
        """What it keeps of a file that is closed, if nothing of it is open."""
        here = self.files.get(file)
        if here is not None and here.holds_nothing():
            self.forgotten[file] = self.files.pop(file)


_loops: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _Loop] = (
    weakref.WeakKeyDictionary()
)


def _this_loop() -> _Loop:
    """Of the running event loop."""
    loop = asyncio.get_running_loop()
    # Without the guard: only the loop itself makes its own. At every write, a Ctrl-C
    # would now and then leave the guard held.
    this = _loops.get(loop)
    if this is not None:
        return this
    with _db_state_guard:
        this = _loops[loop] = _Loop()
    _forget_closed_loops()
    # Outside the guard: starting the generator calls the loop's hook.
    this.end = _when_the_generators_end(functools.partial(_rest, weakref.ref(loop)))
    with contextlib.suppress(StopIteration):
        this.end.asend(None).send(None)         # up to its `yield`
    return this


async def _when_the_generators_end(call: Callable[[], None]) -> AsyncGenerator[None]:
    """Started once and left there: `loop.shutdown_asyncgens()` closes the async
    generators still open, in `asyncio.run()` after the last of its tasks."""
    try:
        yield
    finally:
        call()


# A loop has ended when it is closed, not before: after `shutdown_asyncgens()` its tasks
# may still run, in `asyncio.run()` those that another's clean-up has started. Taken for
# the end, it closed the connection a thread was writing a batch on.

def _rest(ref: weakref.ref) -> None:
    """The loop is about to end: give back what it keeps of the files, if nobody uses it.
    What is in use, `_forget_closed_loops` will find."""
    loop = ref()
    if loop is None:
        return
    with _db_state_guard:
        this = _loops.get(loop)
    if this is not None and not any(here.in_use() for here in this.files.values()):
        _forget(loop)


def _forget_closed_loops() -> None:
    """Give back what the loops closed since keep: 200 of them kept 600 descriptors, and
    one closed in the middle of a write the file locked."""
    with _db_state_guard:
        loops = list(_loops)
    # Chosen after, as wherever a lock is held: when the `if` of a comprehension is false,
    # CPython 3.14 jumps back where no handler covers it. After a Ctrl-C there `with` did not
    # give the guard back, and the next `close()` waited for ever.
    for loop in loops:
        if loop.is_closed():
            _forget(loop)


def _forget(loop: asyncio.AbstractEventLoop) -> None:
    """What is kept refers to the loop, through its locks and futures: the weak key alone
    never lets go of it."""
    with _db_state_guard:
        this = _loops.pop(loop, None)
    if this is not None:
        for here in list(this.files.values()):
            here.end()


# The files the parent had open when this process was forked from it, as (device, inode):
# so SQLite knows them too, whatever the path.
_open_in_the_parent: set[tuple[int, int]] = set()


class _ReaderConnection(sqlite3.Connection):
    """A connection that reads: in a forked child it is not closed, not even by SQLAlchemy.
    A `stream()` or a read given up has one of its own after `close()`, and nothing else
    refers to it."""
    __slots__ = ("inherited", "__weakref__")

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.inherited = False
        _readers.add(self)

    def close(self) -> None:
        if not self.inherited:
            super().close()


_readers: weakref.WeakSet[_ReaderConnection] = weakref.WeakSet()


class _SQLiteHere:
    """Whether SQLite can be used in this process. Forked while another thread was inside
    it, a child inherits a mutex of SQLite's that nobody will give back, and its first use
    would wait for ever (`_ensure_wal`)."""
    answers = True                      # not known in a forked child, until it does
    given_up = False                    # waited for, for as long as one waits


_sqlite_here = _SQLiteHere()


def _refuse_if_open_in_the_parent(path: str) -> None:
    if not _open_in_the_parent:
        return
    try:
        stat = os.stat(path)
    except OSError:
        return                          # not there: a new file
    if (stat.st_dev, stat.st_ino) in _open_in_the_parent:
        raise RuntimeError(
            f"{path} was open in the parent when this process was forked from "
            f"it, and SQLite cannot be used across a fork: before forking close() every "
            f"AsyncDB on it and any other connection, with no read still running, or "
            f"start processes with 'spawn'"
        )


# The file whose migrations the running code is part of: a task they start
# inherits it, and an AsyncDB of that file used there would wait for them.
_migrating: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "esuls_migrating", default=None,
)
