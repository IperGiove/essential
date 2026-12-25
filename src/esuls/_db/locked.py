"""`AsyncDB`: write transactions, once the lock and the file are had.
"""
import asyncio
import contextlib
import functools
import inspect
import random
import sqlite3
from collections.abc import AsyncIterator, Callable
from time import monotonic
from typing import TYPE_CHECKING, Any

import sqlalchemy.exc as sa_exc
from loguru import logger
from sqlalchemy.engine import Connection, Dialect

from .block import _guarded, _raw_conn, _still_open, _TransactionConn
from .checkpoints import _after_commit
from .connections import _WRITE_LOCK_TIMEOUT, _changes, _dbapi_of, _rollback_quietly
from .core import _Core
from .errors import _LOST, _db_closed, _in_transaction, _is_sqlite_busy, _wrap_db_error
from .fsync import _commits_off_loop, _note_write_time, _ticket_after_commit, _timed, _until_durable
from .locks import _open_write, _refuse_to_wait_for_itself, _transaction_here
from .models import SchemaType
from .threads import _INLINE_LIMIT, _WriterThread
from .writes import _FastStmt

if TYPE_CHECKING:
    from .block import ConnLike


class _LockedWrites(_Core[SchemaType]):
    """Write transactions, on a file already open."""

    def _pending_tx(self) -> Connection | None:
        """The open transaction this table's schema was just made in, if any.

        A table first used inside another table's `transaction()` is created or
        altered in that transaction (`_ensure_schema_initialized`), and until
        it commits no other connection sees it: a read of it from a reader
        connection failed with "no such table" or "no such column". Its reads
        run on the transaction's connection meanwhile.
        """
        if self._db_key in self._file.opened.ready:
            return None
        tx = _transaction_here(self._path_str)
        return None if tx is None else _raw_conn(tx)

    async def _on_conn[T](self, conn: ConnLike, fn: Callable[[], T], long: bool) -> T:
        """`fn()` for a `conn=` write: in the writer thread if `long`, as the
        same write without `conn=` runs. Inline, a batch of 50,000 held the
        loop 959 ms, `save_each` of 20,000 5.7 s. The transaction holds the
        lock, so the thread is free."""
        if long and conn.__class__ is _TransactionConn:
            return await conn.off_loop(fn)
        return fn()

    @contextlib.asynccontextmanager
    async def _write_transaction(
        self, deadline: float, thread: _WriterThread,
    ) -> AsyncIterator[_TransactionConn]:
        """A `_TransactionConn` in a write transaction; the caller holds the lock.

        The lock is waited for on the loop (`_open_write`). The transaction
        commits on a clean exit and rolls back on an exception, through
        SQLAlchemy if the caller made it take part. A durable COMMIT runs in a
        thread, so a wait for the disk leaves the loop; on a WAL file the
        commit's own fsync is shared, and waited for by `transaction()` once
        the lock is released.
        """
        writer, dbapi = await _open_write(self._file, deadline)
        conn = _TransactionConn(writer, dbapi, self._path_str, thread)
        changes = dbapi.total_changes

        def _commit() -> None:
            try:
                # SQLite may have rolled the transaction back by itself (a
                # full disk): a COMMIT would succeed on nothing, after what
                # the block ran since was committed statement by statement.
                trans = conn._trans
                ended = trans is not None and not trans.is_active       # by the caller
                if conn._lost or not (ended or dbapi.in_transaction):
                    raise sqlite3.OperationalError(_LOST)
                if trans is None:
                    dbapi.commit()
                elif not ended:
                    trans.commit()
            except sqlite3.Error as e:
                raise _wrap_db_error(e, "COMMIT", None, writer.dialect) from e

        try:
            try:
                yield conn
                # Over for the tasks it started: during a durable COMMIT, in a
                # thread, they made a first use on its connection. Not for what
                # one of them has under way in the thread.
                conn.done = True
                if conn.busy:
                    await conn.free()
                if conn._results:
                    conn.buffer_results()
                conn._dbapi = None
                # A long one in the thread too, even without fsync: the COMMIT
                # writes its pages to the WAL, 60 ms for 50,000 rows on the
                # loop.
                if (writer.durable or _changes(dbapi) - changes > _INLINE_LIMIT
                        or _commits_off_loop(self._file)):
                    await thread.run(functools.partial(_timed, self._file, _commit))
                else:
                    t0 = monotonic()
                    _commit()
                    _note_write_time(self._file, monotonic() - t0)
            except BaseException as e:
                conn.done = True
                cancelled = conn.busy and await conn.settled()
                conn._dbapi = None
                conn.buffer_results()
                if conn._trans is not None and conn._trans.is_active:
                    conn._trans.rollback()
                # Without SQLAlchemy; and after a COMMIT that SQLite refused (a
                # deferred foreign key), which leaves the transaction open while
                # SQLAlchemy considers it over: every later write on the file
                # failed.
                _rollback_quietly(dbapi)
                if cancelled and not isinstance(e, asyncio.CancelledError):
                    raise asyncio.CancelledError() from e
                raise
            _after_commit(self._file, dbapi)
            for call in conn.on_commit:
                call()
        finally:
            conn.done = True
            if conn._sa is not None:
                dbapi.ours = False
                conn._sa.close()

    async def _execute_with_retry(self, action: Callable[[], Any], *, max_retries: int = 3,
                                  in_thread: bool = False) -> Any:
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

    async def _locked_write[T](
        self, fn: Callable[[Connection], T], *, max_retries: int = 3, in_thread: bool = False,
    ) -> T:
        """Run `fn(conn)` in a write transaction of its own, holding the write lock.

        The path for writes that go through SQLAlchemy (batches, `update_many`,
        `delete_many`). The lock is waited for on the loop; `fn` then runs
        inside `writer.begin()`, which takes over the open transaction, inline
        or — when it can scan (`in_thread`) or its COMMIT waits for the disk —
        in a thread that keeps the lock until it is done.

        The 30 s wait for another process is a deadline for the whole call,
        retries included, not a budget per attempt.
        """
        lock = self._file.here().lock
        if lock.locked():
            _refuse_to_wait_for_itself(self._file, "a write")
        deadline = asyncio.get_running_loop().time() + _WRITE_LOCK_TIMEOUT
        used: list = []

        async def _attempt() -> T:
            writer, dbapi = await _open_write(self._file, deadline)
            dbapi.begun = True

            def _run() -> T:
                with _guarded(dbapi), writer.connect() as conn:
                    trans = conn.begin()        # takes over the transaction
                    try:
                        result = fn(conn)
                        _still_open(dbapi, writer.dialect)
                        _timed(self._file, trans.commit)
                    except BaseException:
                        if trans.is_active:
                            trans.rollback()
                        raise
                    return result

            try:
                if in_thread or writer.durable or _commits_off_loop(self._file):
                    result = await lock.thread.run(_run)
                else:
                    result = _run()
                _after_commit(self._file, dbapi)
                used.append(writer)
                return result
            finally:
                dbapi.begun = False
                if _in_transaction(dbapi):        # never taken over, or a COMMIT refused
                    _rollback_quietly(dbapi)

        await lock.acquire()
        try:
            result = await self._execute_with_retry(_attempt, max_retries=max_retries)
            ticket = _ticket_after_commit(self._file, used[-1])
        finally:
            lock.release()
        await _until_durable(ticket)
        return result

    def _run_on(
        self, conn: ConnLike, stmt_for: Callable[[Dialect], _FastStmt], values: dict[str, Any],
    ) -> int:
        """A point write on the caller's connection; returns its rowcount.

        `stmt_for(dialect)` gives the `_FastStmt`. In a `transaction()` that
        SQLAlchemy has no part in, it runs on the sqlite3 connection itself,
        and its errors are the ones SQLAlchemy would have raised.
        """
        ours = conn if isinstance(conn, _TransactionConn) else None
        dbapi = None if ours is None else ours._dbapi
        if ours is None or dbapi is None:
            raw = _raw_conn(conn)
            stmt = stmt_for(raw.dialect)
            params = stmt.bind(values)
            sa_dbapi = _dbapi_of(raw)
            was_open = _in_transaction(sa_dbapi)
            try:
                return raw.exec_driver_sql(stmt.sql, params).rowcount
            except sa_exc.DBAPIError:
                if ours is not None and was_open and not _in_transaction(sa_dbapi):
                    ours._lost = True
                raise
        stmt = stmt_for(ours._writer.dialect)
        params = stmt.bind(values)
        try:
            return dbapi.execute(stmt.sql, params).rowcount
        except Exception as e:
            ours._lost = not _in_transaction(dbapi)
            if ours._lost:
                ours._dbapi = None
            raise _wrap_db_error(e, stmt.sql, params, stmt.dialect) from e
