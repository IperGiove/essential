"""`AsyncDB`: opening the file, closing it, checkpoints.
"""
import asyncio
import os
import sqlite3
import urllib.parse
from time import monotonic, sleep
from types import TracebackType
from typing import TYPE_CHECKING, Any, Self

from loguru import logger
from sqlalchemy import text
from sqlalchemy.engine import Engine

from .checkpoints import _Checkpoints
from .connections import (
    _WRITE_LOCK_TIMEOUT,
    _get_engines,
    _has_wal_reset_bug,
    _rollback_quietly,
    _Writer,
)
from .fsync import _drop_wal_fd, _FsyncRounds
from .locks import (
    _ensure_wal,
    _inside_its_own_transaction,
    _open_write,
    _transaction_here,
    _WriteLock,
)
from .migrations import _discover_migrations
from .models import SchemaType
from .moves import _forget_moves
from .old_json import _end_date_checks
from .schema import _Schema
from .state import _db_state_guard, _refuse_if_open_in_the_parent, _this_loop
from .threads import _YIELD_EVERY, _own_thread_to_the_end, _wait_out, _yielded

if TYPE_CHECKING:
    from .block import ConnLike
    from .files import _Opened


class _Lifecycle(_Schema[SchemaType]):
    """Opening the file, closing it, and the checkpoints asked for."""

    async def _get_write_lock(self) -> _WriteLock:
        """Return the per-loop, per-db-path write lock.

        Still an `asyncio.Lock` and still per-loop, because that is the one
        thing a synchronous engine does NOT make unnecessary. A single
        statement no longer needs it — it runs inline with no await inside, so
        the loop cannot interleave two of them — but `transaction()` yields to
        caller code that awaits, and that is where writers must queue.
        """
        return self._file.here().lock

    async def _ensure_engines(self) -> tuple[_Writer, Engine]:
        """Get/create the (writer, reader) pair; run schema init if needed.

        Every call starts here, and here the loop gets a step every
        `_YIELD_EVERY`: point reads and writes run inline without awaiting
        anything, so `for x in xs: await db.save(x)` held the loop for as long
        as the list lasted, 1.5 s for 20,000.
        """
        now = monotonic()
        if now - _yielded.t > _YIELD_EVERY:
            _yielded.t = now
            await asyncio.sleep(0)
        if self._engines is None:
            _refuse_if_open_in_the_parent(self._path_str)
            await _ensure_wal(self._file)       # before the first connection opens it
            self._engines = _get_engines(self._file)
            with _db_state_guard:
                self._file.users.add(self)
            if not self._schema_ready:
                await self._ensure_schema_initialized()
            # A table made ready inside a transaction, by an instance without
            # engines then: its dates are looked at now that it has them.
            self._check_dates_once()
            return self._engines
        if not self._schema_ready:
            await self._ensure_schema_initialized()
        return self._engines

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

        The connections are one per FILE, shared by every AsyncDB on it, so
        closing one instance while another is in use leaves them alone: a
        request doing `async with AsyncDB(...)` must not dispose the writer
        under another instance's transaction or batch. Instances never closed
        count as in use until they are garbage collected.

        The last one runs PRAGMA optimize + checkpoint, then disposes both
        engines. First it lets the writes in flight end: point writes still
        queued on this loop are committed, a checkpoint under way is waited
        for, and the write lock is taken, so no transaction, batch or other
        event loop is writing; then the fsyncs durable commits are waiting for
        are run. The rest runs in a thread: it fsyncs, and it can wait for
        another process inside SQLite. Closing inside this AsyncDB's own
        write `transaction()` would wait for the block to end, so it fails.

        Idempotent — a second call is a no-op. The `initialized` flag is
        cleared too so the next operation re-runs schema init against fresh
        engines.

        Flips each engine's `_EngineDisposalMarker.disposed` flag BEFORE
        calling `dispose()` so the GC finalizer, when it later fires,
        recognises this as a clean teardown and does NOT emit the
        "engine GC'd without close" `ResourceWarning`.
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
        self._engines = None
        self._schema_ready = False
        with _db_state_guard:
            file.opened.ready.discard(self._db_key)
            file.users.discard(self)
            if file.users:
                return                  # another AsyncDB still uses the file
        await _end_date_checks(file.opened)
        if here.queue.task is not None:
            await asyncio.wait((here.queue.task,))
        cp, here.checkpoints = here.checkpoints, _Checkpoints()
        if cp.task is not None:
            await asyncio.wait((cp.task,))
        lock = here.lock
        async with lock:
            if file.users:
                return                  # an AsyncDB started using it meanwhile
            rounds, here.fsyncs = here.fsyncs, _FsyncRounds()
            if rounds.task is not None:
                await asyncio.wait((rounds.task,))
            rounds.thread.stop()
            _forget_moves(file)
            lock.turn.drop()
            lock.turn.end()
            lock.thread.stop()          # idle: its jobs run under this lock
            here.drop_read_conn()
            was = file.shut()
            if was.engines is not None and await self._dispose(was, *was.engines):
                file.fsync_failed = None
            elif was.engines is not None and file.fsync_failed is not None:
                # A reader of another process: what the failed fsync may have
                # lost is still only in the -wal, and the writes confirmed
                # after reopening went with it.
                logger.error(
                    f"{key} closed after an fsync failed, but another process reads it "
                    f"and its -wal could not be emptied: no write will be confirmed as "
                    f"durable until a close() that can"
                )
            lock.turn.close()
            file.let_go()
        if not here.in_use():
            _this_loop().files.pop(file, None)

    async def _dispose(self, was: _Opened, writer: _Writer, reader: Engine) -> bool:
        """Whether the WAL was emptied into the file."""
        # Mark disposed BEFORE the actual dispose so a finalizer racing
        # against close() (rare but possible if GC kicks in mid-method)
        # sees the flag set and skips the warning.
        writer.marker.disposed = True

        loop = asyncio.get_running_loop()

        def _teardown() -> bool:
            was.wal_sync.wait()                 # it has the -wal open
            self._file.let_go_in_other_loops(loop)
            _drop_wal_fd(was)
            for engine in (reader, writer.engine):
                try:
                    engine.dispose()
                except Exception:
                    pass
            # The checkpoint runs LAST, on a connection of its own, because
            # `wal_checkpoint(TRUNCATE)` needs every other connection to the
            # file closed — and both pools were still holding theirs. It has
            # been failing this whole time, logging "database table is locked"
            # at DEBUG (i.e. nowhere) and leaving the -wal file to carry across
            # restarts instead of folding back into the database. Cheap to do
            # right, invisible when wrong.
            #
            # PRAGMA optimize runs there too, in autocommit: on the writer it
            # ran inside a BEGIN IMMEDIATE that was then rolled back, and the
            # statistics it computed never reached the file. A fresh connection
            # has run no queries, hence 0x10002: look at every table.
            # `mode=rw`: a file deleted meanwhile is not created again, empty.
            uri = "file:" + urllib.parse.quote(self._path_str) + "?mode=rw"
            try:
                # A reader keeps the WAL from being emptied: a stream() left open
                # made close() wait 5 s for nothing. It matters after an fsync
                # failed (`_File.fsync_failed`).
                patience = 5.0 if self._file.fsync_failed is not None else 1.0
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
                    # SQLite waits for the readers with the write lock in hand:
                    # every writer waited for a stream() of another process.
                    # So it does not wait, and is asked again. (An older one,
                    # that finds a writer, would run beside it: see there.)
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

        try:
            fut = asyncio.ensure_future(asyncio.to_thread(_teardown))
            if await _wait_out(fut):
                raise asyncio.CancelledError()
            return fut.result()
        except RuntimeError:
            return _teardown()          # interpreter exiting (atexit): no new threads

    async def checkpoint(self, mode: str = "PASSIVE") -> tuple[int, int, int]:
        """Run `PRAGMA wal_checkpoint(<mode>)`. Returns (busy, log, checkpointed).

        It queues for the file's write lock like a write, for up to 30 s, and
        writers wait while it runs. Beside them, a commit at the wrong instant
        lost committed rows on SQLite up to 3.51.2 (see `_CHECKPOINT_FRAMES`);
        and one asked for while the background checkpoint ran did nothing
        (busy=1). Inside a `transaction()` of its own the lock is already held.

        On a connection of its own, as SQLite refuses a checkpoint inside a
        write transaction ("database table is locked"): PASSIVE runs beside an
        empty one on the writer. The other modes take SQLite's write lock by
        themselves, before they look at the WAL, so there only this process's
        writers are kept out here.
        """
        if mode not in ("PASSIVE", "FULL", "RESTART", "TRUNCATE"):
            raise ValueError(f"Invalid checkpoint mode: {mode!r}")
        await self._ensure_engines()          # crea il file se non c'è ancora

        def _run() -> tuple[int, int, int]:
            raw = sqlite3.connect(self._path_str, timeout=30.0)
            try:
                row = raw.execute(f"PRAGMA wal_checkpoint({mode})").fetchone()
                return tuple(row) if row else (0, 0, 0)
            finally:
                raw.close()

        if _inside_its_own_transaction(self._file):
            return await _own_thread_to_the_end(_run)
        deadline = asyncio.get_running_loop().time() + _WRITE_LOCK_TIMEOUT
        async with self._file.here().lock:
            if mode != "PASSIVE":
                return await _own_thread_to_the_end(_run)
            _, dbapi = await _open_write(self._file, deadline)
            try:
                return await _own_thread_to_the_end(_run)
            finally:
                _rollback_quietly(dbapi)

    async def _before_sql(self, conn: ConnLike | None = None) -> None:
        """The table made ready, before a filter or an ordering is written: how a
        column compares depends on what the file has (`_drift_of_types`). As the
        first use of a table with its numbers in TEXT, `delete_many(c__lt=50)`
        compared text: of 9, 10 and 100 it deleted 10 and 100."""
        if conn is None:
            await self._ensure_engines()
        else:
            await self._ready_on(conn)

    async def list_migrations(self) -> list[dict[str, Any]]:
        """List all migrations next to this db with their applied status.

        Returns a list of dicts: ``{version, description, source, applied}``.
        Because the AsyncDB constructor (well, first-use of any method)
        applies any pending migrations automatically, in normal usage
        every entry comes back ``applied=True``. The method is most
        useful right after writing a new migration to verify it was
        picked up — or in a health-check endpoint that wants to log
        which schema version is live.

        For pre-apply discovery (e.g. CI dry-runs), call the
        module-level `discover_migrations(path)` instead.
        """
        if not self.migrations_dir.is_dir():
            return []
        migs = _discover_migrations(self.migrations_dir)
        if not migs:
            return []
        # A read: on the reader, so it neither takes nor waits for the write lock.
        _, reader = await self._ensure_engines()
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
