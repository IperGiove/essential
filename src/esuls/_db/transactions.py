"""`AsyncDB`: `transaction()`.
"""
import asyncio
import contextlib
import functools
import sqlite3
from types import TracebackType

import sqlalchemy.exc as sa_exc

from .block import _AwaitableConn, _TransactionConn
from .checkpoints import _after_commit
from .connections import _WRITE_LOCK_TIMEOUT, _dbapi_of
from .errors import _db_closed
from .fsync import _commits_off_loop, _ticket_after_commit, _timed, _until_durable
from .lifecycle import _Lifecycle
from .locks import _open_transaction, _open_write, _refuse_to_wait_for_itself
from .models import SchemaType
from .threads import _INLINE_LIMIT, _cancel_due, _step_if_due, _stopped_here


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
          what was committed when it first read, until its end, or until a
          `conn.commit()`, a `conn.rollback()` or a `COMMIT` in SQL, which are not refused
          here. A write in it fails ("attempt to write a readonly database").

        Tables of the same file can be written together:

            async with DB_COMPANY.transaction() as conn:
                await DB_COMPANY.save(company,        conn=conn)
                await DB_CACHE.save(cache_row,        conn=conn)

        Tables of different files cannot: SQLite has no atomic commit across them
        in WAL.
        """
        return _ReadBlock(self) if read_only else _WriteBlock(self)


class _ReadBlock(contextlib.AbstractAsyncContextManager[_AwaitableConn]):
    """Beside the writers, without the lock: under WAL they do not conflict."""

    def __init__(self, db: _Transactions) -> None:
        self.db = db

    async def __aenter__(self) -> _AwaitableConn:
        reader = await self.db._ensure_open()
        try:
            self.conn = reader.connect()
            # A write fails: accepted and thrown away at the end of the block, it looked
            # like it had worked.
            _dbapi_of(self.conn).execute("PRAGMA query_only=1")
        except Exception as e:
            self._if_closed(e)
            raise
        return _AwaitableConn(self.conn)

    async def __aexit__(
        self, kind: type[BaseException] | None, error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        with self.conn, contextlib.suppress(sqlite3.Error, sa_exc.SQLAlchemyError):
            _dbapi_of(self.conn).execute("PRAGMA query_only=0")
        self._if_closed(error)

    def _if_closed(self, error: BaseException | None) -> None:
        if isinstance(error, Exception) and _db_closed(error):
            self.db._forget_reader()


class _WriteBlock(contextlib.AbstractAsyncContextManager[_AwaitableConn]):
    """The one block that writes to the file, from its BEGIN to its COMMIT. A class, not
    a generator: see `_TransactionToTakeOver`."""

    def __init__(self, db: _Transactions) -> None:
        self.db = db

    async def __aenter__(self) -> _TransactionConn:
        file = self.db._file
        try:
            await self.db._opened()
            here = self.here = file.here()
            if here.lock.locked():
                _refuse_to_wait_for_itself(file, "transaction()")
        except Exception:
            await _step_if_due()
            raise
        # From the call: ten transactions queued here behind another process's lock
        # each waited the whole 30 s after the one before, the tenth 300 s.
        deadline = asyncio.get_running_loop().time() + _WRITE_LOCK_TIMEOUT
        await here.lock.acquire_from_block()
        try:
            here.owner = asyncio.current_task()
            await _step_if_due()
            writer, dbapi = await _open_write(here.lock, deadline)
            self.conn = _TransactionConn(writer, dbapi, file.path, here.lock.thread)
        except BaseException as e:
            self._let_go(e)
            raise
        self.token = _open_transaction.set(self.conn)
        return self.conn

    async def __aexit__(
        self, kind: type[BaseException] | None, error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        with contextlib.suppress(ValueError):           # left in another context
            _open_transaction.reset(self.token)
        conn, file = self.conn, self.db._file
        try:
            try:
                if error is not None:
                    await self._undo(error)
                    return
                try:
                    await self._commit()
                except BaseException as e:
                    await self._undo(e)
                    raise
            finally:
                conn.let_go()
            _after_commit(file, conn.writer)
            for call in conn.on_commit:
                call()
            ticket = _ticket_after_commit(file, conn.writer)
        except BaseException as e:
            error = e
            raise
        finally:
            self._let_go(error)
        # Committed and the lock released: the next transaction runs while this
        # one's fsync does.
        await _until_durable(ticket)

    async def _undo(self, error: BaseException) -> None:
        cancelled = await self.conn.undo()
        if cancelled is None or (
                isinstance(error, asyncio.CancelledError) and (cancelled.args or not error.args)):
            return
        new = asyncio.CancelledError(*cancelled.args)
        try:
            raise new from error
        finally:
            new.__context__ = None      # see `_WriterThread.run`

    def _let_go(self, error: BaseException | None) -> None:
        self.here.owner = None
        self.here.lock.release()
        if isinstance(error, Exception) and _db_closed(error):
            self.db._forget_reader()

    async def _commit(self) -> None:
        """In a thread if it waits for the disk (on a WAL file the fsync is shared, and
        waited for once the lock is released), or if it is long: it writes its pages
        to the WAL, 60 ms for 50,000 rows on the loop."""
        conn, file = self.conn, self.db._file
        if _cancel_due():
            _stopped_here()       # in its thread, the COMMIT would go on
        await conn.end()
        if (conn.writer.durable or conn.changes > _INLINE_LIMIT
                or _commits_off_loop(file)):
            await self.here.lock.thread.run(functools.partial(_timed, file, conn.commit_now))
        else:
            _timed(file, conn.commit_now)
