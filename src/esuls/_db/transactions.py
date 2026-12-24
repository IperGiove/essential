"""`AsyncDB`: write transactions and `transaction()`.
"""
import asyncio
import contextlib
import functools
import inspect
import random
import sqlite3
from time import monotonic
from typing import Any, Dict, Optional, TYPE_CHECKING

from loguru import logger
from sqlalchemy.engine import Connection
import sqlalchemy.exc as sa_exc

from .errors import _LOST, _db_closed, _in_transaction, _is_sqlite_busy, _wrap_db_error
from .threads import _WriterThread
from .state import _db_loop_state, _initialized_dbs
from .values import _INLINE_LIMIT, _changes
from .connections import (
    _WRITE_LOCK_TIMEOUT, _in_our_transaction, _is_durable, _pre_begun,
    _rollback_quietly,
)
from .fsync import (
    _commits_off_loop, _note_write_time, _ticket_after_commit, _timed, _until_durable,
)
from .locks import (
    _open_transaction, _open_write, _refuse_to_wait_for_itself, _transaction_here,
)
from .checkpoints import _after_commit
from .block import _AwaitableConn, _TransactionConn, _guarded, _raw_conn, _still_open

if TYPE_CHECKING:
    from .block import ConnLike


class _Transactions:
    """Write transactions, and `transaction()`."""

    def _pending_tx(self) -> Optional[Connection]:
        """The open transaction this table's schema was just made in, if any.

        A table first used inside another table's `transaction()` is created
        or altered in that transaction (`_ensure_schema_initialized`), and
        until it commits no other connection sees it: a read of it from a
        reader connection failed with "no such table" or "no such column"
        (found re-running the audit on 0.27.0). Its reads run on the
        transaction's connection meanwhile.
        """
        if self._db_key in _initialized_dbs:
            return None
        tx = _transaction_here(self._path_str)
        return None if tx is None else _raw_conn(tx)

    async def _on_conn(self, conn: "ConnLike", fn, long: bool):
        """`fn()` for a `conn=` write: in the writer thread if `long`, as the
        same write without `conn=` runs. Inline, a batch of 50,000 held the
        loop 959 ms, `save_each` of 20,000 5.7 s (found re-running the audit
        on 0.27.0). The transaction holds the lock, so the thread is free."""
        if long and conn.__class__ is _TransactionConn:
            return await conn.off_loop(fn)
        return fn()

    @contextlib.asynccontextmanager
    async def _write_transaction(self, deadline: float, thread: _WriterThread):
        """A `_TransactionConn` in a write transaction; the caller holds the lock.

        The lock is waited for on the loop (`_open_write`). The transaction
        commits on a clean exit and rolls back on an exception, through
        SQLAlchemy if the caller made it take part. A durable COMMIT runs in a
        thread, so a wait for the disk leaves the loop; on a WAL file the
        commit's own fsync is shared, and waited for by `transaction()` once
        the lock is released.
        """
        writer, dbapi = await _open_write(self.db_path, deadline)
        conn = _TransactionConn(writer, dbapi, self._path_str, thread)
        changes = dbapi.total_changes

        def _commit() -> None:
            try:
                # SQLite may have rolled the transaction back by itself (a
                # full disk): a COMMIT would succeed on nothing, after what
                # the block ran since was committed statement by statement.
                if conn._lost:
                    raise sqlite3.OperationalError(_LOST)
                if conn._sa is None:
                    if not dbapi.in_transaction:
                        raise sqlite3.OperationalError(_LOST)
                    dbapi.commit()
                elif conn._trans.is_active:     # else the caller ended it
                    if not dbapi.in_transaction:
                        raise sqlite3.OperationalError(_LOST)
                    conn._trans.commit()
            except sqlite3.Error as e:
                raise _wrap_db_error(e, "COMMIT", None, writer.dialect) from e

        try:
            try:
                yield conn
                # Over for the tasks it started: during a durable COMMIT, in a
                # thread, they made a first use on its connection (found
                # re-running the audit on 0.27.0). Not for what one of them has
                # under way in the thread.
                conn.done = True
                if conn.busy:
                    await conn.free()
                if conn._results:
                    conn.buffer_results()
                conn._dbapi = None
                # A long one in the thread too, even without fsync: the COMMIT
                # writes its pages to the WAL, 60 ms for 50,000 rows on the
                # loop (found re-running the audit on 0.27.0).
                key = self._path_str
                if (_is_durable(writer) or _changes(dbapi) - changes > _INLINE_LIMIT
                        or _commits_off_loop(key)):
                    await thread.run(functools.partial(_timed, key, _commit))
                else:
                    t0 = monotonic()
                    _commit()
                    _note_write_time(key, monotonic() - t0)
            except BaseException as e:
                conn.done = True
                cancelled = conn.busy and await conn.settled()
                conn._dbapi = None
                conn.buffer_results()
                if conn._sa is not None and conn._trans.is_active:
                    conn._trans.rollback()
                # Without SQLAlchemy; and after a COMMIT that SQLite refused (a
                # deferred foreign key), which leaves the transaction open while
                # SQLAlchemy considers it over: every later write on the file
                # failed (the 0.23.1 audit, B5).
                _rollback_quietly(dbapi)
                if cancelled and not isinstance(e, asyncio.CancelledError):
                    raise asyncio.CancelledError() from e
                raise
            _after_commit(self.db_path, dbapi)
            for call in conn.on_commit:
                call()
        finally:
            conn.done = True
            if conn._sa is not None:
                _in_our_transaction.discard(id(dbapi))
                conn._sa.close()

    @contextlib.asynccontextmanager
    async def transaction(self, read_only: bool = False):
        """Yield a connection whose `execute()` you still `await`.

        - Writer (`read_only=False`): commits on a clean exit, rolls back on
          an exception. A block made of `save`, `update_fields` and `delete`
          with `conn=` is the fastest: see `_TransactionConn`.
        - Reader (`read_only=True`): a connection of the read pool, beside the
          writers. The block reads one snapshot: what was committed when it
          first read, however long it lasts. A write in it fails ("attempt to
          write a readonly database").

        Use `await conn.execute(text("...raw SQL..."))` for raw queries; SQLA
        2.0 requires textual SQL to be wrapped in `text()`.

        Concurrency contract for writes: the write transaction HOLDS the
        per-loop write lock for the whole block. It has to, and the version
        that did not was actively dangerous. The reasoning that excused it —
        "the writer engine is a StaticPool of size 1, so writers queue at the
        pool" — is wrong about StaticPool: it does not queue, it hands the SAME
        connection to every caller. Two requests whose transactions overlapped
        therefore shared one connection and one transaction, so the second one's
        `BEGIN` raised "cannot start a transaction within a transaction", and
        when the timing let both in, a rollback in one erased writes the other
        had already been told were committed. Measured on a signup endpoint:
        36 callers got a success response, 30 rows existed. Holding the lock
        makes concurrent transactions queue instead — which is what the callers
        that had noticed were already doing by hand with their own mutex.

        The lock is per PROCESS (per loop, per db path). Across processes the
        arbiter is SQLite's own file lock, queued for (`_Turn`) and waited for
        on the event loop (`_begin_immediate`) so a worker blocked by another process keeps
        serving everything else. Under `synchronous="FULL"` the block returns
        once its COMMIT is on disk; that fsync is shared with the transactions
        that committed meanwhile, and runs after the lock is released.

        Multi-table atomic writes: to mix several AsyncDB instances inside
        one transaction (e.g. saving a Company row and an AccrediaCache
        row in a single commit), use the `conn=` kwarg on the write
        methods:

            async with DB_COMPANY.transaction() as conn:
                await DB_COMPANY.save(company,        conn=conn)
                await DB_CACHE.save(cache_row,        conn=conn)
            # both writes commit together; either both apply or neither.

        All AsyncDBs in the call chain must point at the SAME .db file —
        SQLite cannot make writes across separate files atomic. When
        `conn=` is passed, the inner method skips its own write-lock
        acquisition and `writer.begin()` (the caller already holds those),
        and `max_retries` is ignored (a transient failure mid-transaction
        is the caller's to retry, not ours).
        """
        writer, reader = await self._ensure_engines()
        try:
            if read_only:
                # Readers never conflict under WAL: no lock. A write fails:
                # accepted and thrown away at the end of the block, it looked
                # like it had worked (the 0.23.1 audit, C4).
                with reader.connect() as conn:
                    dbapi = conn.connection.dbapi_connection
                    dbapi.execute("PRAGMA query_only=1")
                    try:
                        yield _AwaitableConn(conn)
                    finally:
                        with contextlib.suppress(sqlite3.Error):
                            dbapi.execute("PRAGMA query_only=0")
            else:
                state = _db_loop_state()
                key = self._path_str
                lock = self._write_lock_in(state)
                if lock.locked():
                    _refuse_to_wait_for_itself(state, key, "transaction()")
                # From the call: ten transactions queued here behind another
                # process's lock each waited the whole 30 s after the one
                # before, the tenth 300 s (the 0.23.1 audit, C3).
                deadline = asyncio.get_running_loop().time() + _WRITE_LOCK_TIMEOUT
                await lock.acquire()
                try:
                    state["lock_owners"][key] = asyncio.current_task()
                    try:
                        async with self._write_transaction(deadline, lock.thread) as conn:
                            token = _open_transaction.set(conn)
                            try:
                                yield conn
                            finally:
                                try:
                                    _open_transaction.reset(token)
                                except ValueError:      # left in another context
                                    pass
                        ticket = _ticket_after_commit(self.db_path, conn._writer)
                    finally:
                        state["lock_owners"].pop(key, None)
                finally:
                    lock.release()
                # Committed and the lock released: the next transaction runs
                # while this one's fsync does.
                await _until_durable(ticket)
        except Exception as e:
            if _db_closed(e):
                self._forget_engines()
            raise

    async def _execute_with_retry(self, action, *, max_retries: int = 3,
                                  in_thread: bool = False):
        """Run `action` (a SYNCHRONOUS no-arg callable) with BUSY/stale retries.

        Exponential backoff on BUSY/LOCKED; stale-connection errors drop the
        engine cache so the next attempt builds a fresh pair. The action runs
        inline — the sleep between attempts is the only await, which is exactly
        what it should be: the loop is released while WAITING, not while working.
        """
        last_error = None
        for attempt in range(max_retries):
            try:
                # A batch is the one write whose size the caller chooses, so it
                # is the one that can hold the loop for as long as the list is
                # long. It runs in a thread — safely, because the caller holds
                # the write lock, so no other writer can reach the connection.
                result = await asyncio.to_thread(action) if in_thread else action()
                # The action is normally synchronous now, but an async one still
                # works: callers outside this module (and the tests that pin the
                # retry policy) predate the change.
                if inspect.isawaitable(result):
                    result = await result
                return result
            except Exception as e:
                last_error = e
                if attempt < max_retries - 1:
                    if _is_sqlite_busy(e):
                        # Exponential backoff with jitter (×0.5..×1.5).
                        # The randomisation desynchronises concurrent
                        # retries — otherwise N tasks hitting BUSY at the
                        # same instant would all retry together and pile
                        # right back on the lock.
                        wait_time = (
                            0.2 * (2 ** attempt) * random.uniform(0.5, 1.5)
                        )
                        logger.debug(
                            f"DB busy/locked, retry {attempt + 1}/{max_retries} "
                            f"in {wait_time}s"
                        )
                        await asyncio.sleep(wait_time)
                        continue
                    if _db_closed(e):
                        self._forget_engines()
                        logger.debug(
                            f"Stale connection, reconnecting "
                            f"(retry {attempt + 1}/{max_retries})"
                        )
                        continue
                raise
        raise last_error  # pragma: no cover — loop always raises on last attempt

    async def _locked_write(self, fn, *, max_retries: int = 3, in_thread: bool = False):
        """Run `fn(conn)` in a write transaction of its own, holding the write lock.

        The path for writes that go through SQLAlchemy (batches, `update_many`,
        `delete_many`). The lock is waited for on the loop; `fn` then runs
        inside `writer.begin()`, which takes over the open transaction, inline
        or — when it can scan (`in_thread`) or its COMMIT waits for the disk —
        in a thread that keeps the lock until it is done.

        The 30 s wait for another process is a deadline for the whole call,
        retries included, not a budget per attempt.
        """
        state = _db_loop_state()
        lock = self._write_lock_in(state)
        if lock.locked():
            _refuse_to_wait_for_itself(state, self._path_str, "a write")
        deadline = asyncio.get_running_loop().time() + _WRITE_LOCK_TIMEOUT
        used: list = []

        async def _attempt():
            writer, dbapi = await _open_write(self.db_path, deadline)
            _pre_begun.add(id(dbapi))

            def _run():
                with _guarded(dbapi), writer.connect() as conn:
                    trans = conn.begin()        # takes over the transaction
                    try:
                        result = fn(conn)
                        _still_open(dbapi, writer.dialect)
                        _timed(self._path_str, trans.commit)
                    except BaseException:
                        if trans.is_active:
                            trans.rollback()
                        raise
                    return result

            try:
                if in_thread or _is_durable(writer) or _commits_off_loop(self._path_str):
                    result = await lock.thread.run(_run)
                else:
                    result = _run()
                _after_commit(self.db_path, dbapi)
                used.append(writer)
                return result
            finally:
                _pre_begun.discard(id(dbapi))
                if _in_transaction(dbapi):        # never taken over, or a COMMIT refused
                    _rollback_quietly(dbapi)

        await lock.acquire()
        try:
            result = await self._execute_with_retry(_attempt, max_retries=max_retries)
            ticket = _ticket_after_commit(self.db_path, used[-1])
        finally:
            lock.release()
        await _until_durable(ticket)
        return result

    def _run_on(self, conn: "ConnLike", stmt_for, values: Dict[str, Any]) -> int:
        """A point write on the caller's connection; returns its rowcount.

        `stmt_for(dialect)` gives the `_FastStmt`. In a `transaction()` that
        SQLAlchemy has no part in, it runs on the sqlite3 connection itself,
        and its errors are the ones SQLAlchemy would have raised.
        """
        ours = isinstance(conn, _TransactionConn)
        dbapi = conn._dbapi if ours else None
        if dbapi is None:
            raw = _raw_conn(conn)
            stmt = stmt_for(raw.dialect)
            params = stmt.bind(values)
            dbapi = raw.connection.dbapi_connection
            was_open = _in_transaction(dbapi)
            try:
                return raw.exec_driver_sql(stmt.sql, params).rowcount
            except sa_exc.DBAPIError:
                if ours and was_open and not _in_transaction(dbapi):
                    conn._lost = True
                raise
        stmt = stmt_for(conn._writer.dialect)
        params = stmt.bind(values)
        try:
            return dbapi.execute(stmt.sql, params).rowcount
        except Exception as e:
            conn._lost = not _in_transaction(dbapi)
            if conn._lost:
                conn._dbapi = None
            raise _wrap_db_error(e, stmt.sql, params, stmt.dialect) from e
