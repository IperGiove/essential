"""Several event loops of one process on a file: each writes on a connection of its own."""
import asyncio
import contextlib
import errno
import functools
import os
import sqlite3
import sys
import threading
import time

import pytest

import esuls.db_cli as db_cli
from esuls.db_cli import AsyncDB
from esuls.tests._common import TestItem

linux = pytest.mark.skipif(sys.platform != "linux", reason="reads /proc")


def _writer(db):
    return db._file.here().lock.writer()


def _names(path):
    with contextlib.closing(sqlite3.connect(path, timeout=0)) as conn:
        return {name for (name,) in conn.execute("SELECT name FROM items")}


def _open_files(path):
    out = []
    for fd in os.listdir("/proc/self/fd"):
        with contextlib.suppress(OSError):
            if os.readlink(f"/proc/self/fd/{fd}").startswith(str(path)):
                out.append(fd)
    return out


class _InAThread:
    """An event loop that runs in a thread of its own."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever)
        self.thread.start()

    def start(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def run(self, coro):
        return self.start(coro).result(20)

    def stop(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join()
        self.loop.close()


@pytest.fixture
def elsewhere():
    there = _InAThread()
    yield there
    there.stop()


async def _until(what, seconds=5):
    end = time.monotonic() + seconds
    while not what():
        assert time.monotonic() < end
        await asyncio.sleep(0.005)


async def test_each_loop_writes_on_a_connection_of_its_own(temp_db, elsewhere):
    async def _mine(db):
        return _writer(db)
    async with AsyncDB(temp_db, "items", TestItem) as db:
        await db.save(TestItem(name="here"), skip_errors=False)
        there = await asyncio.to_thread(elsewhere.run, _mine(db))
        assert there is not _writer(db)
        assert db._file.opened.writers == {there, _writer(db)}


def test_a_loop_that_ends_leaves_its_connection_to_the_next(temp_db):
    """Opening one costs as much as the rest of `asyncio.run(db.save(x))`."""
    db, seen = AsyncDB(temp_db, "items", TestItem), []

    async def _save(name):
        await db.save(TestItem(name=name), skip_errors=False)
        seen.append(_writer(db))

    for k in range(3):
        asyncio.run(_save(f"run{k}"))
    loop = asyncio.new_event_loop()
    loop.run_until_complete(_save("closed at once"))
    loop.close()
    asyncio.run(_save("last"))
    assert len(set(map(id, seen))) == 1
    asyncio.run(db.close())


def test_no_more_connections_are_kept_than_a_few(temp_db):
    db = AsyncDB(temp_db, "items", TestItem)
    asyncio.run(db.count())
    together = threading.Barrier(7)

    async def _save(k):
        await db.save(TestItem(name=str(k)), skip_errors=False)
        together.wait(10)

    threads = [threading.Thread(target=lambda k=k: asyncio.run(_save(k))) for k in range(7)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    opened = db._file.opened
    assert len(opened.spare) == len(opened.writers) == db_cli._SPARE_WRITERS
    asyncio.run(db.close())
    assert not opened.writers


async def test_close_waits_for_the_transaction_of_another_loop(temp_db, elsewhere):
    db, started, go = AsyncDB(temp_db, "items", TestItem), threading.Event(), threading.Event()

    async def _block():
        async with db.transaction() as conn:
            await db.save(TestItem(name="a"), conn=conn, skip_errors=False)
            started.set()
            await asyncio.to_thread(go.wait)
            await db.save(TestItem(name="b"), conn=conn, skip_errors=False)

    block = elsewhere.start(_block())
    await asyncio.to_thread(started.wait)
    closing = asyncio.create_task(db.close())
    await asyncio.sleep(0.1)
    assert not closing.done()
    go.set()
    await asyncio.wait_for(closing, 5)
    await asyncio.wrap_future(block)
    assert _names(temp_db) == {"a", "b"}


@linux
async def test_a_file_closed_in_one_loop_has_no_descriptor_left(temp_db, elsewhere):
    db = AsyncDB(temp_db, "items", TestItem)
    for run in (elsewhere.run, None):
        coro = db.save(TestItem(name="x"), skip_errors=False)
        await (asyncio.to_thread(run, coro) if run else coro)
    await db.close()
    assert _open_files(temp_db) == []


async def test_two_loops_that_close_together_do_not_wait_for_each_other(temp_db, elsewhere):
    db = AsyncDB(temp_db, "items", TestItem)
    for k in range(20):
        await db.save(TestItem(name=f"here{k}"), skip_errors=False)
        await asyncio.to_thread(
            elsewhere.run, db.save(TestItem(name=f"there{k}"), skip_errors=False))
        t = time.monotonic()
        there = asyncio.wrap_future(elsewhere.start(db.close()))
        await asyncio.gather(db.close(), there)
        assert time.monotonic() - t < 5
    assert len(_names(temp_db)) == 40


async def test_a_writer_opened_as_another_loop_closes_is_as_durable(temp_db, monkeypatch):
    """The file was closed between the engine's opening and the writer's: the writer took
    the mode of a file nobody had opened yet, NORMAL, and confirmed without an fsync."""
    db = AsyncDB(temp_db, "items", TestItem, synchronous="FULL")
    await db.count()
    await db.close()
    real = db_cli._open

    def _closed_just_after(file):
        opened = real(file)
        monkeypatch.undo()
        file.shut().reader.dispose()
        return opened
    monkeypatch.setattr(db_cli, "_open", _closed_just_after)
    assert _writer(db).durable
    assert _writer(db).durable
    await db.close()


async def test_a_row_saved_during_a_turn_does_not_end_it(temp_db, monkeypatch):
    """With another loop or process waiting: 7,000 rows a second, not 48,000."""
    monkeypatch.setattr(db_cli, "_TURN_SECONDS", 60.0)
    async with AsyncDB(temp_db, "items", TestItem) as db:
        lock = db._file.here().lock
        await db.count()
        await _until(lambda: not lock.turn.held)        # the one the table was made in
        await db.save(TestItem(name="nobody waits"), skip_errors=False)
        assert not lock.turn.held
        async with lock:                # as after waiting for it
            assert lock.turn.take()
        for k in range(5):
            await db.save(TestItem(name=str(k)), skip_errors=False)
            assert lock.turn.held
        monkeypatch.setattr(db_cli, "_TURN_SECONDS", 0.0)
        await db.save(TestItem(name="too long"), skip_errors=False)
        assert not lock.turn.held


# ─── one fsync for several loops ─────────────────────────────────────────


def _in_threads(*calls):
    """What each raised, if anything; each begins once the one before is under way."""
    told = [None] * len(calls)

    def _run(i, call):
        try:
            call()
        except OSError as e:
            told[i] = e
    threads = [threading.Thread(target=_run, args=(i, c)) for i, c in enumerate(calls)]
    for thread in threads:
        thread.start()
        time.sleep(0.05)
    for thread in threads:
        thread.join(10)
    return told


@pytest.fixture
def durable(temp_db):
    db = AsyncDB(temp_db, "items", TestItem, synchronous="FULL")
    asyncio.run(db.save(TestItem(name="a"), skip_errors=False))
    yield db
    asyncio.run(db.close())


def test_loops_that_wait_for_an_fsync_share_the_next(durable, monkeypatch):
    synced = []
    monkeypatch.setattr(db_cli, "_sync_fd", lambda fd: (synced.append(fd), time.sleep(0.3)))
    sync = functools.partial(db_cli._fsync_wal, durable._file.opened, False)
    assert _in_threads(sync, sync, sync, sync) == [None] * 4
    # The first's began before the others asked, and may have missed their commits.
    assert len(synced) == 2


def test_an_fsync_that_did_not_begin_covers_nobody(durable, monkeypatch):
    """The second has no descriptor left to open the -wal with; the third, which asked
    when it did, was told that its commit was safe."""
    synced, opens, real = [], [], db_cli._WalFd.keep

    def _keep(kept, wal):
        opens.append(wal)
        if len(opens) == 2:
            raise OSError(errno.EMFILE, "Too many open files")
        return real(kept, wal)
    monkeypatch.setattr(db_cli._WalFd, "keep", _keep)
    monkeypatch.setattr(db_cli, "_sync_fd", lambda fd: (synced.append(fd), time.sleep(0.2)))
    sync = functools.partial(db_cli._fsync_wal, durable._file.opened, False)
    first, second, third = _in_threads(sync, sync, sync)
    assert first is None and third is None
    assert second is not None and second.errno == errno.EMFILE
    assert len(synced) == 2


def test_a_shared_fsync_that_fails_fails_for_all(durable, monkeypatch):
    calls = []

    def _sync_fd(fd):
        calls.append(fd)
        time.sleep(0.2)
        if len(calls) == 2:
            raise OSError(errno.EIO, "Input/output error")
    monkeypatch.setattr(db_cli, "_sync_fd", _sync_fd)
    opened = durable._file.opened
    sync = functools.partial(db_cli._fsync_wal, opened, False)
    first, second, third = _in_threads(sync, sync, sync)
    assert first is None and len(calls) == 2
    assert isinstance(second, db_cli._FsyncFailed) and isinstance(third, db_cli._FsyncFailed)
    opened.wal_fd.failed = None
