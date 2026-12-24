"""What the process knows of each file, and of each event loop.

By path, since SQLite has one writer per file: every `AsyncDB` of the process on a
file must meet the others here.
"""
import asyncio
import collections
import contextlib
import contextvars
import functools
import threading
import weakref
from typing import Optional

from sqlalchemy import MetaData
from sqlalchemy.engine import Engine

from .threads import _when_the_loop_ends


# ─── engines (process-global, SYNCHRONOUS) + per-loop locks ──────────────
#
# The engines are SQLAlchemy's SYNCHRONOUS engines, and the public API stays
# `async def`. That combination is deliberate, and it is where most of this
# layer's speed comes from.
#
# A local SQLite query is not I/O in any sense asyncio cares about: measured on
# a warm page cache, a point SELECT is **4 microseconds**. Reaching it through
# the async stack cost 247 — aiosqlite hands the statement to a worker thread
# and back (one full event-loop yield per statement), and SQLA's async layer
# bridges every call through greenlets on top. Both exist to keep the loop free
# during a wait that, here, does not exist: the loop was being suspended for
# 4 microseconds of work and 240 of ceremony.
#
# So the driver work happens inline, on the loop, and the awaitable surface is
# kept for the callers (and because the operations that CAN be slow still need
# it). The contract that keeps this honest is bounded work — see
# `AsyncDB._in_thread`: anything that can touch a whole table (fetch_all,
# stream, aggregate, unfiltered scans, batch writes) is off-loaded to a thread;
# anything bounded by a primary key, an index or a LIMIT runs inline.
#
# Engines are process-global because a synchronous engine has no event loop to
# be bound to — which also removes the "bound to a different event loop" class
# of failure the per-loop registry existed to work around. What still binds to
# a loop is `asyncio.Lock`, so the write locks stay per-loop.

_engines_by_path: "dict[str, tuple[Engine, Engine]]" = {}
_initialized_dbs: "set[str]" = set()
_db_state_guard = threading.Lock()

# One MetaData per database FILE, shared by every AsyncDB pointing at it.
#
# It has to be shared, and the reason is foreign keys. SQLAlchemy resolves
# `ForeignKey("parent.id")` by looking `parent` up in the SAME MetaData as the
# child, so with a MetaData per AsyncDB — the natural shape here, one instance
# per table — a cross-table FK could never resolve and DDL died with
# `NoReferencedTableError`. The `foreign_key` field metadata was effectively
# undeclarable in the only layout the library encourages.
#
# The file is the right boundary and not a compromise: SQLite cannot express a
# constraint across two database files any more than it can make a transaction
# atomic across them, so two tables that can reference each other are exactly
# two tables in one file.
#
# Kept while an AsyncDB object of the file exists, open or closed, and no
# longer (`_sweep_files`): one database per tenant left 40 KB per file in the
# process for good (found re-running the audit on 0.27.0).
_metadata_by_path: "dict[str, MetaData]" = {}
# (path, table_name) → the schema class that registered it, so a second AsyncDB
# claiming the same table can be told apart from a re-import of the same one.
_table_owners: "dict[tuple[str, str], type]" = {}


# AsyncDB objects alive per file, and the files one of them has just left.
_objects_by_path: "dict[str, int]" = {}
_gone_paths: "collections.deque[str]" = collections.deque()


def _sweep_files() -> None:
    """Forget what the process keeps for a file no AsyncDB object refers to
    any more, and that is closed. Called from `AsyncDB()` and `close()`, not
    from the finalizer: that one runs wherever the GC does, under the guard
    too."""
    while _gone_paths:
        try:
            path = _gone_paths.popleft()
        except IndexError:
            return
        with _db_state_guard:
            left = _objects_by_path.get(path, 0) - 1
            if left > 0:
                _objects_by_path[path] = left
                continue
            _objects_by_path.pop(path, None)
            if path in _engines_by_path:
                continue                # dropped without close(): still open
            _metadata_by_path.pop(path, None)
            for key in [k for k in _table_owners if k[0] == path]:
                del _table_owners[key]
            if not _users_by_path.get(path, True):
                _users_by_path.pop(path, None)
            # Not `_synchronous_by_path`: an AsyncDB made later without a
            # mode takes the file's, and forgetting a FULL would make it NORMAL.
            _dates_checked.difference_update([m for m in _dates_checked if m[0] == path])


_db_state_by_loop: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict]" = (
    weakref.WeakKeyDictionary()
)

# The AsyncDB instances using each file: `close()` disposes the file's
# connections only when the last of them closes. One instance per table is the
# layout the library encourages, and the engines are one per file: a request
# doing `async with AsyncDB(...)` used to dispose the writer under every other
# instance's transaction or batch. Up to 0.22.0 that failed the transaction,
# from 0.23.0 it committed half of it; a batch in its thread could also commit
# in part, or crash the process (the 0.23.1 audit, A1). An instance that is
# garbage collected without `close()` leaves the set by itself.
_users_by_path: "dict[str, weakref.WeakSet]" = {}
# (file, table) whose dates this process has looked at, and rewritten if need be;
# those being looked at (`_Look`), and the tasks that wait for it and rewrite
# (`AsyncDB._check_dates_once`).
_dates_checked: "set[tuple[str, str]]" = set()


def _db_loop_state() -> dict:
    """Return per-loop lock state.

    Keys:
      - "locks"            dict[str, _WriteLock]     per-db-path write lock
      - "lock_owners"      dict[str, asyncio.Task]   task inside `transaction()`
      - "queues"           dict[str, _WriteQueue]    per-db-path point writes
      - "init_locks"       dict[str, asyncio.Lock]   serialise schema init, per file
      - "read_conns"       dict[str, Connection]     shared read connection
      - "fsyncs"           dict[str, _FsyncRounds]   fsyncs of durable commits
      - "checkpoints"      dict[str, _Checkpoints]   background WAL checkpoints

    The state goes when the loop ends (`_forget_loop`).
    """
    loop = asyncio.get_running_loop()
    with _db_state_guard:
        state = _db_state_by_loop.get(loop)
        if state is not None:
            return state
        state = {
            "locks": {}, "lock_owners": {}, "queues": {},
            "init_locks": {}, "read_conns": {}, "fsyncs": {},
            "checkpoints": {},
        }
        _db_state_by_loop[loop] = state
        # Loops closed without `shutdown_asyncgens()` (`run_until_complete`
        # then `close()`) never ran `_forget_loop`: 200 of them kept 600
        # descriptors (found re-running the audit on 0.27.0).
        closed = [old for old in _db_state_by_loop if old is not loop and old.is_closed()]
    for old in closed:
        _forget_loop(weakref.ref(old))
    # Outside the guard: starting the generator calls the loop's hook.
    state["end"] = end = _when_the_loop_ends(
        functools.partial(_forget_loop, weakref.ref(loop))
    )
    with contextlib.suppress(StopIteration):
        end.asend(None).send(None)          # up to its `yield`
    return state


def _forget_loop(ref: "weakref.ref") -> None:
    """When a loop ends: give back what its state holds.

    Its shared read connection above all. The state refers to the loop through
    its locks and futures, so the weak key never let go of it: every
    `asyncio.run()` that read through an instance never closed kept a reader
    connection for good, and the ninth froze 30 s on an empty pool, then
    failed (the 0.23.1 audit, B10).
    """
    loop = ref()
    if loop is None:
        return
    with _db_state_guard:
        state = _db_state_by_loop.pop(loop, None)
    if state is None:
        return
    for conn in state["read_conns"].values():
        with contextlib.suppress(Exception):
            conn.close()
    for lock in state["locks"].values():
        lock.baton.give(lock)           # a loop left with it would block the others
        lock.turn.drop()
        lock.turn.end()
        lock.turn.close()
        lock.thread.stop()


# Files the parent had open when this process was forked from it.
_open_in_the_parent: "set[str]" = set()


def _refuse_if_open_in_the_parent(key: str) -> None:
    if key in _open_in_the_parent:
        raise RuntimeError(
            f"{key} was open in the parent when this process was forked from "
            f"it, and SQLite cannot be used across a fork: close() every "
            f"AsyncDB on it before forking, or start processes with 'spawn'"
        )


# The file whose migrations the running code is part of: a task they start
# inherits it, and an AsyncDB of that file used there would wait for them.
_migrating: "contextvars.ContextVar[Optional[str]]" = contextvars.ContextVar(
    "esuls_migrating", default=None,
)
