"""`AsyncDB`: opening the file, closing it, checkpoints.
"""
import asyncio
import os
import sqlite3
import urllib.parse
import weakref
from time import monotonic, sleep
from typing import Optional, TYPE_CHECKING

from loguru import logger
from sqlalchemy.engine import Engine

from .threads import _YIELD_EVERY, _own_thread_to_the_end, _wait_out, _yielded
from .state import (
    _dates_checked, _db_loop_state, _db_state_guard, _engines_by_path, _initialized_dbs,
    _refuse_if_open_in_the_parent, _sweep_files, _users_by_path,
)
from .connections import (
    _WRITE_LOCK_TIMEOUT, _engine_markers, _get_engines, _has_wal_reset_bug,
    _rollback_quietly,
)
from .old_json import _end_date_checks
from .fsync import _drop_wal_fd, _forget_the_disk, _fsync_failed
from .locks import (
    _WriteLock, _ensure_wal, _inside_its_own_transaction, _let_go_in_other_loops,
    _open_write, _transaction_here, _wal_files, _write_lock,
)
from .checkpoints import _wal_syncs
from .moves import _forget_moves

if TYPE_CHECKING:
    from .checkpoints import _WalSync


class _Lifecycle:
    """Opening the file, closing it, and the checkpoints asked for."""

    def _forget_engines(self) -> None:
        """A connection was found closed: look the file's engines up again.

        The instance's own cache only. The engines are shared by the file's
        other instances, possibly in the middle of a write.
        """
        self._drop_loop_read_conn()
        self._engines = None
        self._schema_ready = False

    def _drop_loop_read_conn(self) -> None:
        """Close and forget the shared read connection (error recovery, close())."""
        try:
            state = _db_loop_state()
        except RuntimeError:
            return
        conn = state.get("read_conns", {}).pop(self._path_str, None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    async def _get_write_lock(self) -> _WriteLock:
        """Return the per-loop, per-db-path write lock.

        Still an `asyncio.Lock` and still per-loop, because that is the one
        thing a synchronous engine does NOT make unnecessary. A single
        statement no longer needs it — it runs inline with no await inside, so
        the loop cannot interleave two of them — but `transaction()` yields to
        caller code that awaits, and that is where writers must queue.
        """
        return self._write_lock_in(_db_loop_state())

    def _write_lock_in(self, state: dict) -> _WriteLock:
        return _write_lock(state, self._path_str)

    async def _ensure_engines(self) -> tuple[Engine, Engine]:
        """Get/create the (writer, reader) pair; run schema init if needed.

        Every call starts here, and here the loop gets a step every
        `_YIELD_EVERY`: point reads and writes run inline without awaiting
        anything, so `for x in xs: await db.save(x)` held the loop for as long
        as the list lasted, 1.5 s for 20,000 (the 0.23.1 audit, C5).
        """
        now = monotonic()
        if now - _yielded.t > _YIELD_EVERY:
            _yielded.t = now
            await asyncio.sleep(0)
        if self._engines is None:
            _refuse_if_open_in_the_parent(self._path_str)
            await _ensure_wal(self.db_path)     # before the first connection opens it
            self._engines = _get_engines(self.db_path)
            with _db_state_guard:
                _users_by_path.setdefault(self._path_str, weakref.WeakSet()).add(self)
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

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close()

    async def close(self) -> None:
        """Let the file go; the last AsyncDB on it also closes its connections.

        The connections are one per FILE, shared by every AsyncDB on it, so
        closing one instance while another is in use leaves them alone: a
        request doing `async with AsyncDB(...)` must not dispose the writer
        under another instance's transaction or batch (the 0.23.1 audit, A1).
        Instances never closed count as in use until they are garbage
        collected.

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
        key = self._path_str
        state = _db_loop_state()
        with _db_state_guard:
            others = [db for db in _users_by_path.get(key, ()) if db is not self]
        if not others and (
            state["lock_owners"].get(key) is asyncio.current_task() or _transaction_here(key)
        ):
            # The last user, which would wait for the lock. Before anything
            # changes: it took the instance off the file's users, then refused
            # (found re-running the audit on 0.27.0).
            raise RuntimeError(
                f"close() of {key} inside a write transaction() on it, or a task "
                f"it started, would wait for the transaction to end: close after the block"
            )
        self._engines = None
        self._schema_ready = False
        with _db_state_guard:
            _initialized_dbs.discard(self._db_key)
            users = _users_by_path.get(key)
            if users is not None:
                users.discard(self)
                if users:
                    return              # another AsyncDB still uses the file
        await _end_date_checks(key)
        queue = state["queues"].get(key)
        if queue is not None and queue.task is not None:
            await asyncio.wait((queue.task,))
        cp = state["checkpoints"].pop(key, None)
        if cp is not None and cp.task is not None:
            await asyncio.wait((cp.task,))
        lock = self._write_lock_in(state)
        async with lock:
            with _db_state_guard:
                if _users_by_path.get(key):
                    return              # an AsyncDB started using it meanwhile
            rounds = state["fsyncs"].pop(key, None)
            if rounds is not None:
                if rounds.task is not None:
                    await asyncio.wait((rounds.task,))
                rounds.thread.stop()
            sync = _wal_syncs.pop(key, None)
            _forget_the_disk(key)
            _forget_moves(key)
            lock.turn.drop()
            lock.turn.end()
            lock.thread.stop()          # idle: its jobs run under this lock
            self._drop_loop_read_conn()
            with _db_state_guard:
                pair = _engines_by_path.pop(key, None)
                _wal_files.discard(key)
            if pair is not None and await self._dispose(pair, sync):
                _fsync_failed.pop(key, None)
            elif pair is not None and key in _fsync_failed:
                # A reader of another process: what the failed fsync may have
                # lost is still only in the -wal, and the writes confirmed
                # after reopening went with it (the audit of 0.30.0).
                logger.error(
                    f"{key} closed after an fsync failed, but another process reads it "
                    f"and its -wal could not be emptied: no write will be confirmed as "
                    f"durable until a close() that can"
                )
            lock.turn.close()
            with _db_state_guard:
                for mark in [m for m in _dates_checked if m[0] == key]:
                    _dates_checked.discard(mark)
        if not lock.locked() and not lock.waiting:
            # Nothing of this loop for the file is left to keep.
            state["locks"].pop(key, None)
            state["queues"].pop(key, None)
        init_lock = state["init_locks"].get(key)
        if init_lock is not None and not init_lock.locked():
            state["init_locks"].pop(key, None)
        _sweep_files()

    async def _dispose(self, pair: "tuple[Engine, Engine]", sync: "Optional[_WalSync]") -> bool:
        """Whether the WAL was emptied into the file."""
        writer, reader = pair
        # Mark disposed BEFORE the actual dispose so a finalizer racing
        # against close() (rare but possible if GC kicks in mid-method)
        # sees the flag set and skips the warning.
        for engine in (writer, reader):
            marker = _engine_markers.get(engine)
            if marker is not None:
                marker.disposed = True

        wal_of = self._path_str
        here = asyncio.get_running_loop()

        def _teardown() -> bool:
            if sync is not None and sync.running():
                sync.thread.join()      # it has the -wal open
            _let_go_in_other_loops(wal_of, here)
            _drop_wal_fd(wal_of)
            for engine in (reader, writer):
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
            # statistics it computed never reached the file (the 0.23.1
            # audit, C10). A fresh connection has run no queries, hence
            # 0x10002: look at every table. `mode=rw`: a file deleted
            # meanwhile is not created again, empty.
            uri = "file:" + urllib.parse.quote(self._path_str) + "?mode=rw"
            try:
                # A reader keeps the WAL from being emptied: a stream() left open
                # made close() wait 5 s for nothing. It matters after an fsync
                # failed (`_fsync_failed`).
                patience = 5.0 if wal_of in _fsync_failed else 1.0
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

        state = _db_loop_state()
        key = self._path_str
        if _inside_its_own_transaction(state, key):
            return await _own_thread_to_the_end(_run)
        deadline = asyncio.get_running_loop().time() + _WRITE_LOCK_TIMEOUT
        async with self._write_lock_in(state):
            if mode != "PASSIVE":
                return await _own_thread_to_the_end(_run)
            _, dbapi = await _open_write(self.db_path, deadline)
            try:
                return await _own_thread_to_the_end(_run)
            finally:
                _rollback_quietly(dbapi)
