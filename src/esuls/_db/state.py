"""What the process keeps of each event loop, and what the running code is part of.
Of each file: `files`."""
import asyncio
import contextlib
import contextvars
import functools
import threading
import weakref
from typing import AsyncGenerator, Optional, TYPE_CHECKING

from .threads import _when_the_loop_ends

if TYPE_CHECKING:
    from .files import _File, _InLoop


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

_db_state_guard = threading.Lock()


class _Loop:
    """What the process keeps of an event loop, until it ends (`_forget_loop`)."""
    __slots__ = ("files", "end")

    def __init__(self):
        self.files: "dict[_File, _InLoop]" = {}         # `_File.here`
        self.end: Optional[AsyncGenerator] = None       # runs when the loop ends


_loops: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _Loop]" = (
    weakref.WeakKeyDictionary()
)


def _this_loop() -> _Loop:
    """Of the running event loop."""
    loop = asyncio.get_running_loop()
    with _db_state_guard:
        this = _loops.get(loop)
        if this is not None:
            return this
        this = _loops[loop] = _Loop()
        # Loops closed without `shutdown_asyncgens()` (`run_until_complete`
        # then `close()`) never ran `_forget_loop`: 200 of them kept 600
        # descriptors (found re-running the audit on 0.27.0).
        closed = [old for old in _loops if old is not loop and old.is_closed()]
    for old in closed:
        _forget_loop(weakref.ref(old))
    # Outside the guard: starting the generator calls the loop's hook.
    this.end = _when_the_loop_ends(functools.partial(_forget_loop, weakref.ref(loop)))
    with contextlib.suppress(StopIteration):
        this.end.asend(None).send(None)         # up to its `yield`
    return this


def _forget_loop(ref: "weakref.ref") -> None:
    """When a loop ends: give back what it keeps of each file.

    Its shared read connection above all. What is kept refers to the loop through
    its locks and futures, so the weak key never let go of it: every
    `asyncio.run()` that read through an instance never closed kept a reader
    connection for good, and the ninth froze 30 s on an empty pool, then
    failed (the 0.23.1 audit, B10).
    """
    loop = ref()
    if loop is None:
        return
    with _db_state_guard:
        this = _loops.pop(loop, None)
    if this is not None:
        for here in list(this.files.values()):
            here.end()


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
