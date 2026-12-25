"""What an event loop leaves under way when it ends must not touch the next one's writes.

The writer connection is one per file in the process. A loop closed at once
(`run_until_complete()`, then `close()`) may leave there a checkpoint or a batch at
work in a thread, or a task inside a `transaction()`, whose clean-up runs whenever the
garbage collector destroys it.
"""
import asyncio
import contextlib
import gc
import logging
import sqlite3
import threading
import time

import pytest

import esuls.db_cli as db_cli
from esuls.db_cli import AsyncDB
from esuls.tests._common import TestItem

pytestmark = pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")


@pytest.fixture(autouse=True)
def _quiet():
    """asyncio's "Task was destroyed but it is pending!", which is the point here."""
    log = logging.getLogger("asyncio")
    level = log.level
    log.setLevel(logging.CRITICAL)
    yield
    gc.collect()
    log.setLevel(level)


def _closed_at_once(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _names(path):
    with contextlib.closing(sqlite3.connect(path, timeout=0)) as conn:
        return {name for (name,) in conn.execute("SELECT name FROM items")}


def _free(path):
    """Whether another program could write to the file now."""
    with contextlib.closing(sqlite3.connect(path, timeout=0, isolation_level=None)) as conn:
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            return False
        return True


async def _block(db, names, meanwhile=lambda: None):
    async with db.transaction() as conn:
        for name in names:
            await db.save(TestItem(name=name, value=0), conn=conn)
            meanwhile()
            await asyncio.sleep(0.002)


def _slowly(monkeypatch, name, seconds):
    real = getattr(db_cli, name)

    def _slow(*args):
        time.sleep(seconds)
        return real(*args)
    monkeypatch.setattr(db_cli, name, _slow)


def test_a_checkpoint_left_at_work_does_not_end_the_next_loops_transaction(temp_db, monkeypatch):
    monkeypatch.setattr(db_cli, "_CHECKPOINT_FRAMES", 5)
    db = AsyncDB(temp_db, "items", TestItem)
    _closed_at_once(db.count())
    _slowly(monkeypatch, "_checkpoint_file", 0.03)
    for k in range(3):
        _closed_at_once(db.save_batch([TestItem(name=f"b{k}.{i}", value=i) for i in range(400)]))
        assert any(t.name == "esuls-checkpoint" for t in threading.enumerate())
        names = {f"t{k}.{i}" for i in range(20)}
        _closed_at_once(_block(db, sorted(names)))
        assert names <= _names(temp_db)
    asyncio.run(db.close())


def test_a_batch_left_at_work_is_whole_and_apart(temp_db, monkeypatch):
    """The loop is closed while its batch runs in the thread, and another one, in a
    thread of the program, waits to write."""
    db = AsyncDB(temp_db, "items", TestItem)
    _closed_at_once(db.count())
    written = threading.Event()
    real = db_cli._still_open

    def _still_open(*args):             # the rows are there, the COMMIT is next
        if threading.current_thread().name == "esuls-writer" and not written.is_set():
            written.set()
            time.sleep(0.2)
        return real(*args)
    monkeypatch.setattr(db_cli, "_still_open", _still_open)

    async def _leave():
        batch = asyncio.create_task(
            db.save_batch([TestItem(name=f"b{i}", value=i) for i in range(50)]))
        await asyncio.to_thread(written.wait)
        del batch

    names = {f"t{i}" for i in range(20)}
    errors = []

    def _other_loop():
        written.wait(10)
        try:
            asyncio.run(_block(db, sorted(names)))
        except Exception as e:
            errors.append(e)

    other = threading.Thread(target=_other_loop)
    other.start()
    _closed_at_once(_leave())
    _closed_at_once(db.count())         # finds the closed loop, and ends it
    other.join(40)
    there = _names(temp_db)
    assert not errors
    assert names <= there
    assert len(there - names) in (0, 50)
    asyncio.run(db.close())


async def _left_inside(db, name, through_sqlalchemy):
    """Ends with a task still inside its block."""
    inside = asyncio.Event()

    async def _forever():
        async with db.transaction() as conn:
            if through_sqlalchemy:
                conn.exec_driver_sql("SELECT 1")
            await db.save(TestItem(name=name, value=0), conn=conn)
            inside.set()
            await asyncio.sleep(3600)
    task = asyncio.create_task(_forever())
    await inside.wait()
    del task


@pytest.mark.parametrize("through_sqlalchemy", [False, True])
def test_a_block_left_open_is_undone_and_touches_no_other(temp_db, through_sqlalchemy):
    db = AsyncDB(temp_db, "items", TestItem)
    _closed_at_once(db.count())
    gc.disable()                        # it comes when we say
    try:
        for k in range(3):
            _closed_at_once(_left_inside(db, f"left{k}", through_sqlalchemy))
            names = {f"t{k}.{i}" for i in range(6)}
            _closed_at_once(_block(db, sorted(names), meanwhile=gc.collect))
            assert names <= _names(temp_db)
    finally:
        gc.enable()
    assert not any(name.startswith("left") for name in _names(temp_db))
    asyncio.run(db.close())


def test_a_loop_that_only_reads_frees_the_file_of_a_block_left_open(temp_db):
    db = AsyncDB(temp_db, "items", TestItem)
    _closed_at_once(_left_inside(db, "left", False))
    assert not _free(temp_db)
    assert asyncio.run(db.find(limit=1)) == []
    assert _free(temp_db)
    asyncio.run(db.close())


def test_a_loop_already_running_does_not_wait_for_one_that_was_closed(temp_db):
    db = AsyncDB(temp_db, "items", TestItem)
    ready, go = threading.Event(), threading.Event()
    took = []

    def _other_loop():
        async def _main():
            await db.save(TestItem(name="before", value=0))
            ready.set()
            await asyncio.to_thread(go.wait)
            t0 = time.monotonic()
            await db.save(TestItem(name="after", value=0), skip_errors=False)
            took.append(time.monotonic() - t0)
        asyncio.run(_main())

    other = threading.Thread(target=_other_loop)
    other.start()
    ready.wait(10)
    _closed_at_once(_left_inside(db, "left", False))
    go.set()
    other.join(40)
    assert took and took[0] < 5
    assert _names(temp_db) == {"before", "after"}
    asyncio.run(db.close())


def test_settings_of_a_migration_left_halfway_do_not_stay(temp_db, tmp_path):
    """Foreign keys off, and an authorizer that refuses BEGIN: they were the
    connection's, and the next loop's too."""
    asyncio.run(_closing(AsyncDB(temp_db, "items", TestItem)))
    started = tmp_path / "started"
    (tmp_path / "migrations").mkdir()
    (tmp_path / "migrations" / "0001_slow.py").write_text(
        "import asyncio, pathlib\n"
        "version = 1\ndescription = 'slow the first time'\n"
        f"started = pathlib.Path({str(started)!r})\n"
        "async def upgrade(conn):\n"
        "    if not started.exists():\n"
        "        started.touch()\n"
        "        await asyncio.sleep(3600)\n"
    )
    db = AsyncDB(temp_db, "items", TestItem)

    async def _leave():
        task = asyncio.create_task(db.count())
        while not started.exists():
            await asyncio.sleep(0.005)
        del task

    _closed_at_once(_leave())

    async def _after():
        await db.save(TestItem(name="a", value=1), skip_errors=False)
        async with db.transaction() as conn:
            return conn.exec_driver_sql("PRAGMA foreign_keys").scalar()
    assert asyncio.run(_after()) == 1
    asyncio.run(db.close())


async def _closing(db):
    async with db:
        await db.count()
