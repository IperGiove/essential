"""`AsyncDB`: opening the file, closing it, checkpoints.
"""
import asyncio
import atexit
import contextlib
import ctypes
import functools
import os
import sqlite3
import urllib.parse
from collections.abc import Callable
from time import monotonic, sleep
from types import TracebackType
from typing import Any, Self

from loguru import logger
from sqlalchemy import text
from sqlalchemy.engine import Engine

from .block import ConnLike
from .connections import _WRITE_LOCK_TIMEOUT, _has_wal_reset_bug, _open_reader, _rollback_quietly
from .errors import _io_error
from .files import _kept, _Opened
from .fsync import (
    _drop_wal_fd,
    _fsync_error,
    _FsyncRounds,
    _learn_of_a_failure,
    _mend_apart,
    _mend_wal,
)
from .locks import _ensure_wal, _inside_its_own_transaction, _open_write, _transaction_here
from .migrations import _discover_migrations
from .models import SchemaType
from .moves import _forget_moves
from .old_json import _end_date_checks
from .schema import _Schema
from .state import _db_state_guard, _refuse_if_open_in_the_parent, _this_loop
from .threads import _in_own_thread, _own_thread_to_the_end, _step_if_due, _wait_out

# How long `close()` waits for a reader that keeps the WAL from being emptied, when an
# fsync has failed.
_PATIENCE = 5.0

# How long a checkpoint asked for waits for the readers, with the write lock held: the
# writes of other processes wait for it, and give up after 30 s.
_CHECKPOINT_WAIT = 10.0


class _Lifecycle(_Schema[SchemaType]):
    """Opening the file, closing it, and the checkpoints asked for."""

    async def _ensure_open(self) -> Engine:
        """`_opened()`, for a read, which does it first, also of looking at its arguments:
        how a column compares depends on what the file has (see `_before_sql`), and a loop
        of calls that are refused is to give the loop its steps too."""
        await _step_if_due()
        return await self._opened()

    async def _opened(self) -> Engine:
        """Open the file, and make its table ready, if need be; returns the readers'
        engine. Else it awaits nothing: a write is to take its place among the others.
        """
        if self._reader is None:
            _refuse_if_open_in_the_parent(self._path_str)
            await _ensure_wal(self._file)       # before the first connection opens it
            self._reader = _open_reader(self._file)
            with _db_state_guard:
                self._file.users.add(self)
            if not self._schema_ready:
                await self._ensure_schema_initialized()
            # A table made ready inside a transaction, by an instance that
            # had not opened the file: its dates are looked at now that it has.
            self._check_dates_once()
        elif not self._schema_ready:
            await self._ensure_schema_initialized()
        # None if another task closed it meanwhile.
        return self._reader or await self._opened()

    # ──────────────── lifecycle ────────────────

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def close(self) -> None:
        """Let the file go; the last AsyncDB on it also closes its connections.

        They are one per FILE: closed by one instance, they would go from under the
        others' transactions. Instances never closed count as in use until they are
        garbage collected.

        The last one lets the writes in flight end first: those queued, a checkpoint
        under way, any transaction, the fsyncs waited for. Then, in a thread, PRAGMA
        optimize and a checkpoint. Inside this AsyncDB's own write `transaction()` it
        would wait for the block to end, so it fails.

        A second call does nothing. The next operation opens the file again.
        """
        file, key = self._file, self._path_str
        here = file.here()
        with _db_state_guard:
            users = set(file.users)
        if not users - {self} and (
            here.owner is asyncio.current_task() or _transaction_here(key)
        ):
            # The last user, which would wait for the lock. Before anything
            # changes: it took the instance off the file's users, then refused.
            raise RuntimeError(
                f"close() of {key} inside a write transaction() on it, or a task "
                f"it started, would wait for the transaction to end: close after the block"
            )
        self._reader = None
        self._schema_ready = False
        with _db_state_guard:
            file.opened.ready.discard(self._db_key)
            file.users.discard(self)
            if file.users:
                return                  # another AsyncDB still uses the file
        await _end_date_checks(file.opened)
        checkpoint, here.checkpoint = here.checkpoint, None
        if checkpoint is not None:
            await asyncio.wait((checkpoint,))
        lock = here.lock
        await lock.acquire_from_block()
        try:
            if file.users:
                return                  # an AsyncDB started using it meanwhile
            rounds, here.fsyncs = here.fsyncs, _FsyncRounds()
            if rounds.task is not None:
                await asyncio.wait((rounds.task,))
            rounds.thread.stop()
            _forget_moves(file)
            lock.leave_to_the_next()    # `_dispose` closes it, in its thread
            here.drop_read_conn()
            was = file.shut()
            if was.reader is not None:
                await self._dispose(was, was.reader)
            else:
                file.let_go()
        finally:
            lock.release()
            _this_loop().forget(file)
        if was.reader is None and file.disposed is not None and not file.disposed.is_set():
            # Another loop is closing it: until it has done, the rows may be in the -wal
            # alone, and the file open.
            if not await self._off_loop(functools.partial(
                    file.disposed.wait, _WRITE_LOCK_TIMEOUT + _PATIENCE)):
                logger.warning(f"{key} closed, but another event loop is still closing it")

    async def _dispose(self, was: _Opened, reader: Engine) -> None:
        """All of it in the thread: a cancelled `close()` does not wait for what follows."""
        # Mark disposed BEFORE the actual dispose so a finalizer racing
        # against close() (rare but possible if GC kicks in mid-method)
        # sees the flag set and skips the warning.
        assert was.marker is not None
        was.marker.disposed = True

        loop = asyncio.get_running_loop()

        def _teardown() -> None:
            first, emptied = None, False
            try:
                was.wal_sync.wait()             # it has the -wal open
                self._file.let_go_in_other_loops(loop, was)
                _learn_of_a_failure(was)
                if (hole := was.holed) is not None:
                    self._file.tell_of_hole(hole)
                    first = _mend_apart(was, _PATIENCE)
                    if was.holed is None:
                        self._file.mended(hole)
                # The last connection closed moves the WAL into the file; here no loop
                # waits for it. There are no new ones: the file is shut.
                while was.spare:
                    was.spare.pop().close()
                _drop_wal_fd(was)
                with contextlib.suppress(Exception):
                    reader.dispose()
                emptied = was.holed is None and _empty()
            finally:
                if first is not None:
                    first.setconfig(
                        sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, was.holed is not None)
                    first.close()
                if was.holed is not None:
                    self._file.left_holed(was, was.holed)
                if emptied:
                    self._file.trust(was)
                elif self._file.fsync_failed is not None:
                    # What the failed fsync may have lost is still only in the -wal, and
                    # would be read back on reopening.
                    logger.error(
                        f"{self._path_str} closed after an fsync failed, but its -wal could "
                        f"not be emptied (another process reads it, or the disk fails): no "
                        f"write will be confirmed as durable until a close() that can"
                    )
                self._file.let_go()
                was.disposed.set()

        def _empty() -> bool:
            # On a connection of its own, the others closed: TRUNCATE needs that.
            # PRAGMA optimize too: on the writer it would run in a transaction,
            # rolled back with its statistics. A new connection has run no queries,
            # hence 0x10002: look at every table. `mode=rw`: a file deleted
            # meanwhile is not created again, empty.
            uri = "file:" + urllib.parse.quote(self._path_str) + "?mode=rw"
            try:
                # A reader keeps the WAL from being emptied, perhaps for long (a stream()
                # left open). Worth waiting for after an fsync failed (`_File.fsync_failed`).
                patience = _PATIENCE if self._file.fsync_failed is not None else 1.0
                raw = sqlite3.connect(uri, uri=True, timeout=patience)
            except sqlite3.Error as e:
                logger.debug(f"close(): {self.db_path} not reopened: {e}")
                return not os.path.exists(self._path_str)       # deleted: nothing left in it
            try:
                try:
                    # Not a checkpoint of its own after committing the
                    # statistics: beside other processes' commits it can meet
                    # the WAL-reset bug. The next line's takes the write lock.
                    raw.execute("PRAGMA wal_autocheckpoint=0")
                    raw.execute("PRAGMA analysis_limit=400")
                    raw.execute("PRAGMA optimize=0x10002")
                except sqlite3.Error as e:
                    logger.debug(f"close(): PRAGMA optimize skipped: {e}")
                if not _has_wal_reset_bug(sqlite3.sqlite_version_info):
                    # With a timeout SQLite waits for the readers holding the write
                    # lock, and every writer with it. So it does not wait, and is
                    # asked again.
                    raw.execute("PRAGMA busy_timeout=0")
                    until = monotonic() + (patience if patience > 1 else 0.1)
                    while monotonic() < until:
                        if raw.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0:
                            return True
                        sleep(0.02)
                    return False
                return raw.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
            except sqlite3.Error as e:
                logger.debug(f"close(): wal_checkpoint skipped: {e}")
                if _io_error(e):
                    was.holed = e
                    raw.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
                return False
            finally:
                raw.close()

        await self._off_loop(_teardown)

    @staticmethod
    async def _off_loop(fn: Callable[[], Any]) -> Any:
        """In a thread of its own: those of the loop's pool may all be waiting for this
        very `close()`."""
        try:
            fut = _in_own_thread(fn, outlives=True)
        except RuntimeError:
            return fn()                 # interpreter exiting (atexit): no new threads
        cancelled = await _wait_out(fut)
        if cancelled is not None:
            raise asyncio.CancelledError(*cancelled.args)
        return fut.result()

    async def checkpoint(self, mode: str = "PASSIVE") -> tuple[int, int, int]:
        """Run `PRAGMA wal_checkpoint(<mode>)`. Returns (busy, log, checkpointed).

        It queues for the file's write lock like `save_batch()`: behind the writes of its
        own event loop for as long as they last, and writers wait while it runs: beside
        them, SQLite up to 3.51.2 could lose committed rows (see `_CHECKPOINT_FRAMES`).
        Inside a `transaction()` of its own the lock is already held.

        On a connection of its own: SQLite refuses a checkpoint inside a write
        transaction. PASSIVE runs beside an empty one on the writer, for which it waits
        30 s if another loop or process writes, and then raises "database is locked". The
        other modes take SQLite's write lock by themselves, and hold it while they wait for
        the readers: for the one and the others up to `_CHECKPOINT_WAIT`, then `busy` is 1.
        """
        await self._ensure_open()               # makes the file, if it is not there
        if mode not in ("PASSIVE", "FULL", "RESTART", "TRUNCATE"):
            raise ValueError(f"Invalid checkpoint mode: {mode!r}")
        opened = self._file.opened

        def _run() -> tuple[int, int, int]:
            raw = sqlite3.connect(self._path_str, timeout=_CHECKPOINT_WAIT)
            try:
                row = raw.execute(f"PRAGMA wal_checkpoint({mode})").fetchone()
                return tuple(row) if row else (0, 0, 0)
            except sqlite3.Error as e:
                if _io_error(e):
                    opened.holed = e
                raise
            finally:
                raw.close()

        if _inside_its_own_transaction(self._file):
            if opened.holed is not None:        # other tasks of the block may be writing
                raise _fsync_error(self._path_str, opened.holed)
            return await _own_thread_to_the_end(_run)
        deadline = asyncio.get_running_loop().time() + _WRITE_LOCK_TIMEOUT
        lock = self._file.here().lock
        await lock.acquire_from_block()
        try:
            if mode == "PASSIVE" or opened.holed is not None:
                _, dbapi = await _open_write(lock, deadline)
                try:
                    try:
                        await _own_thread_to_the_end(_mend_wal, opened)
                    except OSError as e:
                        raise _fsync_error(self._path_str, e) from e
                    if mode == "PASSIVE":
                        return await _own_thread_to_the_end(_run)
                finally:
                    _rollback_quietly(dbapi)
            return await _own_thread_to_the_end(_run)
        finally:
            lock.release()

    async def _before_sql(self, conn: ConnLike | None) -> None:
        """For a write: the table made ready, before a filter is written. How a
        column compares depends on what the file has (`_drift_of_types`). As the
        first use of a table with its numbers in TEXT, `delete_many(c__lt=50)`
        compared text: of 9, 10 and 100 it deleted 10 and 100."""
        if conn is None:
            await self._opened()
        else:
            await self._ready_on(conn, turn=False)      # `_write` waits

    async def list_migrations(self) -> list[dict[str, Any]]:
        """The migrations next to this db: `{version, description, source, applied}`.

        The pending ones are applied at the first use of the file, this one too. One added
        while the file is in use is not applied until another table is first used, or the
        file is opened again. To look at the files alone: `discover_migrations(path)`.
        """
        if not self.migrations_dir.is_dir():
            return []
        migs = _discover_migrations(self.migrations_dir)
        if not migs:
            return []
        # A read: on the reader, so it neither takes nor waits for the write lock.
        reader = await self._ensure_open()
        with reader.connect() as conn:
            current = (conn.execute(text("PRAGMA user_version"))).scalar() or 0
        return [
            {
                "version": m.version,
                "description": m.description,
                "source": m.source.name,
                "applied": m.version <= current,
            }
            for m in migs
        ]


@atexit.register
def _mend_at_exit() -> None:
    """The interpreter closes the connections that `close()` has not, and the last one of
    a file moves the WAL into it.

    If it cannot be written again, one of ours stays open for good, and no other is the
    last. The others cannot be told not to move it: `setconfig()` waits for a statement
    of another thread without letting go of the GIL, which that may need to end."""
    for opened in [file.opened for file in list(_kept)]:
        if opened.holed is None:
            continue
        mine = _mend_apart(opened, 1.0)
        if mine is None:
            continue
        if opened.holed is None:
            mine.close()
        else:
            ctypes.pythonapi.Py_IncRef(ctypes.py_object(mine))
