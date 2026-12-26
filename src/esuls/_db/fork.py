"""A forked child must not touch the connections, nor the queue, of its parent.

Imported for what it registers with `os.register_at_fork`.
"""
import contextlib
import ctypes
import os
import weakref
from collections.abc import Iterable

from .files import _files, _kept, _Opened
from .state import _db_state_guard, _loops, _open_in_the_parent, _readers, _sqlite_here
from .turns import _TURNS, _detach, _open_turns, _turn_fds, _turn_fds_guard

# What a forked child inherited and must never use nor close: SQLite's
# connections do not survive a fork, and closing them in the child may undo the
# parent's locks. Kept here so that they are never garbage collected; nor as the child
# ends, when Python frees what the modules hold: SQLite took itself for the last one on
# the file, and deleted a -wal with rows that others had written since.
_inherited_at_fork: list = []


def _open_files() -> set[tuple[int, int]]:
    """Of this process, as (device, inode). The kernel's word and not ours: a read given up
    by a timeout keeps its connection after `close()`, and the program may have opened a
    file with `sqlite3`."""
    fds: Iterable[str | int]
    try:
        fds = os.listdir("/proc/self/fd")
    except OSError:                     # no /proc here
        fds = range(min(os.sysconf("SC_OPEN_MAX"), 1 << 16))
    found = set()
    for fd in fds:
        with contextlib.suppress(OSError):      # the listing's own, for one
            stat = os.fstat(int(fd))
            found.add((stat.st_dev, stat.st_ino))
    return found


def _forget_the_parents_connections() -> None:
    """In a forked child: never touch a file the parent had open.

    SQLite keeps the state of its file locks in memory, per process, and the child
    inherits a copy that describes locks it does not hold: with the parent's
    connections, or with new ones, its writes would corrupt the file. SQLite's own
    rule is not to carry an open database across a fork. So the child fails on such
    a file, saying so, and works on any other.
    """
    # Made anew, not waited for: another thread of the parent may have held
    # it at the fork, and nobody in the child would ever release it.
    _db_state_guard._at_fork_reinit()           # type: ignore[attr-defined]
    _sqlite_here.answers = _sqlite_here.given_up = False
    with _db_state_guard:
        _open_in_the_parent.update(_open_files())
        files = list(_files.values())
        _inherited_at_fork.append((
            [file.opened for file in files], list(_loops.values()), list(_readers),
        ))
        for conn in _readers:
            conn.inherited = True
        ctypes.pythonapi.Py_IncRef(ctypes.py_object(_inherited_at_fork))
        _loops.clear()
        _kept.clear()
    for file in files:
        file.opened.wal_fd.drop()       # the child's copy of the parent's
        file.opened, file.fsync_failed, file.disposed = _Opened(file.path), None, None
        users, file.users = list(file.users), weakref.WeakSet()
        for db in users:
            db._reader = None
            db._schema_ready = False


def _leave_turns_to_the_parent() -> None:
    """In a forked child: an inherited descriptor would keep the parent's turn
    taken after the parent's death. The threads asleep in the queue are not
    in the child, and their places are the parent's."""
    _turn_fds_guard._at_fork_reinit()           # type: ignore[attr-defined]
    for fd in list(_turn_fds):
        with contextlib.suppress(OSError):
            os.close(fd)
    _turn_fds.clear()
    for file in list(_files.values()):
        file.given_up = []
    for turn in list(_open_turns):
        _detach(turn._close)
        _detach(turn._let_go)
        turn._close = turn._let_go = None
        turn.fd, turn.held, turn.holder, turn.place = None, False, None, None


if _TURNS:
    # Not while a descriptor is being opened or closed: the child would close
    # one that is not the queue's, or keep one that is.
    os.register_at_fork(
        before=_turn_fds_guard.acquire, after_in_parent=_turn_fds_guard.release,
        after_in_child=_leave_turns_to_the_parent,
    )
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_forget_the_parents_connections)
