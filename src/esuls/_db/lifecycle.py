"""`AsyncDB`: opening the file, closing it, checkpoints.
"""
import asyncio
import contextlib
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
from .files import _Opened
from .fsync import _drop_wal_fd, _FsyncRounds
from .locks import _ensure_wal, _inside_its_own_transaction, _open_write, _transaction_here
from .migrations import _discover_migrations
from .models import SchemaType
from .moves import _forget_moves
from .old_json import _end_date_checks
from .schema import _Schema
from .state import _db_state_guard, _refuse_if_open_in_the_parent, _this_loop
from .threads import _YIELD_EVERY, _own_thread_to_the_end, _wait_out, _yielded

# How long `close()` waits for a reader that keeps the WAL from being emptied, when an
# fsync has failed.
_PATIENCE = 5.0


class _Lifecycle(_Schema[SchemaType]):
    """Opening the file, closing it, and the checkpoints asked for."""

    async def _ensure_open(self) -> Engine:
        """Open the file, and make its table ready, if need be; returns the readers'
        engine.

        Here the loop gets a step every `_YIELD_EVERY`: point reads and writes await
        nothing, so `for x in xs: await db.save(x)` would hold it to the end.
        """
        now = monotonic()
        if now - _yielded.t > _YIELD_EVERY:
            _yielded.t = now
            await asyncio.sleep(0)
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
        return self._reader or await self._ensure_open()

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
            others = [db for db in file.users if db is not self]
        if not others and (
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
        if here.queue.task is not None:
            await asyncio.wait((here.queue.task,))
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
            if was.reader is not None and await self._dispose(was, was.reader):
                file.trust(was)
            elif was.reader is not None and file.fsync_failed is not None:
                # A reader of another process: what the failed fsync may have lost is
                # still only in the -wal, and would be read back on reopening.
                logger.error(
                    f"{key} closed after an fsync failed, but another process reads it "
                    f"and its -wal could not be emptied: no write will be confirmed as "
                    f"durable until a close() that can"
                )
            file.let_go()
        finally:
            lock.release()
        _this_loop().forget(file)
        if was.reader is None and file.disposed is not None and not file.disposed.is_set():
            # Another loop is closing it: until it has done, the rows may be in the -wal
            # alone, and the file open.
            await self._off_loop(functools.partial(
                file.disposed.wait, _WRITE_LOCK_TIMEOUT + _PATIENCE))

    async def _dispose(self, was: _Opened, reader: Engine) -> bool:
        """Whether the WAL was emptied into the file."""
        # Mark disposed BEFORE the actual dispose so a finalizer racing
        # against close() (rare but possible if GC kicks in mid-method)
        # sees the flag set and skips the warning.
        assert was.marker is not None
        was.marker.disposed = True

        loop = asyncio.get_running_loop()

        def _teardown() -> bool:
            try:
                return _empty()
            finally:
                was.disposed.set()

        def _empty() -> bool:
            was.wal_sync.wait()                 # it has the -wal open
            self._file.let_go_in_other_loops(loop, was)
            _drop_wal_fd(was)
            with contextlib.suppress(Exception):
                reader.dispose()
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
                return False
            finally:
                raw.close()

        return await self._off_loop(_teardown)

    @staticmethod
    async def _off_loop(fn: Callable[[], bool]) -> bool:
        try:
            fut = asyncio.get_running_loop().run_in_executor(None, fn)
        except RuntimeError:
            return fn()                 # interpreter exiting (atexit): no new threads
        if await _wait_out(fut):
            raise asyncio.CancelledError()
        return fut.result()

    async def checkpoint(self, mode: str = "PASSIVE") -> tuple[int, int, int]:
        """Run `PRAGMA wal_checkpoint(<mode>)`. Returns (busy, log, checkpointed).

        It queues for the file's write lock like a write, for up to 30 s, and writers
        wait while it runs: beside them, SQLite up to 3.51.2 could lose committed rows
        (see `_CHECKPOINT_FRAMES`). Inside a `transaction()` of its own the lock is
        already held.

        On a connection of its own: SQLite refuses a checkpoint inside a write
        transaction. PASSIVE runs beside an empty one on the writer; the other modes
        take SQLite's write lock by themselves, and give up at once if a reader is in
        their way. They are asked again, for up to 30 s: SQLite waits for the reader with
        the write lock held, and the writes of other processes failed with it.
        """
        if mode not in ("PASSIVE", "FULL", "RESTART", "TRUNCATE"):
            raise ValueError(f"Invalid checkpoint mode: {mode!r}")
        await self._ensure_open()               # makes the file, if it is not there

        def _run() -> tuple[int, int, int]:
            raw = sqlite3.connect(self._path_str, timeout=30.0 if mode == "PASSIVE" else 0)
            try:
                row = raw.execute(f"PRAGMA wal_checkpoint({mode})").fetchone()
                return tuple(row) if row else (0, 0, 0)
            finally:
                raw.close()

        if _inside_its_own_transaction(self._file):
            return await _own_thread_to_the_end(_run)
        deadline = asyncio.get_running_loop().time() + _WRITE_LOCK_TIMEOUT
        lock = self._file.here().lock
        pause = 0.01
        while mode != "PASSIVE":
            await lock.acquire_from_block()
            try:
                done = await _own_thread_to_the_end(_run)
            finally:
                lock.release()
            if not done[0] or asyncio.get_running_loop().time() > deadline:
                return done
            await asyncio.sleep(pause)
            pause = min(pause * 1.5, 0.5)
        await lock.acquire_from_block()
        try:
            _, dbapi = await _open_write(lock, deadline)
            try:
                return await _own_thread_to_the_end(_run)
            finally:
                _rollback_quietly(dbapi)
        finally:
            lock.release()

    async def _before_sql(self, conn: ConnLike | None = None) -> None:
        """The table made ready, before a filter or an ordering is written: how a
        column compares depends on what the file has (`_drift_of_types`). As the
        first use of a table with its numbers in TEXT, `delete_many(c__lt=50)`
        compared text: of 9, 10 and 100 it deleted 10 and 100."""
        if conn is None:
            await self._ensure_open()
        else:
            await self._ready_on(conn)

    async def list_migrations(self) -> list[dict[str, Any]]:
        """The migrations next to this db: `{version, description, source, applied}`.

        The pending ones are applied at first use, so here they are normally all
        applied. To look at the files alone: `discover_migrations(path)`.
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
