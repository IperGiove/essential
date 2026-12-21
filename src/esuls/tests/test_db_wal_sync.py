"""Under synchronous=NORMAL the WAL goes to the disk between checkpoints.

SQLite fsyncs it only when it checkpoints, and a power cut undoes what came
after. Checkpoints stop the writers, so they are rare; these fsyncs do not, so
they are not. What has to hold:

* one starts every `_SYNC_FRAMES` pages, whoever writes and however;
* loop, reads and writes all go on meanwhile;
* it is best effort: it never fails a write, and a failure is made up for.
"""
import asyncio
import threading
import time
from dataclasses import dataclass

import pytest

import esuls.db_cli as db_cli
from esuls.db_cli import AsyncDB, IdModel

FRAMES = 60


@dataclass
class _Row(IdModel):
    name: str = ""


@pytest.fixture(autouse=True)
def _short(monkeypatch):
    monkeypatch.setattr(db_cli, "_SYNC_FRAMES", FRAMES)
    monkeypatch.setattr(db_cli, "_CHECKPOINT_FRAMES", 100_000)
    monkeypatch.setattr(db_cli, "_LOOK_EVERY", 4)


class _Spy:
    """Wraps `_fsync_wal`: how long the WAL was when each one started."""

    def __init__(self, monkeypatch):
        self.started: list[int] = []
        self.threads: list = []
        self.finished = 0
        self.hold = 0.0
        self.error = None
        self.together = self._now = 0
        real = db_cli._fsync_wal

        def _fsync_wal(path, sync_dir):
            self._now += 1
            self.together = max(self.together, self._now)
            self.started.append(_pages(path))
            self.threads.append(threading.current_thread())
            try:
                time.sleep(self.hold)
                if self.error is not None:
                    raise self.error
                real(path, sync_dir)
                self.finished += 1
            finally:
                self._now -= 1

        monkeypatch.setattr(db_cli, "_fsync_wal", _fsync_wal)


def _pages(path) -> int:
    """Pages in the current WAL."""
    n = 0
    while db_cli._wal_salts_at(str(path), n + 1) is not None:
        n += 1
    return n


@pytest.fixture
def spy(monkeypatch):
    return _Spy(monkeypatch)


@pytest.fixture
async def db(tmp_path, spy):
    d = AsyncDB(tmp_path / "sync.db", "rows", _Row)
    await d.count()
    yield d
    await d.close()


def _join(db):
    sync = db_cli._wal_syncs.get(str(db.db_path))
    if sync is not None and sync.thread is not None:
        sync.thread.join(5)


async def _by_save(db, i):
    await db.save(_Row(name=f"{i}"), skip_errors=False)


async def _by_transaction(db, i):
    async with db.transaction() as conn:
        await db.save(_Row(name=f"{i}"), conn=conn, skip_errors=False)


async def _by_batch(db, i):
    await db.save_batch([_Row(name=f"{i}")])


@pytest.mark.parametrize("write", [_by_save, _by_transaction, _by_batch])
async def test_the_wal_reaches_the_disk_every_so_many_pages(db, spy, write):
    for i in range(400):
        await write(db, i)
        await asyncio.sleep(0)
        _join(db)
    pages = _pages(db.db_path)
    assert pages > FRAMES * 8
    points = [0, *spy.started, pages]
    widest = max(b - a for a, b in zip(points, points[1:]))
    assert widest < FRAMES * 2, f"{widest} pages without an fsync"
    assert len(spy.started) <= pages // FRAMES + 1, "more often than needed"


async def test_loop_reads_and_writes_go_on_meanwhile(db, spy):
    spy.hold = 0.5
    i = 0
    while not spy.started:
        await db.save(_Row(name=f"{i}"), skip_errors=False)
        i += 1
    t0 = time.perf_counter()
    for j in range(100):
        await db.save(_Row(name=f"w{j}"), skip_errors=False)
    async with db.transaction() as conn:
        await db.save(_Row(name="t"), conn=conn, skip_errors=False)
    assert await db.count() == i + 101
    assert time.perf_counter() - t0 < 0.4
    assert spy.finished == 0, "it was over before anyone could look"
    assert threading.main_thread() not in spy.threads
    assert spy.together == 1


async def test_a_full_file_needs_none(tmp_path, monkeypatch):
    """There every commit waits for its own fsync."""
    started = []
    monkeypatch.setattr(db_cli, "_start_sync", lambda *a: started.append(a))
    for mode in ("FULL", "NORMAL"):
        db = AsyncDB(tmp_path / f"{mode}.db", "rows", _Row, synchronous=mode)
        await db.count()
        for i in range(60):
            await db.save(_Row(name=f"{i}"), skip_errors=False)
        assert _pages(db.db_path) > FRAMES * 2
        assert bool(started) is (mode == "NORMAL")
        await db.close()


async def test_a_wal_that_starts_over_is_counted_from_its_beginning(db, spy):
    for turn in range(3):
        spy.started.clear()
        for i in range(120):
            await db.save(_Row(name=f"{turn}-{i}"), skip_errors=False)
            _join(db)
        assert spy.started and spy.started[0] < FRAMES * 2, spy.started
        busy, log, done = await db.checkpoint()
        assert (busy, log) == (0, done)         # the next write starts it over


async def test_a_failure_fails_no_write_and_is_tried_again(db, spy):
    spy.error = OSError(5, "Input/output error")
    for i in range(160):
        assert await db.save(_Row(name=f"{i}"), skip_errors=False)
        _join(db)
    assert not spy.finished
    pages = _pages(db.db_path)
    assert pages > FRAMES * 4
    assert len(spy.started) > 2 * pages // FRAMES, "waited for the next pages"
    spy.error = None
    for i in range(20):
        await db.save(_Row(name=f"b{i}"), skip_errors=False)
        _join(db)
    # One for all that was waiting, and one if these 20 reached the next.
    assert 1 <= spy.finished <= 2


def test_a_loop_per_write_does_not_sync_at_every_write(tmp_path, spy):
    db = AsyncDB(tmp_path / "loops.db", "rows", _Row)
    for i in range(150):
        asyncio.run(db.save(_Row(name=f"{i}"), skip_errors=False))
        _join(db)
    assert 2 <= len(spy.started) <= _pages(db.db_path) // FRAMES + 1
    asyncio.run(db.close())


async def test_close_waits_for_it(tmp_path, spy):
    db = AsyncDB(tmp_path / "closing.db", "rows", _Row)
    await db.count()
    spy.hold = 0.3
    while not spy.started:
        await db.save(_Row(name="x"), skip_errors=False)
    await db.close()
    assert spy.finished == 1
    assert str(db.db_path) not in db_cli._wal_syncs


async def test_no_thread_is_left_behind(db, spy):
    for i in range(100):
        await db.save(_Row(name=f"{i}"), skip_errors=False)
    _join(db)
    assert spy.threads
    for thread in spy.threads:
        thread.join(2)
        assert not thread.is_alive()
