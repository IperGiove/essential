"""`_File`: one object per database file, and how long each thing in it lasts."""
import asyncio
import gc
import threading
from dataclasses import dataclass

import pytest
import sqlalchemy.exc as sa_exc
from sqlalchemy import text

import esuls.db_cli as db_cli
from esuls.db_cli import AsyncDB, IdModel


@dataclass
class _Row(IdModel):
    name: str = ""


async def test_every_asyncdb_of_a_file_meets_at_one_object(tmp_path):
    (tmp_path / "sub").mkdir()
    a = AsyncDB(tmp_path / "x.db", "rows", _Row)
    b = AsyncDB(tmp_path / "sub" / ".." / "x.db", "others", _Row)
    assert a._file is b._file
    assert a._file is not AsyncDB(tmp_path / "y.db", "rows", _Row)._file
    await a.save(_Row(id="1"), skip_errors=False)
    await b.save(_Row(id="1"), skip_errors=False)
    assert set(a._file.users) == {a, b}
    assert a._file.here().lock is b._file.here().lock
    await a.close()
    assert a._file.opened.reader is not None           # b still uses it
    await b.close()
    assert a._file.opened.reader is None


async def test_close_leaves_nothing_of_what_was_true_of_the_open_file(tmp_path):
    db = AsyncDB(tmp_path / "x.db", "rows", _Row, synchronous="FULL")
    await db.save(_Row(id="1"), skip_errors=False)
    was = db._file.opened
    assert was.reader and was.ready and was.in_wal and was.wal_fd.fd is not None
    await db.close()
    now, new = db._file.opened, db_cli._Opened(db._file.path)
    assert now is not was and was.wal_fd.fd is None
    for name in db_cli._Opened.__slots__:
        if name not in ("wal_fd", "wal_sync", "fewer_writers", "disposed"):
            assert getattr(now, name) == getattr(new, name), name
    assert now.wal_fd.fd is None and now.wal_sync.thread is None
    assert await db.save(_Row(id="2"), skip_errors=False) and await db.count() == 2
    await db.close()


async def test_an_open_file_stays_when_its_asyncdb_goes(tmp_path):
    """Dropped without close(): the next one finds the same connections."""
    db = AsyncDB(tmp_path / "x.db", "rows", _Row)
    await db.save(_Row(id="1"), skip_errors=False)
    path, reader = db._path_str, db._file.opened.reader
    del db
    gc.collect()
    again = AsyncDB(path, "rows", _Row)
    assert again._file.opened.reader is reader
    assert await again.count() == 1
    await again.close()


async def test_a_declared_full_outlives_the_file(tmp_path):
    async with AsyncDB(tmp_path / "x.db", "rows", _Row, synchronous="FULL") as db:
        await db.save(_Row(id="1"), skip_errors=False)
        path = db._path_str
    del db
    gc.collect()
    assert path not in db_cli._files
    async with AsyncDB(path, "rows", _Row) as db:
        await db.count()
        assert db._file.here().lock.writer().durable


async def test_a_file_to_distrust_is_remembered_without_an_asyncdb(tmp_path):
    db = AsyncDB(tmp_path / "x.db", "rows", _Row, synchronous="FULL")
    await db.count()
    path, db._file.fsync_failed = db._path_str, OSError(5, "Input/output error")
    del db
    gc.collect()
    again = AsyncDB(path, "rows", _Row)
    with pytest.raises(sa_exc.StatementError, match="Input/output error"):
        await again.save(_Row(id="1"))
    await again.close()                                 # empties the WAL
    assert await again.save(_Row(id="1"), skip_errors=False)
    await again.close()


async def test_the_writer_knows_how_its_file_is_synced(tmp_path):
    async with AsyncDB(tmp_path / "n.db", "rows", _Row) as normal, \
            AsyncDB(tmp_path / "f.db", "rows", _Row, synchronous="FULL") as full:
        for db, durable in ((normal, False), (full, True)):
            await db.save(_Row(id="1"), skip_errors=False)
            writer = db._file.here().lock.writer()
            assert (writer.durable, writer.shares_fsync) == (durable, durable)      # in WAL


async def test_the_writer_s_marks_do_not_outlive_a_transaction(tmp_path):
    async with AsyncDB(tmp_path / "x.db", "rows", _Row) as db:
        await db.count()
        dbapi = db._file.here().lock.writer().dbapi
        for how in ("block", "failed", "batch"):
            if how == "batch":
                assert await db.save_batch([_Row(id=str(i)) for i in range(5)]) == 5
            else:
                try:
                    async with db.transaction() as conn:
                        await db.save(_Row(id="a"), conn=conn)
                        await conn.execute(text("SELECT 1"))    # SQLAlchemy takes part
                        assert dbapi.ours and not dbapi.begun
                        if how == "failed":
                            raise ValueError
                except ValueError:
                    pass
            assert not dbapi.ours and not dbapi.begun, how


def test_a_loop_keeps_nothing_of_a_file_closed_in_another(tmp_path):
    """Its connections go at once. What is left is the loop's own to drop: done from
    another thread, a block found itself with another lock halfway through."""
    db = AsyncDB(tmp_path / "x.db", "rows", _Row)
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever)
    thread.start()

    def _there(coro):
        return asyncio.run_coroutine_threadsafe(coro, loop).result(10)

    async def _kept_of():
        return dict(db_cli._this_loop().files)

    async def _kept():
        return list(await _kept_of())

    try:
        assert _there(db.save(_Row(id="1"), skip_errors=False))
        assert _there(db.get_by_id("1")) and _there(_kept()) == [db._file]
        (here,) = _there(_kept_of()).values()
        asyncio.run(db.close())
        assert here.read_conn is None and here.lock._writer is None
        assert here.lock.turn.fd is None
        assert _there(db.get_by_id("1")).id == "1"          # and it opens again
        asyncio.run(db.close())
        other = AsyncDB(tmp_path / "y.db", "rows", _Row)
        assert _there(other.count()) == 0
        assert _there(_kept()) == [other._file]
        _there(other.close())
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join()
        loop.close()


async def test_what_a_loop_keeps_goes_with_the_last_close(tmp_path):
    a = AsyncDB(tmp_path / "x.db", "rows", _Row, synchronous="FULL")
    b = AsyncDB(tmp_path / "x.db", "others", _Row)
    await a.save(_Row(id="1"), skip_errors=False)
    await b.save(_Row(id="1"), skip_errors=False)
    here = a._file.here()
    assert here is b._file.here() and here.queue.pending is here.lock.pending
    await a.close()
    assert b._file in db_cli._this_loop().files
    await b.close()
    assert not db_cli._this_loop().files
