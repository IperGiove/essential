"""`AsyncDB`: `transaction()`.
"""
import asyncio
import contextlib
import sqlite3
from collections.abc import AsyncIterator

from .block import _AwaitableConn
from .connections import _WRITE_LOCK_TIMEOUT, _dbapi_of
from .errors import _db_closed
from .fsync import _ticket_after_commit, _until_durable
from .lifecycle import _Lifecycle
from .locks import _open_transaction, _refuse_to_wait_for_itself
from .models import SchemaType


class _Transactions(_Lifecycle[SchemaType]):
    """`transaction()`, on a file opened if need be."""

    @contextlib.asynccontextmanager
    async def transaction(self, read_only: bool = False) -> AsyncIterator[_AwaitableConn]:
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
                # like it had worked.
                with reader.connect() as sa_conn:
                    dbapi = _dbapi_of(sa_conn)
                    dbapi.execute("PRAGMA query_only=1")
                    try:
                        yield _AwaitableConn(sa_conn)
                    finally:
                        with contextlib.suppress(sqlite3.Error):
                            dbapi.execute("PRAGMA query_only=0")
            else:
                here = self._file.here()
                lock = here.lock
                if lock.locked():
                    _refuse_to_wait_for_itself(self._file, "transaction()")
                # From the call: ten transactions queued here behind another
                # process's lock each waited the whole 30 s after the one
                # before, the tenth 300 s.
                deadline = asyncio.get_running_loop().time() + _WRITE_LOCK_TIMEOUT
                await lock.acquire()
                try:
                    here.owner = asyncio.current_task()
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
                        ticket = _ticket_after_commit(self._file, conn._writer)
                    finally:
                        here.owner = None
                finally:
                    lock.release()
                # Committed and the lock released: the next transaction runs
                # while this one's fsync does.
                await _until_durable(ticket)
        except Exception as e:
            if _db_closed(e):
                self._forget_engines()
            raise
