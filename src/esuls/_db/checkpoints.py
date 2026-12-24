"""The WAL: copied back into the file, and fsynced between one commit and another,
in a thread.
"""
import asyncio
import sqlite3
import threading
from pathlib import Path
from time import monotonic
from typing import Optional, TYPE_CHECKING

from loguru import logger

from .errors import _io_error
from .threads import _in_own_thread, _wait_out
from .state import _db_loop_state, _db_state_guard, _engines_by_path
from .connections import (
    _CHECKPOINT_FRAMES, _WRITE_LOCK_TIMEOUT, _needs_shared_fsync, _rollback_quietly,
    _writer_dbapi,
)
from .fsync import (
    _SLOW_DISK, _disk_fast, _flushing, _fsync_failed, _fsync_wal, _note_fsync_time,
    _wrote_much,
)
from .locks import _begin_immediate, _write_lock

if TYPE_CHECKING:
    from .locks import _WriteLock


# ─── checkpoints leave the event loop ────────────────────────────────────
#
# A checkpoint copies the WAL back into the database file and fsyncs both.
# SQLite runs it by itself inside the COMMIT that takes the WAL past 1000
# pages, and under synchronous=NORMAL that COMMIT runs on the event loop:
# measured, ~20 stalls a second of 10 to 26 ms each under steady writes.
#
# So the writer's automatic checkpoint is moved out of the way (a backstop, see
# `_CHECKPOINT_BACKSTOP`) and esuls starts its own, in a thread, HOLDING THE
# FILE'S WRITE LOCK: writers queue as they do behind
# any other write, reads and everything else go on. Running it beside the
# writers instead would be faster, and is rejected for two reasons:
#
#   * SQLite up to 3.51.2 (3.50.7 and 3.44.6 have the fix) can corrupt the
#     file when a commit resets the WAL at the instant a checkpoint starts on
#     another connection: https://sqlite.org/wal.html#walresetbug. Under the
#     write lock no process can commit, so it cannot happen. The same goes for
#     `AsyncDB.checkpoint()`, which ran beside the writers up to 0.30.0: with
#     a commit made in the ~130 instructions it takes, 3.51.2 lost 124 of 200
#     rows, `integrity_check` still "ok".
#   * under steady writes there would always be pages it had not copied yet, so
#     the WAL could never start over and would grow without limit.
#
# Under synchronous=NORMAL a checkpoint does one more thing: it is the only
# moment SQLite fsyncs the WAL, so a power cut undoes the transactions
# confirmed since the last one. That is why the two lengths below are apart:
# checkpoints are rare, because they stop the writers, and the WAL goes to the
# disk as often as ever, in a thread and WITHOUT the write lock (`_sync_wal`).
# Measured, 64 tasks writing trades: at most 372 of them at risk with both at
# 1000 pages, 1,285 with both at 4000, 394 like this. synchronous=FULL needs
# none of it: there every commit waits for its own fsync.


# Pages added to the WAL that start an fsync of it, under synchronous=NORMAL.
_SYNC_FRAMES = 1000


# Rows written between two looks at the WAL. A look costs ~15 µs, half a point
# write; a row adds a handful of pages (its own, and one per index).
_LOOK_EVERY = 32


class _Checkpoints:
    """The background checkpoints of one file, in one event loop."""
    __slots__ = ("rows", "task", "last")

    def __init__(self):
        # The writer's `total_changes` at the last look; the first write looks.
        self.rows: Optional[int] = None
        self.task: "Optional[asyncio.Task]" = None
        # (salts, pages) of the WAL at the end of the last checkpoint.
        self.last: "tuple[Optional[bytes], int]" = (None, 0)


class _WalSync:
    """The background fsyncs of one file's WAL, in this process.

    Not per event loop: with an `asyncio.run()` around each write, every new
    loop would find a WAL it knows nothing about and fsync it again.
    """
    __slots__ = ("thread", "done")

    def __init__(self):
        self.thread: "Optional[threading.Thread]" = None
        # (salts, pages) of the WAL that the last fsync put on disk.
        self.done: "tuple[Optional[bytes], int]" = (None, 0)

    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()


_wal_syncs: "dict[str, _WalSync]" = {}


def _wal_salts_at(path: str, frame: int) -> Optional[bytes]:
    """The salts of the current WAL if it has reached `frame` pages, else None."""
    salts, (reached,) = _wal_reaches(path, frame)
    return salts if reached else None


def _wal_reaches(path: str, *frames: int) -> "tuple[Optional[bytes], list[bool]]":
    """The salts of the current WAL, and whether it has reached each of `frames` pages.

    The size of the -wal file does not tell: SQLite starts over from its
    beginning after a checkpoint and never shrinks it. Every restart changes
    the salts in the file's header, and each page written since carries the
    same ones, so the page number `frame` belongs to the current WAL only if
    its salts match (https://sqlite.org/fileformat2.html#walformat).

    A plain `open()` is safe here, unlike on the database file (see
    `_ensure_wal`): SQLite holds no locks on the -wal.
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


def _sync_wal(sync: _WalSync, path: str, salts: bytes, pages: int) -> None:
    """In a thread: put the WAL on disk, at least its first `pages` pages.

    Best effort, as the checkpoint is, which fsyncs the WAL again. A failure is
    tried again at the next look.
    """
    t0 = _flushing[path] = monotonic()
    try:
        _fsync_wal(path, sync.done[0] is None)
        sync.done = (salts, pages)
    except Exception as e:
        logger.debug(f"background fsync of {path}-wal failed: {e}")
    finally:
        _flushing.pop(path, None)
        took = monotonic() - t0
        _note_fsync_time(path, took)
        if took > _SLOW_DISK:
            _disk_fast.discard(path)
        else:
            _disk_fast.add(path)


def _start_sync(sync: _WalSync, path: str, salts: bytes, pages: int) -> None:
    """Start `_sync_wal` for a WAL that has reached `pages` pages, or more.

    A thread of its own, for the reasons in `_in_own_thread`, and not a task:
    `for x in xs: await db.save(x)` never gives the loop back to start one.
    """
    while _wal_salts_at(path, pages + _SYNC_FRAMES) == salts:
        pages += _SYNC_FRAMES
    thread = threading.Thread(
        target=_sync_wal, args=(sync, path, salts, pages), name="esuls-wal-sync",
    )
    try:
        thread.start()
    except RuntimeError:
        return                          # the interpreter is exiting
    sync.thread = thread


def _after_commit(db_path: Path, dbapi) -> None:
    """Start a background checkpoint, or an fsync of the WAL, if the commits so
    far made it long enough.

    Called on the loop after every commit on the writer connection `dbapi`,
    still under the write lock. It must not fail: the write is committed.
    """
    try:
        rows = dbapi.total_changes
    except sqlite3.Error:
        return                          # closed under us by another AsyncDB's `close()`
    checkpoints = _db_loop_state()["checkpoints"]
    key = str(db_path)
    cp = checkpoints.get(key)
    if cp is None:
        cp = checkpoints[key] = _Checkpoints()
    if cp.rows is not None and 0 <= rows - cp.rows < _LOOK_EVERY and key not in _wrote_much:
        return
    cp.rows = rows
    _wrote_much.discard(key)
    sync = _wal_syncs.get(key)
    if sync is None:
        sync = _wal_syncs[key] = _WalSync()
    synced_salts, synced = sync.done
    salts, (long, unsynced, unsynced_new) = _wal_reaches(
        key, _CHECKPOINT_FRAMES, synced + _SYNC_FRAMES, _SYNC_FRAMES,
    )
    if salts != synced_salts:           # the WAL has started over since
        synced, unsynced = 0, unsynced_new
    if unsynced and not sync.running() and not _needs_shared_fsync(db_path):
        _start_sync(sync, key, salts, synced + _SYNC_FRAMES)
    if not long or (cp.task is not None and not cp.task.done()):
        return
    # The same WAL the last checkpoint left: a reader on an old snapshot keeps
    # it from starting over. Wait for as many new pages, not for every commit.
    last_salts, pages = cp.last
    if salts == last_salts and _wal_salts_at(key, pages + _CHECKPOINT_FRAMES) is None:
        return
    # Not through the loop's task factory: an eager one runs it here and now,
    # inside the write that is ending, whose lock it took for its own; and its
    # transaction on the shared writer met another loop's (the audit of 0.30.0:
    # transactions of the other loop committed in part).
    cp.task = asyncio.Task(_run_checkpoint(cp, db_path), loop=asyncio.get_running_loop())


def _checkpoint_file(path: str, writer=None) -> "tuple[Optional[bytes], int]":
    """Checkpoint the file on a connection of its own; returns `_Checkpoints.last`.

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


def _checkpoint_and_end(path: str, writer, lock: "_WriteLock") -> "tuple[Optional[bytes], int]":
    """`_checkpoint_file`, then the end of the writer's empty transaction, in
    this same thread. The loop may have stopped: a synchronous program goes from
    one `run_until_complete(db.save())` to the next, and the save that started
    the checkpoint had returned. The file stayed locked, for every process,
    until the loop ran again (the audit of 0.30.0)."""
    try:
        return _checkpoint_file(path, writer)
    finally:
        _rollback_quietly(writer)
        lock.baton.lend(lock)


def _restart_wal(dbapi) -> bool:
    """Start the WAL over from its first page, in the checkpoint's thread.

    After a checkpoint has copied the whole WAL into the file, the next commit
    writes from the WAL's beginning again, and SQLite first fsyncs the WAL's
    new header: that commit ran on the event loop, and the loop stood still
    for the fsync, 0.3-1.5 s on a CI runner's disk (12,000 saves, 5 of them).
    Here a commit that changes nothing (`user_version` written as it is) takes
    that fsync instead, under the same write lock.

    The empty transaction is restarted first: its snapshot is from before the
    checkpoint, and a writer on one never starts the WAL over. False when
    another program took the lock in between (busy_timeout is 0) or the WAL
    could not start over; the next commit does it then, as before.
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


async def _run_checkpoint(cp: _Checkpoints, db_path: Path) -> None:
    """One checkpoint, in a thread, while this task holds the write lock.

    Both write locks: the asyncio one for this loop's writers, and an empty
    `BEGIN IMMEDIATE` on the writer for every other process. The checkpoint
    itself needs a second connection, as SQLite refuses one inside a write
    transaction. Best effort: whatever goes wrong, the next commits try again.
    """
    state = _db_loop_state()
    key = str(db_path)
    loop = asyncio.get_running_loop()
    lock = _write_lock(state, key)
    try:
        async with lock:
            with _db_state_guard:
                pair = _engines_by_path.get(key)
            if pair is None:
                return                  # closed meanwhile, and `close()` checkpoints
            dbapi = _writer_dbapi(pair[0])
            await _begin_immediate(
                db_path, pair[0], dbapi, loop.time() + _WRITE_LOCK_TIMEOUT
            )
            try:
                fut = _in_own_thread(_checkpoint_and_end, key, dbapi, lock)
            except BaseException:       # no thread to end the transaction
                _rollback_quietly(dbapi)
                raise
            cancelled = await _wait_out(fut)
            if cancelled:
                fut.exception()         # retrieved: the cancellation wins
                raise asyncio.CancelledError()
            cp.last = fut.result()
    except Exception as e:
        if _io_error(e):
            # SQLite fsyncs the WAL before a checkpoint: an I/O error there
            # is an fsync that failed, and was then seen by no esuls round
            # (found re-running the audit on 0.27.0).
            _fsync_failed.setdefault(key, e)
            logger.error(f"checkpoint of {key} failed: {e}")
        else:
            logger.debug(f"background checkpoint of {key} skipped: {e}")
