"""A forked child must not touch the connections, nor the queue, of its parent.

Imported for what it registers with `os.register_at_fork`.
"""
import contextlib
import os
import weakref

from .state import _db_state_by_loop, _db_state_guard, _open_in_the_parent
from .connections import _writer_dbapis
from .turns import _TURNS, _detach, _open_turns, _turn_fds, _turn_fds_guard
from .locks import _Baton
from .files import _Opened, _files, _kept


# What a forked child inherited and must never use nor close: SQLite's
# connections do not survive a fork, and closing them in the child may undo the
# parent's locks. Kept here so that they are never garbage collected.
_inherited_at_fork: list = []


def _forget_the_parents_connections() -> None:
    """In a forked child: never touch a file the parent had open.

    A worker forked after the parent had used the file (gunicorn --preload,
    multiprocessing) wrote through the parent's connection: the parent
    closing it took the worker's confirmed writes with it, and the worker's
    reads failed with "disk I/O error" (the 0.23.1 audit, B12). New
    connections do not help: SQLite keeps the state of its file locks in
    memory, per process, and the child inherited the parent's, describing
    locks the child does not hold; writes then corrupt pages ("database disk
    image is malformed"). SQLite's own rule is not to carry an open database
    across a fork. So the child fails on such a file, saying so, and works on
    any other.
    """
    # Made anew, not waited for: another thread of the parent may have held
    # it at the fork, and nobody in the child would ever release it.
    _db_state_guard._at_fork_reinit()
    with _db_state_guard:
        files = list(_files.values())
        _inherited_at_fork.append((
            [file.opened for file in files], dict(_writer_dbapis),
            list(_db_state_by_loop.values()),
        ))
        _writer_dbapis.clear()
        _db_state_by_loop.clear()
        _kept.clear()
    for file in files:
        was = file.opened
        if was.engines is not None:
            _open_in_the_parent.add(file.path)
        was.wal_fd.drop()               # the child's copy of the parent's
        file.opened, file.baton, file.fsync_failed = _Opened(file.path), _Baton(), None
        users, file.users = list(file.users), weakref.WeakSet()
        for db in users:
            db._engines = None
            db._schema_ready = False


def _leave_turns_to_the_parent() -> None:
    """In a forked child: an inherited descriptor would keep the parent's turn
    taken after the parent's death. The threads asleep in the queue are not
    in the child, and their places are the parent's."""
    _turn_fds_guard._at_fork_reinit()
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
