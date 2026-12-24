"""`_File`: one object per database file, and how long each thing in it lasts."""
import gc
from dataclasses import dataclass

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
    assert (await a._get_write_lock()) is (await b._get_write_lock())
    await a.close()
    assert a._file.opened.engines is not None           # b still uses it
    await b.close()
    assert a._file.opened.engines is None


async def test_close_leaves_nothing_of_what_was_true_of_the_open_file(tmp_path):
    db = AsyncDB(tmp_path / "x.db", "rows", _Row, synchronous="FULL")
    await db.save(_Row(id="1"), skip_errors=False)
    was = db._file.opened
    assert was.engines and was.ready and was.in_wal and was.wal_fd.fd is not None
    await db.close()
    now, new = db._file.opened, db_cli._Opened(db._file.path)
    assert now is not was and was.wal_fd.fd is None
    for name in db_cli._Opened.__slots__:
        if name not in ("wal_fd", "wal_sync"):
            assert getattr(now, name) == getattr(new, name), name
    assert now.wal_fd.fd is None and now.wal_sync.thread is None
    assert await db.save(_Row(id="2"), skip_errors=False) and await db.count() == 2
    await db.close()


async def test_an_open_file_stays_when_its_asyncdb_goes(tmp_path):
    """Dropped without close(): the next one finds the same connections."""
    db = AsyncDB(tmp_path / "x.db", "rows", _Row)
    await db.save(_Row(id="1"), skip_errors=False)
    path, engines = db._path_str, db._file.opened.engines
    del db
    gc.collect()
    again = AsyncDB(path, "rows", _Row)
    assert again._file.opened.engines is engines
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
        assert db_cli._is_durable(db._file.opened.engines[0])


async def test_a_file_to_distrust_is_remembered_without_an_asyncdb(tmp_path):
    db = AsyncDB(tmp_path / "x.db", "rows", _Row, synchronous="FULL")
    await db.count()
    path, db._file.fsync_failed = db._path_str, OSError(5, "Input/output error")
    del db
    gc.collect()
    again = AsyncDB(path, "rows", _Row)
    assert not await again.save(_Row(id="1"))
    await again.close()                                 # empties the WAL
    assert await again.save(_Row(id="1"), skip_errors=False)
    await again.close()
