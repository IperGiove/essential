"""`AsyncDB`: `transaction()`.
"""
import asyncio
import contextlib
import functools
import sqlite3
from collections.abc import AsyncIterator

from .block import _AwaitableConn, _TransactionConn
from .checkpoints import _after_commit
from .connections import _WRITE_LOCK_TIMEOUT, _dbapi_of
from .errors import _db_closed
from .fsync import _commits_off_loop, _ticket_after_commit, _timed, _until_durable
from .lifecycle import _Lifecycle
from .locks import _open_transaction, _open_write, _refuse_to_wait_for_itself
from .models import SchemaType
from .threads import _INLINE_LIMIT, _WriterThread


class _Transactions(_Lifecycle[SchemaType]):
    """`transaction()`, on a file opened if need be."""

    def transaction(
        self, read_only: bool = False,
    ) -> contextlib.AbstractAsyncContextManager[_AwaitableConn]:
        """Yield a connection whose `execute()` you still `await`, with raw SQL in
        `text()`.

        - Writer (`read_only=False`): commits on a clean exit, rolls back on an
          exception. The other writers of the file wait for the whole block, without
          blocking the event loop. A block made of `save`, `update_fields` and `delete`
          with `conn=` is the fastest: see `_TransactionConn`.
        - Reader (`read_only=True`): beside the writers. The block reads one snapshot:
          what was committed when it first read, however long it lasts. A write in it
          fails ("attempt to write a readonly database").

        Tables of the same file can be written together:

            async with DB_COMPANY.transaction() as conn:
                await DB_COMPANY.save(company,        conn=conn)
                await DB_CACHE.save(cache_row,        conn=conn)

        Tables of different files cannot: SQLite has no atomic commit across them
        in WAL.
        """
        return self._read_block() if read_only else self._write_block()

    @contextlib.asynccontextmanager
    async def _read_block(self) -> AsyncIterator[_AwaitableConn]:
        """Beside the writers, without the lock: under WAL they do not conflict."""
        _, reader = await self._ensure_engines()
        try:
            with reader.connect() as conn:
                dbapi = _dbapi_of(conn)
                # A write fails: accepted and thrown away at the end of the block,
                # it looked like it had worked.
                dbapi.execute("PRAGMA query_only=1")
                try:
                    yield _AwaitableConn(conn)
                finally:
                    with contextlib.suppress(sqlite3.Error):
                        dbapi.execute("PRAGMA query_only=0")
        except Exception as e:
            if _db_closed(e):
                self._forget_engines()
            raise

    @contextlib.asynccontextmanager
    async def _write_block(self) -> AsyncIterator[_TransactionConn]:
        await self._ensure_engines()
        here = self._file.here()
        lock = here.lock
        if lock.locked():
            _refuse_to_wait_for_itself(self._file, "transaction()")
        # From the call: ten transactions queued here behind another process's lock
        # each waited the whole 30 s after the one before, the tenth 300 s.
        deadline = asyncio.get_running_loop().time() + _WRITE_LOCK_TIMEOUT
        await lock.acquire_from_block()
        try:
            here.owner = asyncio.current_task()
            writer, dbapi = await _open_write(self._file, deadline)
            conn = _TransactionConn(writer, dbapi, self._path_str, lock.thread)
            try:
                token = _open_transaction.set(conn)
                try:
                    yield conn
                finally:
                    with contextlib.suppress(ValueError):       # left in another context
                        _open_transaction.reset(token)
                await self._commit_block(conn, lock.thread)
            except BaseException as e:
                if await conn.undo() and not isinstance(e, asyncio.CancelledError):
                    raise asyncio.CancelledError() from e
                raise
            finally:
                conn.let_go()
            _after_commit(self._file, dbapi)
            for call in conn.on_commit:
                call()
            ticket = _ticket_after_commit(self._file, writer)
        except Exception as e:
            if _db_closed(e):
                self._forget_engines()
            raise
        finally:
            here.owner = None
            lock.release()
        # Committed and the lock released: the next transaction runs while this
        # one's fsync does.
        await _until_durable(ticket)

    async def _commit_block(self, conn: _TransactionConn, thread: _WriterThread) -> None:
        """In a thread if it waits for the disk (on a WAL file the fsync is shared, and
        waited for once the lock is released), or if it is long: it writes its pages
        to the WAL, 60 ms for 50,000 rows on the loop."""
        await conn.end()
        if (conn.writer.durable or conn.changes > _INLINE_LIMIT
                or _commits_off_loop(self._file)):
            await thread.run(functools.partial(_timed, self._file, conn.commit_now))
        else:
            _timed(self._file, conn.commit_now)
