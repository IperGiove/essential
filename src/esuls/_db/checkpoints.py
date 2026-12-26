"""The WAL: copied back into the file, and fsynced between one commit and another,
in a thread.
"""
import asyncio
import sqlite3
import threading
from time import monotonic
from typing import TYPE_CHECKING

from loguru import logger

from .connections import _CHECKPOINT_FRAMES, _WRITE_LOCK_TIMEOUT, _rollback_quietly, _Writer
from .errors import _io_error
from .fsync import _SLOW_DISK, _fsync_wal, _FsyncFailed, _keep_wal_fd, _mend_wal, _note_fsync_time
from .locks import _begin_immediate, _WriteLock
from .threads import _CTRL_C, _in_own_thread, _wait_for_threads_of, _wait_out

if TYPE_CHECKING:
    from .files import _File, _Opened


# ─── checkpoints leave the event loop ────────────────────────────────────
#
# A checkpoint copies the WAL back into the database file and fsyncs both, 10-26 ms.
# SQLite runs it inside the COMMIT that takes the WAL past 1000 pages, which under
# synchronous=NORMAL is on the event loop. So the writer's own is moved out of the way
# (`_CHECKPOINT_BACKSTOP`) and esuls starts one in a thread, HOLDING THE FILE'S WRITE
# LOCK. Beside the writers it would be faster, but:
#
#   * SQLite up to 3.51.2 (3.50.7 and 3.44.6 have the fix) can corrupt the file when a
#     commit resets the WAL as a checkpoint starts on another connection:
#     https://sqlite.org/wal.html#walresetbug. Under the write lock nobody commits.
#   * under steady writes there would always be pages it had not copied yet, and the
#     WAL would grow without limit.
#
# Under synchronous=NORMAL a checkpoint is also the only moment SQLite fsyncs the WAL:
# a power cut undoes the transactions confirmed since the last one. That is why the
# two lengths below are apart: checkpoints are rare, because they stop the writers, and
# the WAL goes to the disk as often as ever, in a thread and WITHOUT the write lock
# (`_sync_wal`). With 64 tasks writing, at most 394 transactions are at risk; 372 with
# both at 1000 pages, 1,285 with both at 4000. synchronous=FULL needs none of it: there
# every commit waits for its own fsync.


# Pages added to the WAL that start an fsync of it, under synchronous=NORMAL.
_SYNC_FRAMES = 1000


# Rows written to a file, by any event loop, between two looks at its WAL. A look costs
# ~15 µs, half a point write; a row adds a handful of pages (its own, and one per index).
_LOOK_EVERY = 32


class _WalSync:
    """The background fsyncs of one file's WAL, in this process.

    Not per event loop: with an `asyncio.run()` around each write, every new
    loop would find a WAL it knows nothing about and fsync it again.
    """
    __slots__ = ("thread", "done")

    def __init__(self) -> None:
        self.thread: threading.Thread | None = None
        # (salts, pages) of the WAL that the last fsync put on disk.
        self.done: tuple[bytes | None, int] = (None, 0)

    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def wait(self) -> None:
        if self.thread is not None:
            self.thread.join()


def _wal_salts_at(path: str, frame: int) -> bytes | None:
    """The salts of the current WAL if it has reached `frame` pages, else None."""
    salts, (reached,) = _wal_reaches(path, frame)
    return salts if reached else None


def _wal_reaches(path: str, *frames: int) -> tuple[bytes | None, list[bool]]:
    """The salts of the current WAL, and whether it has reached each of `frames` pages.

    The size of the -wal does not tell: SQLite writes it again from the beginning
    after a checkpoint, and never shrinks it. But every restart changes the salts in
    its header, which each page repeats: a page with others is of an older WAL
    (https://sqlite.org/fileformat2.html#walformat).

    A plain `open()` is safe here, unlike on the database file (see `_ensure_wal`):
    SQLite holds no locks on the -wal.
    """
    try:
        with open(path + "-wal", "rb", buffering=0) as f:
            header = f.read(32)
            if len(header) < 32:
                return None, [False] * len(frames)
            page_size = int.from_bytes(header[8:12], "big")
            salts = header[16:24]
            reached = []
            for frame in frames:
                f.seek(32 + (frame - 1) * (24 + page_size))
                reached.append(f.read(24)[8:16] == salts)
            return salts, reached
    except OSError:
        return None, [False] * len(frames)      # no WAL


def _sync_wal(opened: _Opened, salts: bytes, pages: int) -> None:
    """In a thread: put the WAL on disk, at least its first `pages` pages.

    Best effort, as the checkpoint is, which writes and fsyncs the WAL again after a
    failure (`_mend_wal`).
    """
    sync = opened.wal_sync
    t0 = opened.flushing = monotonic()
    try:
        _fsync_wal(opened, sync.done[0] is None)
        sync.done = (salts, pages)
    except Exception as e:
        if isinstance(e, _FsyncFailed):
            logger.error(f"background fsync of {opened.path}-wal failed: {e}")
        else:
            logger.debug(f"background fsync of {opened.path}-wal failed: {e}")
    finally:
        opened.flushing = None
        took = monotonic() - t0
        _note_fsync_time(opened, took)
        opened.disk_fast = took <= _SLOW_DISK


def _start_sync(opened: _Opened, salts: bytes, pages: int) -> None:
    """Start `_sync_wal` for a WAL that has reached `pages` pages, or more.

    A thread of its own, for the reasons in `_in_own_thread`, and not a task:
    `for x in xs: await db.save(x)` never gives the loop back to start one.
    """
    while _wal_salts_at(opened.path, pages + _SYNC_FRAMES) == salts:
        pages += _SYNC_FRAMES
    thread = threading.Thread(
        target=_sync_wal, args=(opened, salts, pages), name="esuls-wal-sync",
    )
    try:
        thread.start()
    except RuntimeError:
        return                          # the interpreter is exiting
    opened.wal_sync.thread = thread


def _after_commit(file: _File, writer: _Writer) -> None:
    """Start a background checkpoint, or an fsync of the WAL, if it is long enough.

    Called on the loop after every commit on `writer`, still under the write lock. It
    must not fail: the write is committed.
    """
    try:
        rows = writer.dbapi.total_changes
    except sqlite3.Error:
        return                          # closed under us
    key, opened, here = file.path, writer.opened, file.here()
    opened.not_looked_at += rows - writer.rows
    writer.rows = rows
    if opened.not_looked_at < _LOOK_EVERY:
        return
    opened.not_looked_at = 0
    # From here on, not to miss the errors of the other processes (`_mend_wal`).
    _keep_wal_fd(opened)
    sync = opened.wal_sync
    synced_salts, synced = sync.done
    salts, (long, unsynced, unsynced_new) = _wal_reaches(
        key, _CHECKPOINT_FRAMES, synced + _SYNC_FRAMES, _SYNC_FRAMES,
    )
    if salts != synced_salts:           # the WAL has started over since
        synced, unsynced = 0, unsynced_new
    if (unsynced and salts is not None and not sync.running() and not writer.shares_fsync
            and opened.holed is None):          # else the next checkpoint does
        _start_sync(opened, salts, synced + _SYNC_FRAMES)
    if not long or (here.checkpoint is not None and not here.checkpoint.done()):
        return
    if monotonic() < opened.mend_after:
        return
    # The same WAL the last checkpoint left: a reader on an old snapshot keeps
    # it from starting over. Wait for as many new pages, not for every commit.
    last_salts, pages = opened.checkpointed
    if salts == last_salts and _wal_salts_at(key, pages + _CHECKPOINT_FRAMES) is None:
        return
    # Not through the loop's task factory: an eager one would run it here and now,
    # inside the write that is ending, and take that write's lock for its own.
    here.checkpoint = asyncio.Task(_run_checkpoint(file), loop=asyncio.get_running_loop())


def _checkpoint_file(
    path: str, writer: sqlite3.Connection | None = None,
) -> tuple[bytes | None, int]:
    """Checkpoint the file on a connection of its own; returns `_Opened.checkpointed`.

    With `writer`, the writer connection in the empty transaction that holds
    the write lock, the WAL is started over here as well (`_restart_wal`).
    """
    raw = sqlite3.connect(path, timeout=0, isolation_level=None)
    try:
        _, pages, copied = raw.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
    finally:
        raw.close()
    salts = _wal_salts_at(path, 1)
    if writer is not None and 0 < pages == copied and _restart_wal(writer):
        after = _wal_salts_at(path, 1)
        if after != salts:
            return after, 0
    return salts, max(pages, 0)


def _checkpoint_and_end(
    opened: _Opened, writer: sqlite3.Connection, lock: _WriteLock,
) -> tuple[bytes | None, int]:
    """`_checkpoint_file`, then the end of the writer's empty transaction, in
    this same thread. The loop may have stopped: a synchronous program goes from
    one `run_until_complete(db.save())` to the next, and the save that started
    the checkpoint had returned. The file stayed locked, for every process,
    until the loop ran again."""
    try:
        _mend_wal(opened)
        return _checkpoint_file(opened.path, writer)
    finally:
        _rollback_quietly(writer)
        lock.hand_over()


def _restart_wal(dbapi: sqlite3.Connection) -> bool:
    """Start the WAL over from its first page, in the checkpoint's thread.

    The first commit after a checkpoint does that, and fsyncs the WAL's new header:
    on the loop, it would stand still meanwhile. Here a commit that changes nothing
    (`user_version` written as it is) takes that fsync, under the same write lock.

    The empty transaction is begun again first: its snapshot is from before the
    checkpoint, and a writer on one never starts the WAL over. False when another
    program took the lock in between, or the WAL could not start over: the next
    commit does it then.
    """
    try:
        dbapi.execute("ROLLBACK")
        dbapi.execute("BEGIN IMMEDIATE")
    except sqlite3.Error:
        return False
    try:
        (version,) = dbapi.execute("PRAGMA user_version").fetchone()
        dbapi.execute(f"PRAGMA user_version = {int(version)}")
        dbapi.execute("COMMIT")
        return True
    except sqlite3.Error as e:
        _rollback_quietly(dbapi)
        if _io_error(e):
            raise               # the header's fsync failed: `_run_checkpoint` says so
        return False


async def _run_checkpoint(file: _File) -> None:
    """One checkpoint, in a thread, while this task holds both write locks: the
    asyncio one for this process, and an empty `BEGIN IMMEDIATE` on the writer for
    the others. The checkpoint itself needs a second connection: SQLite refuses one
    inside a write transaction. Whatever goes wrong, the next commits try again.
    """
    key, lock = file.path, file.here().lock
    loop = asyncio.get_running_loop()
    opened, cancelled = file.opened, False
    try:
        async with lock:
            if file.opened.reader is None:
                return                  # closed meanwhile, and `close()` checkpoints
            writer = lock.writer()
            dbapi, opened = writer.dbapi, writer.opened
            await _begin_immediate(lock, dbapi, loop.time() + _WRITE_LOCK_TIMEOUT)
            if _wal_salts_at(key, _CHECKPOINT_FRAMES) is None:
                _rollback_quietly(dbapi)
                return                  # another event loop or process has done it
            fut = None
            try:
                fut = _in_own_thread(_checkpoint_and_end, opened, dbapi, lock)
                cancelled = await _wait_out(fut) is not None
            except BaseException as e:
                if isinstance(e, _CTRL_C):
                    _wait_for_threads_of(loop)
                if fut is None and lock.connected:      # no thread has ended the transaction
                    _rollback_quietly(dbapi)
                raise
            opened.checkpointed = fut.result()
    except Exception as e:
        if _io_error(e) or isinstance(e, _FsyncFailed):
            # SQLite fsyncs the WAL before a checkpoint: an I/O error there is
            # an fsync that failed, and was then seen by no esuls round.
            opened.holed = e
            file.distrust(opened, e)
            logger.error(f"checkpoint of {key} failed: {e}")
        else:
            logger.debug(f"background checkpoint of {key} skipped: {e}")
    if cancelled:                       # `asyncio.run()` does, as soon as the write is over
        raise asyncio.CancelledError()
