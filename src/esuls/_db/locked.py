"""`AsyncDB`: write transactions, once the lock and the file are had.
"""
import asyncio
import functools
import random
from collections.abc import Awaitable, Callable
from time import monotonic
from typing import Any

import sqlalchemy.exc as sa_exc
from loguru import logger
from sqlalchemy.engine import Connection, Dialect

from .block import ConnLike, _guarded, _raw_conn, _still_open, _TransactionConn
from .checkpoints import _after_commit
from .connections import _WRITE_LOCK_TIMEOUT, _dbapi_of
from .core import _Core
from .errors import _db_closed, _in_transaction, _is_sqlite_busy, _wrap_db_error
from .fsync import _commits_off_loop, _ticket_after_commit, _timed, _until_durable
from .locks import _refuse_to_wait_for_itself, _transaction_here, _TransactionToTakeOver
from .models import SchemaType
from .statements import _FastStmt
from .threads import _YIELD_EVERY, _a_step, _step_if_due, _yielded


class _LockedWrites(_Core[SchemaType]):
    """Write transactions, on a file already open."""

    def _pending_tx(self) -> Connection | None:
        """The open transaction this table's schema was just made in, if any.

        A table first used inside another table's `transaction()` is made in that
        transaction, and until it commits no other connection sees it: its reads run
        on the transaction's connection meanwhile.
        """
        if self._db_key in self._file.opened.ready:
            return None
        tx = _transaction_here(self._path_str)
        return None if tx is None else _raw_conn(tx)

    async def _on_conn[T](
        self, conn: ConnLike, ready: Callable[[], tuple[Callable[[], T], bool]],
        long: bool = False,
    ) -> T:
        """A `conn=` write: `ready()` gives it, and whether it is long. Then it runs in the
        writer thread, as the same write without `conn=` does. Inline, a batch of 50,000
        held the loop 959 ms, `save_each` of 20,000 5.7 s. The transaction holds the
        lock, so the thread is free.

        `long`, if known already: it gives the loop its step by itself (`_a_step`)."""
        if conn.__class__ is _TransactionConn:
            result = await conn.in_turn(ready)
            if not long and monotonic() - _yielded.t > _YIELD_EVERY:
                await _a_step()
            return result
        fn, _ = ready()
        return fn()

    async def _retried_until[T](
        self, deadline: float, action: Callable[[], Awaitable[T]], max_retries: int,
    ) -> T:
        """`await action()`, `max_retries` times at most and once at least: again
        when SQLite says "busy", after a pause that doubles each time, and when
        the connection turned out closed, on one opened anew. Not past
        `deadline` (loop time), the one of the call."""
        attempt = 1
        while True:
            try:
                return await action()
            except Exception as e:
                if attempt >= max_retries or asyncio.get_running_loop().time() >= deadline:
                    raise
                if _is_sqlite_busy(e):
                    # The jitter (×0.5..×1.5) keeps tasks refused together from
                    # coming back together.
                    pause = 0.2 * 2 ** (attempt - 1) * random.uniform(0.5, 1.5)
                    logger.debug(f"DB busy/locked, retry {attempt}/{max_retries} in {pause}s")
                    await asyncio.sleep(pause)
                elif _db_closed(e):
                    self._forget_reader()
                    logger.debug(f"Stale connection, reconnecting (retry {attempt}/{max_retries})")
                else:
                    raise
            attempt += 1

    async def _locked_write[T](
        self, fn: Callable[[Connection], T], *, max_retries: int = 3, in_thread: bool = False,
    ) -> T:
        """Run `fn(conn)` in a write transaction of its own, for writes that go through
        SQLAlchemy (batches, `update_many`, `delete_many`).

        The lock is waited for on the loop. `fn` runs inline or, when it can scan
        (`in_thread`) or its COMMIT waits for the disk, in a thread that keeps the
        lock until it is done. The 30 s are for the whole call, retries included.
        """
        lock = self._file.here().lock
        if lock.locked():
            _refuse_to_wait_for_itself(self._file, "a write")
        deadline = asyncio.get_running_loop().time() + _WRITE_LOCK_TIMEOUT
        used: list = []

        async def _attempt() -> T:
            async with _TransactionToTakeOver(lock, deadline) as (writer, dbapi):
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
                _after_commit(self._file, writer)
                used.append(writer)
                return result

        try:
            await lock.acquire_from_block()
            try:
                result = await self._retried_until(deadline, _attempt, max_retries)
                ticket = _ticket_after_commit(self._file, used[-1])
            finally:
                lock.release()
        except Exception:
            await _step_if_due()
            raise
        await _until_durable(ticket)
        await _step_if_due()
        return result

    async def _write[T](
        self, fn: Callable[[Connection], T], conn: ConnLike | None, *, long: bool, max_retries: int,
    ) -> T:
        """`fn` on the caller's connection, or in a transaction of its own; in a thread
        if `long`."""
        if conn is not None:
            return await self._on_conn(
                conn, lambda: (functools.partial(fn, _raw_conn(conn)), long), long)
        return await self._locked_write(fn, max_retries=max_retries, in_thread=long)

    def _run_on(
        self, conn: ConnLike, stmt_for: Callable[[Dialect], _FastStmt], values: dict[str, Any],
    ) -> int:
        """A point write on the caller's connection; returns its rowcount. On the
        sqlite3 connection itself, if SQLAlchemy has no part in the transaction."""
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
        stmt = stmt_for(ours.writer.dialect)
        params = stmt.bind(values)
        try:
            return dbapi.execute(stmt.sql, params).rowcount
        except Exception as e:
            ours._lost = not _in_transaction(dbapi)
            if ours._lost:
                ours._dbapi = None
            raise _wrap_db_error(e, stmt.sql, params, stmt.dialect) from e
