"""Getting commits to the disk: `synchronous="FULL"`, and disks that are slow.
"""
import asyncio
import contextlib
import errno
import functools
import math
import os
import sqlite3
from collections.abc import Callable, Coroutine
from time import monotonic
from typing import TYPE_CHECKING, Any

import sqlalchemy.exc as sa_exc
from loguru import logger

from .threads import _YIELD_EVERY, _Guard, _WriterThread

if TYPE_CHECKING:
    from .connections import _Writer
    from .files import _File, _Opened


# ─── durable commits share one fsync ─────────────────────────────────────
#
# Under synchronous=FULL SQLite fsyncs the WAL inside every COMMIT, holding the
# write lock: no more durable transactions per second than fsyncs, ~220 on a disk
# whose fsync takes 4.5 ms.
#
# Here every transaction still commits alone, visible to everyone at once, and only
# the fsync is shared: a durable writer on a WAL file runs synchronous=NORMAL, whose
# COMMIT does not fsync, and the caller then waits for an fsync that STARTED after its
# commit. It runs in a thread, once the write lock is released: ~2,100 transactions a
# second with 64 tasks. (Several transactions in one COMMIT would be as fast, but one
# that reads through the reader would miss the writes of those before it.)
#
# The COMMIT runs in a thread too (`_WriterThread`): its write to the WAL can wait for
# the fsync under way.
#
# The one difference from SQLite's FULL: during that fsync another connection can
# already read a commit that a power cut would still undo. Its caller has not been
# told yet that it is durable.


# What SQLite itself calls on the WAL: fdatasync where there is one.
_sync_fd = getattr(os, "fdatasync", os.fsync)


class _WalFd:
    """A descriptor of a file's -wal, kept open from its first commit to close().

    Linux reports a failed writeback once to each open descriptor, and to one
    opened later only if nobody has seen it yet. Opened for each fsync, it could
    miss the error, and confirm as durable commits that are lost.
    """
    __slots__ = ("fd", "ino", "guard", "begun", "closed", "failed")

    def __init__(self) -> None:
        self.fd: int | None = None
        self.ino: tuple | None = None
        self.guard = _Guard()
        self.begun = 0                  # fsyncs, in any event loop
        self.closed = False             # by `close()`: nobody would close it again
        # The error of an fsync that failed. The kernel tells it once: not to the event
        # loop whose fsync came next.
        self.failed: _FsyncFailed | None = None

    def keep(self, wal: str) -> int | None:
        """A descriptor of the -wal there is now; None if there is none."""
        try:
            st = os.stat(wal)
            if self.ino == (st.st_dev, st.st_ino):
                return self.fd
            fd = os.open(wal, os.O_RDONLY)  # a WAL made anew: the old one is gone
        except FileNotFoundError:
            return None
        self.drop()
        self.fd, self.ino = fd, (st.st_dev, st.st_ino)
        return fd

    def drop(self) -> None:
        if self.fd is not None:
            with contextlib.suppress(OSError):
                os.close(self.fd)
        self.fd = self.ino = None


def _keep_wal_fd(opened: _Opened) -> None:
    """Open the descriptor `_fsync_wal` uses, if not yet: right after a commit,
    before its pages can be written back."""
    kept = opened.wal_fd
    if kept.fd is None:
        with kept.guard, contextlib.suppress(OSError):
            if not kept.closed:
                kept.keep(opened.path + "-wal")


def _drop_wal_fd(opened: _Opened) -> None:
    with opened.wal_fd.guard:
        opened.wal_fd.closed = True
        opened.wal_fd.drop()


def _fsync_wal(opened: _Opened, sync_dir: bool) -> None:
    """Flush the file's WAL: every frame written before the call is on disk after it.

    One for all the event loops that ask while another's runs: whoever comes after it
    finds one that began since it asked, and has ended.

    The first time, the directory too, as SQLite does for a WAL it created:
    otherwise the WAL's own directory entry could be lost with the frames.
    """
    path, kept = opened.path, opened.wal_fd
    begun = kept.begun
    with kept.guard:
        if kept.begun == begun:
            fd = kept.keep(path + "-wal")
            if fd is None:
                if opened.shut:
                    return              # `close()` moved everything into the file, and synced it
                # SQLite leaves it there while a connection is open.
                raise FileNotFoundError(errno.ENOENT, "deleted by another program", path + "-wal")
            kept.begun += 1             # not before: opening it may have failed
            try:
                _sync_fd(fd)
            except OSError as e:
                opened.holed = kept.failed = _FsyncFailed(*e.args)
                raise kept.failed from e
            finally:
                if kept.closed:         # before this thread had its turn
                    kept.drop()
        elif kept.failed is not None:
            raise kept.failed.with_traceback(None)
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


def _mend_wal(opened: _Opened) -> None:
    """Before a checkpoint, under SQLite's write lock: if an fsync of the WAL has failed,
    write it again as it is, and fsync it.

    Linux forgets the pages it could not write: they read well, from memory, and the next
    fsync succeeds without them. On the disk the WAL has a hole, before what was committed
    later. A checkpoint copies the last version of each page into the file; after a power
    cut SQLite reads the WAL up to the hole, and puts older pages over them: "database disk
    image is malformed".
    """
    _learn_of_a_failure(opened)
    was = opened.holed
    if was is None:
        return
    try:
        # SQLite holds no locks on the -wal (`_wal_reaches`).
        fd = os.open(opened.path + "-wal", os.O_RDWR)
    except FileNotFoundError:
        opened.holed = None             # nothing to copy
        return
    try:
        at = 0
        while part := memoryview(os.pread(fd, 1 << 20, at)):
            while part:
                written = os.pwrite(fd, part, at)
                part, at = part[written:], at + written
        _sync_fd(fd)
    except OSError as e:
        opened.mend_pause = min(2 * opened.mend_pause or 1.0, 60.0)
        opened.mend_after = monotonic() + opened.mend_pause
        opened.holed = _FsyncFailed(*e.args)
        raise opened.holed from e
    finally:
        os.close(fd)
    opened.mend_pause = opened.mend_after = 0.0
    if opened.holed is was:             # no other has failed meanwhile
        opened.holed = None


def _learn_of_a_failure(opened: _Opened) -> None:
    """The error of an fsync of another process, which Linux tells to every descriptor that
    was open."""
    kept = opened.wal_fd
    with kept.guard:
        if kept.fd is not None:
            try:
                _sync_fd(kept.fd)
            except OSError as e:
                opened.holed = kept.failed = _FsyncFailed(*e.args)


def _mend_apart(opened: _Opened, timeout: float) -> sqlite3.Connection | None:
    """`_mend_wal`, on a connection of its own. Given back, to be closed after all the
    others: if the WAL could not be written again, none must move it into the file."""
    conn = None
    try:
        conn = sqlite3.connect(opened.path, timeout=timeout, isolation_level=None)
        conn.execute("BEGIN IMMEDIATE")
        try:
            _mend_wal(opened)
        finally:
            conn.execute("ROLLBACK")
    except (sqlite3.Error, OSError) as e:
        logger.error(f"{opened.path}-wal, whose fsync had failed, could not be written "
                     f"again: {e}")
    return conn


class _FsyncFailed(OSError):
    """The fsync itself failed, not opening the file for it (out of descriptors, in a
    burst of readers): only this makes a file distrusted (`_File.fsync_failed`)."""


class _FsyncRounds:
    """The fsyncs of one file's WAL, in one event loop.

    On a thread of their own: in the loop's default pool a durable save()
    waited behind long reads, 15 s behind 24 unindexed finds."""
    __slots__ = ("next", "task", "dir_synced", "thread", "opened")

    def __init__(self) -> None:
        self.next: asyncio.Future | None = None
        self.task: asyncio.Task | None = None
        self.dir_synced = False
        self.opened: _Opened | None = None
        self.thread = _WriterThread("esuls-fsync")


def _durability_ticket(file: _File, writer: _Writer) -> asyncio.Future:
    """A future that completes once everything committed so far is on disk.

    Its round has not started yet, so it covers every commit that finished
    before this call. The whole round shares it: await it through
    `asyncio.shield`, or a cancelled caller cancels it for everyone.
    """
    rounds = file.here().fsyncs
    loop = asyncio.get_running_loop()
    if rounds.next is None:
        rounds.next = loop.create_future()
    ticket = rounds.next
    # The file as it was opened for the commit, whose `close()` lets go of its -wal:
    # another loop may have closed it since.
    rounds.opened = writer.opened
    _keep_wal_fd(writer.opened)
    if rounds.task is None:
        # Kept before the task starts: under `asyncio.eager_task_factory` it runs
        # at once up to its first await, and takes `rounds.next` with it.
        rounds.task = _started(loop, _run_fsyncs(rounds, file))
    return ticket


def _fsync_error(path: str, e: BaseException) -> sa_exc.OperationalError:
    return sa_exc.OperationalError(
        f"fsync {path}-wal failed: what was committed since may not survive a "
        f"power cut, so no write is confirmed as durable on this file until it "
        f"is closed and opened again", None, e,
    )


async def _run_fsyncs(rounds: _FsyncRounds, file: _File) -> None:
    """Run fsync rounds while commits wait for one: each round takes every ticket
    issued while the previous one ran."""
    path = file.path
    current = None
    try:
        while rounds.next is not None:
            current, rounds.next = rounds.next, None
            opened, failed = rounds.opened, file.fsync_failed
            assert opened is not None                   # there is a ticket
            try:
                if failed is None:
                    await rounds.thread.run(
                        functools.partial(_fsync_wal, opened, not rounds.dir_synced)
                    )
                    failed = opened.wal_fd.failed
                if failed is not None:
                    raise failed.with_traceback(None)       # it grew at every raise
            except Exception as e:
                if isinstance(e, _FsyncFailed):
                    file.distrust(opened, e)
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


def _ticket_after_commit(file: _File, writer: _Writer) -> asyncio.Future | None:
    """Right after a commit on `writer`, still holding the write lock: what to
    wait for before telling the caller, or None when the COMMIT itself was
    durable. Asked of the writer that committed: the file may have been closed and
    opened again meanwhile."""
    return _durability_ticket(file, writer) if writer.shares_fsync else None


def _started(
    loop: asyncio.AbstractEventLoop, coro: Coroutine[Any, Any, None],
) -> asyncio.Task[None] | None:
    """`loop.create_task(coro)`, or None if it already ran to its end: an eager
    task factory runs it at once, and its `finally` has cleared the field the
    caller is about to fill."""
    task = loop.create_task(coro)
    return None if task.done() else task


async def _until_durable(ticket: asyncio.Future | None) -> None:
    if ticket is not None:
        await asyncio.shield(ticket)


# ─── a slow disk: the COMMIT off the loop ────────────────────────────────
#
# Under NORMAL a COMMIT writes to the page cache, ~30 µs, and runs on the loop: a trip
# to a thread costs half as much again. On a slow disk that write() waits while the
# WAL is being fsynced, over a second at worst. So on a file whose disk shows itself
# slow — an fsync over `_SLOW_DISK`, or a COMMIT over a step of the loop — COMMITs run
# in its writer thread, until `_DISK_CALM` after the last such sign.

_SLOW_DISK = 0.050
_DISK_CALM = 10.0

# A write that takes this long, ten times the usual one, may have been of many pages:
# the next one looks at the WAL (`_after_commit`) however few rows it adds, before it
# grows so long that the writer checkpoints it inside a COMMIT, on the loop.
_BIG_WRITE = 0.0003


def _commits_off_loop(file: _File) -> bool:
    opened, now = file.opened, monotonic()
    if opened.off_loop_until > now:
        return True
    since = opened.flushing
    return since is not None and (not opened.disk_fast or now - since > _SLOW_DISK)


def _note_write_time(file: _File, took: float) -> None:
    """A COMMIT that took longer than a step of the loop: the disk is slow."""
    if took > _BIG_WRITE:
        file.opened.not_looked_at = math.inf
        if took > _YIELD_EVERY:
            file.opened.off_loop_until = monotonic() + _DISK_CALM


def _note_fsync_time(opened: _Opened, took: float) -> None:
    if took > _SLOW_DISK:
        opened.off_loop_until = monotonic() + _DISK_CALM


def _timed[T](file: _File, fn: Callable[..., T], *args: Any) -> T:
    """`fn(*args)`, noting how long it took (`_note_write_time`)."""
    t0 = monotonic()
    try:
        return fn(*args)
    finally:
        _note_write_time(file, monotonic() - t0)


def _timed_fsync[T](file: _File, fn: Callable[..., T], *args: Any) -> T:
    """`fn(*args)`, which fsyncs, noting how long it took (`_note_fsync_time`)."""
    t0 = monotonic()
    try:
        return fn(*args)
    finally:
        _note_fsync_time(file.opened, monotonic() - t0)
