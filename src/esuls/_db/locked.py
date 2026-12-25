"""`AsyncDB`: write transactions, once the lock and the file are had.
"""
import asyncio
import contextlib
import functools
import random
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable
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
from .locks import (
    _open_write,
    _refuse_to_wait_for_itself,
    _transaction_here,
    _transaction_to_take_over,
)
from .models import SchemaType
from .statements import _FastStmt
from .threads import _INLINE_LIMIT, _WriterThread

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

    async def _execute_with_retry[T](
        self, action: Callable[[], Awaitable[T]], *, max_retries: int = 3,
    ) -> T:
        """`await action()`, `max_retries` times at most and once at least: again
        when SQLite says "busy", after a pause that doubles each time, and when
        the connection turned out closed, on engines looked up anew."""
        attempt = 1
        while True:
            try:
                return await action()
            except Exception as e:
                if attempt >= max_retries:
                    raise
                if _is_sqlite_busy(e):
                    # The jitter (×0.5..×1.5) keeps tasks refused together from
                    # coming back together.
                    pause = 0.2 * 2 ** (attempt - 1) * random.uniform(0.5, 1.5)
                    logger.debug(f"DB busy/locked, retry {attempt}/{max_retries} in {pause}s")
                    await asyncio.sleep(pause)
                elif _db_closed(e):
                    self._forget_engines()
                    logger.debug(f"Stale connection, reconnecting (retry {attempt}/{max_retries})")
                else:
                    raise
            attempt += 1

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
            async with _transaction_to_take_over(self._file, deadline) as (writer, dbapi):
                def _run() -> T:
                    with _guarded(dbapi), writer.connect() as conn:
                        trans = conn.begin()
                        try:
                            result = fn(conn)
                            _still_open(dbapi, writer.dialect)
                            _timed(self._file, trans.commit)
                        except BaseException:
                            if trans.is_active:
                                trans.rollback()
                            raise
                        return result

                if in_thread or writer.durable or _commits_off_loop(self._file):
                    result = await lock.thread.run(_run)
                else:
                    result = _run()
                _after_commit(self._file, dbapi)
                used.append(writer)
                return result

        await lock.acquire()
        try:
            result = await self._execute_with_retry(_attempt, max_retries=max_retries)
            ticket = _ticket_after_commit(self._file, used[-1])
        finally:
            lock.release()
        await _until_durable(ticket)
        return result

    async def _write[T](
        self, fn: Callable[[Connection], T], conn: ConnLike | None, *, long: bool, max_retries: int,
    ) -> T:
        """`fn` on the caller's connection, or in a transaction of its own; in a thread
        if `long`."""
        if conn is not None:
            return await self._on_conn(conn, functools.partial(fn, _raw_conn(conn)), long)
        return await self._locked_write(fn, max_retries=max_retries, in_thread=long)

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
