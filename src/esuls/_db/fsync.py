"""Getting commits to the disk: `synchronous="FULL"`, and disks that are slow.
"""
import asyncio
import contextlib
import functools
import os
import threading
from time import monotonic
from typing import Optional, TYPE_CHECKING

from sqlalchemy.engine import Engine
import sqlalchemy.exc as sa_exc

from .threads import _WriterThread, _YIELD_EVERY
from .state import _db_loop_state
from .connections import _shared_fsync_writers

if TYPE_CHECKING:
    from .files import _File, _Opened


# ─── durable commits share one fsync ─────────────────────────────────────
#
# Under synchronous=FULL SQLite fsyncs the WAL INSIDE every COMMIT, holding the
# file's write lock: one fsync per transaction and one transaction at a time,
# so a file could not commit more durable transactions per second than its disk
# does fsyncs — measured ~220 trades/s on a disk whose fsync took ~4.5 ms,
# whether 1 task or 64 sent them.
#
# Committing several transactions as ONE would lift that, and break what a
# transaction sees: one that reads through the reader (`get_by_id` inside the
# block) would miss the writes of those grouped before it, still uncommitted,
# and a balance read that way loses updates. So every transaction still
# commits alone, visible to everyone the moment it does, exactly as before; it
# is only the fsync that is shared. A durable writer on a WAL file runs
# synchronous=NORMAL — its COMMIT writes the WAL without the fsync — and the
# caller then waits for an fsync of the WAL that STARTED after its commit, so
# covers it, as it covers every other commit that finished before it began.
# It runs in a thread, after the write lock is released: the next
# transactions commit while the disk works. Measured with 64 tasks, one trade
# per transaction: ~220/s before, ~2,100/s after.
#
# The COMMIT itself still runs in a thread too (`_WriterThread`): it writes to
# the WAL that another thread may be fsyncing at that moment, and the write can
# wait for the disk with it. Run on the loop, it committed ~20% more trades and
# froze it for up to 12 ms at a time, 22 on a slower disk.
#
# The one difference from SQLite's FULL: during that fsync another connection
# can already read a commit that a power cut would still undo. Its caller has
# not been told yet that it is durable.


# What SQLite itself calls on the WAL: fdatasync where there is one.
_sync_fd = getattr(os, "fdatasync", os.fsync)


class _WalFd:
    """A descriptor of a file's -wal, kept open from its first commit to close().

    Linux reports a failed writeback once to each open descriptor of the file,
    and to one opened afterwards only if nobody has seen it yet. A descriptor
    opened for each fsync missed an error another process, or the background
    checkpoint, had seen first: the fsync succeeded, and the commits it
    confirmed as durable were lost in a power cut (found re-running the audit
    on 0.27.0).
    """
    __slots__ = ("fd", "ino", "guard")

    def __init__(self):
        self.fd: Optional[int] = None
        self.ino: Optional[tuple] = None
        self.guard = threading.Lock()

    def keep(self, wal: str) -> bool:
        """Have a descriptor of the -wal there is now; False if there is none."""
        try:
            st = os.stat(wal)
        except FileNotFoundError:
            return False
        if self.ino != (st.st_dev, st.st_ino):
            fd = os.open(wal, os.O_RDONLY)  # a WAL made anew: the old one is gone
            self.drop()
            self.fd, self.ino = fd, (st.st_dev, st.st_ino)
        return True

    def drop(self) -> None:
        if self.fd is not None:
            with contextlib.suppress(OSError):
                os.close(self.fd)
        self.fd = self.ino = None


def _keep_wal_fd(opened: "_Opened") -> None:
    """Open the descriptor `_fsync_wal` uses, if not yet: right after a commit,
    before its pages can be written back."""
    kept = opened.wal_fd
    if kept.fd is None:
        with kept.guard, contextlib.suppress(OSError):
            kept.keep(opened.path + "-wal")


def _drop_wal_fd(opened: "_Opened") -> None:
    with opened.wal_fd.guard:
        opened.wal_fd.drop()


def _fsync_wal(opened: "_Opened", sync_dir: bool) -> None:
    """Flush the file's WAL: every frame written before the call is on disk after it.

    The first time, the directory too, as SQLite does for a WAL it created:
    otherwise the WAL's own directory entry could be lost with the frames.
    """
    path, kept = opened.path, opened.wal_fd
    with kept.guard:
        if not kept.keep(path + "-wal"):
            return  # no WAL: a checkpoint moved everything into the file, and synced it
        try:
            _sync_fd(kept.fd)
        except OSError as e:
            raise _FsyncFailed(*e.args) from e
    if sync_dir:
        try:
            dir_fd = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
        except OSError:
            return  # a platform that cannot open directories (Windows): nothing to sync
        try:
            try:
                os.fsync(dir_fd)
            except OSError as e:
                raise _FsyncFailed(*e.args) from e
        finally:
            os.close(dir_fd)


class _FsyncFailed(OSError):
    """The fsync itself failed, not opening the file for it: only this makes
    a file distrusted (`_File.fsync_failed`). Running out of descriptors once (a
    burst of readers) did, and every durable write failed afterwards, while
    committing (found re-running the audit on 0.27.0)."""


class _FsyncRounds:
    """The fsyncs of one file's WAL, in one event loop.

    On a thread of their own: in the loop's default pool a durable save()
    waited behind long reads, 15 s behind 24 unindexed finds (found
    re-running the audit on 0.27.0)."""
    __slots__ = ("next", "task", "dir_synced", "thread")

    def __init__(self):
        self.next: "Optional[asyncio.Future]" = None
        self.task: "Optional[asyncio.Task]" = None
        self.dir_synced = False
        self.thread = _WriterThread("esuls-fsync")


def _durability_ticket(file: "_File") -> "asyncio.Future":
    """A future that completes once everything committed so far is on disk.

    The round it belongs to has not started yet, so it covers every commit
    that finished before this call. The future is shared by the whole round:
    await it through `asyncio.shield`, or a cancelled caller would cancel it
    for everyone.
    """
    state = _db_loop_state()
    key = file.path
    rounds = state["fsyncs"].get(key)
    if rounds is None:
        rounds = state["fsyncs"][key] = _FsyncRounds()
    loop = asyncio.get_running_loop()
    if rounds.next is None:
        rounds.next = loop.create_future()
    ticket = rounds.next
    _keep_wal_fd(file.opened)
    if rounds.task is None:
        # Under `asyncio.eager_task_factory` the task runs at once, up to its
        # first await, and takes `rounds.next` with it: returning that, None,
        # made a durable commit return before its fsync, and a queued `save()`
        # fail after writing (the 0.23.1 audit, B8).
        rounds.task = _started(loop, _run_fsyncs(rounds, file))
    return ticket


def _fsync_error(path: str, e: BaseException) -> sa_exc.OperationalError:
    return sa_exc.OperationalError(
        f"fsync {path}-wal failed: what was committed since may not survive a "
        f"power cut, so no write is confirmed as durable on this file until it "
        f"is closed and opened again", None, e,
    )


async def _run_fsyncs(rounds: _FsyncRounds, file: "_File") -> None:
    """Run fsync rounds while commits wait for one: each round takes every ticket
    issued while the previous one ran."""
    path = file.path
    current = None
    try:
        while rounds.next is not None:
            current, rounds.next = rounds.next, None
            try:
                failed = file.fsync_failed
                if failed is not None:
                    raise failed.with_traceback(None)       # it grew at every raise
                await rounds.thread.run(
                    functools.partial(_fsync_wal, file.opened, not rounds.dir_synced)
                )
            except Exception as e:
                if isinstance(e, _FsyncFailed):
                    file.fsync_failed = file.fsync_failed or e
                    error = _fsync_error(path, e)
                else:
                    error = sa_exc.OperationalError(
                        f"committed, but not confirmed on disk: the fsync of "
                        f"{path}-wal could not run", None, e,
                    )
                if not current.done():
                    current.set_exception(error)
            else:
                rounds.dir_synced = True
                if not current.done():
                    current.set_result(None)
            current = None
    except BaseException:
        # The loop is shutting down: nobody may wait for a round that won't run.
        for fut in (current, rounds.next):
            if fut is not None and not fut.done():
                fut.cancel()
        rounds.next = None
        raise
    finally:
        rounds.task = None


def _ticket_after_commit(file: "_File", writer: Engine) -> "Optional[asyncio.Future]":
    """Right after a commit on `writer`, still holding the write lock: what to
    wait for before telling the caller, or None when the COMMIT itself was
    durable.

    Asked of the writer that committed, not of the file's current engines:
    those may have been closed or replaced meanwhile, and the answer was then
    "no fsync needed" for a commit that had skipped it (the 0.23.1 audit, B6).
    """
    return _durability_ticket(file) if writer in _shared_fsync_writers else None


def _started(loop, coro) -> "Optional[asyncio.Task]":
    """`loop.create_task(coro)`, or None if it already ran to its end: an eager
    task factory runs it at once, and its `finally` has cleared the field the
    caller is about to fill."""
    task = loop.create_task(coro)
    return None if task.done() else task


async def _until_durable(ticket: "Optional[asyncio.Future]") -> None:
    if ticket is not None:
        await asyncio.shield(ticket)


# ─── a slow disk: the COMMIT off the loop ────────────────────────────────
#
# Under NORMAL a COMMIT writes its pages to the WAL in the page cache and
# returns, ~30 µs: on the loop, as `sqlite3` itself would run it, since a
# trip to a thread costs half as much again. On a slow disk the kernel makes
# that write() wait while the WAL is being fsynced: in 12,000 saves the loop
# stood still 1.0-1.5 s at a time on GitHub's runners, 0.47 s with the
# process's writes limited to 20 MB/s here. So on a file whose disk shows
# itself slow — an fsync over `_SLOW_DISK`, the first use's included, or a
# COMMIT over a step of the loop — COMMITs run in its writer thread, until
# `_DISK_CALM` after the last such sign. On a fast disk nothing changes: its
# fsyncs take 5-22 ms here, and sending the COMMITs made during them to the
# thread cost `save()` 30%.

_SLOW_DISK = 0.050
_DISK_CALM = 10.0

# A write that takes this long, ten times the usual one, may have been of many
# pages, and the next one looks at the WAL (`_after_commit`) however few rows
# it adds. 32 rows of 1.2 MB made it 40 MB long between two looks, and the
# writer checkpointed it inside a COMMIT, 91 ms on the loop (the audit of 0.30.0).
_BIG_WRITE = 0.0003


def _commits_off_loop(file: "_File") -> bool:
    opened, now = file.opened, monotonic()
    if opened.off_loop_until > now:
        return True
    since = opened.flushing
    return since is not None and (not opened.disk_fast or now - since > _SLOW_DISK)


def _note_write_time(file: "_File", took: float) -> None:
    """A COMMIT that took longer than a step of the loop: the disk is slow."""
    if took > _BIG_WRITE:
        file.opened.wrote_much = True
        if took > _YIELD_EVERY:
            file.opened.off_loop_until = monotonic() + _DISK_CALM


def _note_fsync_time(opened: "_Opened", took: float) -> None:
    if took > _SLOW_DISK:
        opened.off_loop_until = monotonic() + _DISK_CALM


def _timed(file: "_File", fn, *args):
    """`fn(*args)`, in a thread, noting how long it took (`_note_write_time`)."""
    t0 = monotonic()
    try:
        return fn(*args)
    finally:
        _note_write_time(file, monotonic() - t0)


def _timed_fsync(file: "_File", fn, *args):
    """`fn(*args)`, which fsyncs, noting how long it took (`_note_fsync_time`)."""
    t0 = monotonic()
    try:
        return fn(*args)
    finally:
        _note_fsync_time(file.opened, monotonic() - t0)
