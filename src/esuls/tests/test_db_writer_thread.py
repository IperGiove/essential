"""Durable COMMITs, batches and scans run in one thread per file, kept ready.

What has to hold:

* the write lock is held until the job is over, even if its caller is cancelled;
* outcomes and errors reach the caller;
* the file does not stay locked behind the loop's thread pool, nor behind
  another file's work;
* no thread is left once the loop, or the file, is done with.
"""
import asyncio
import contextvars
import sqlite3
import threading
import time
import weakref
from dataclasses import dataclass, field

import pytest
import sqlalchemy.exc as sa_exc

import esuls.db_cli as db_cli
from esuls.db_cli import AsyncDB, IdModel, _WriterThread


@dataclass
class _Row(IdModel):
    name: str = field(default="", metadata={"unique": True})


@pytest.fixture
async def db(tmp_path):
    d = AsyncDB(tmp_path / "w.db", "rows", _Row, synchronous="FULL")
    await d.count()
    yield d
    await d.close()


@pytest.fixture
async def worker():
    w = _WriterThread()
    yield w
    w.stop()


def _ours() -> list:
    return [t for t in threading.enumerate() if t.name == "esuls-writer"]


@pytest.fixture
def jobs(monkeypatch):
    """The thread each job ran in."""
    ran = []
    real = _WriterThread.submit

    def _submit(self, fn):
        def _noted():
            if threading.current_thread().name == "esuls-writer":  # not the fsyncs'
                ran.append(threading.current_thread())
            return fn()
        return real(self, _noted)

    monkeypatch.setattr(_WriterThread, "submit", _submit)
    return ran


# ─── who uses it ─────────────────────────────────────────────────────────

async def test_every_durable_commit_shares_one_thread(db, jobs):
    for i in range(3):
        async with db.transaction() as conn:
            await db.save(_Row(name=f"t{i}"), conn=conn, skip_errors=False)
    await asyncio.gather(*(db.save(_Row(name=f"s{i}"), skip_errors=False) for i in range(5)))
    await db.save_batch([_Row(name="b1"), _Row(name="b2")])
    assert len(jobs) >= 5
    assert set(jobs) == set(_ours()) and len(set(jobs)) == 1
    assert await db.count() == 10


async def test_a_commit_does_not_hold_the_file_behind_the_thread_pool(db):
    """The pool is full of long reads: the COMMIT goes on, and frees the file;
    and since its fsync has a thread of its own too, the write returns (found
    re-running the audit on 0.27.0: it waited behind the reads)."""
    loop = asyncio.get_running_loop()
    release = threading.Event()
    blockers = [loop.run_in_executor(None, release.wait) for _ in range(64)]
    other = sqlite3.connect(db.db_path, timeout=0, isolation_level=None)
    try:
        write = asyncio.create_task(db.save(_Row(name="a"), skip_errors=False))
        seen = 0
        for _ in range(500):
            seen = other.execute("SELECT COUNT(*) FROM rows").fetchone()[0]
            if seen:
                break
            await asyncio.sleep(0.005)
        assert seen == 1
        other.execute("BEGIN IMMEDIATE")
        other.execute("ROLLBACK")
        assert await asyncio.wait_for(write, 5)
    finally:
        release.set()
        other.close()
        await asyncio.gather(*blockers)
    assert await write


async def test_a_file_does_not_wait_for_another(tmp_path, db):
    second = AsyncDB(tmp_path / "second.db", "rows", _Row, synchronous="FULL")
    await second.save(_Row(name="a"), skip_errors=False)
    lock = await db._get_write_lock()
    release = threading.Event()
    async with lock:
        long = asyncio.create_task(lock.thread.run(lambda: release.wait(10)))
        await asyncio.sleep(0.02)
        try:
            await asyncio.wait_for(second.save(_Row(name="b"), skip_errors=False), 5)
            assert not long.done()
        finally:
            release.set()
        assert await long
    await second.close()


# ─── outcomes ────────────────────────────────────────────────────────────

async def test_outcomes_errors_and_context_come_through(worker):
    var = contextvars.ContextVar("var", default="none")
    var.set("the caller's")
    assert await worker.run(var.get) == "the caller's"
    with pytest.raises(ZeroDivisionError):
        await worker.run(lambda: 1 / 0)
    assert await worker.run(lambda: 42) == 42


async def test_an_error_in_a_batch_is_the_callers(db):
    await db.save(_Row(name="taken"), skip_errors=False)
    with pytest.raises(sa_exc.IntegrityError):
        await db.save_batch([_Row(name="new"), _Row(name="taken")])
    assert [r.name for r in await db.find()] == ["taken"]
    await db.save(_Row(name="next"), skip_errors=False)


# ─── cancellation ────────────────────────────────────────────────────────

@pytest.mark.parametrize("cancels", [1, 3])
async def test_a_cancelled_caller_still_waits_for_the_job(worker, cancels):
    running, release, over = threading.Event(), threading.Event(), []

    def _job():
        running.set()
        release.wait(5)
        over.append(True)

    task = asyncio.create_task(worker.run(_job))
    await asyncio.to_thread(running.wait)
    for _ in range(cancels):
        task.cancel()
        await asyncio.sleep(0.02)
    assert not task.done(), "it gave the connection up under the job"
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert over == [True]
    assert await worker.run(lambda: "fine") == "fine"


async def test_a_job_that_fails_after_its_caller_left_is_quiet(worker, caplog):
    running, release = threading.Event(), threading.Event()

    def _job():
        running.set()
        release.wait(5)
        raise ZeroDivisionError

    task = asyncio.create_task(worker.run(_job))
    await asyncio.to_thread(running.wait)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not caplog.records


async def test_a_cancelled_transaction_frees_the_file_after_its_commit(db, monkeypatch):
    committing, release = threading.Event(), threading.Event()
    real = _WriterThread.submit

    def _slow(self, fn):
        def _held():
            committing.set()
            release.wait(5)
            return fn()
        return real(self, _held)

    monkeypatch.setattr(_WriterThread, "submit", _slow)

    async def _write():
        async with db.transaction() as conn:
            await db.save(_Row(name="a"), conn=conn, skip_errors=False)

    task = asyncio.create_task(_write())
    await asyncio.to_thread(committing.wait)
    task.cancel()
    await asyncio.sleep(0.02)
    lock = await db._get_write_lock()
    assert lock.locked() and not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    monkeypatch.undo()
    assert not lock.locked()
    assert [r.name for r in await db.find()] == ["a"]       # COMMIT had begun
    await db.save(_Row(name="b"), skip_errors=False)


# ─── nothing left behind ─────────────────────────────────────────────────

def test_the_thread_ends_with_the_loop(tmp_path):
    """Before `asyncio.run()` returns, and without `close()`."""
    db = AsyncDB(tmp_path / "l.db", "rows", _Row, synchronous="FULL")

    async def _write(i):
        await db.save(_Row(name=f"{i}"), skip_errors=False)
        assert len(_ours()) == 1

    for i in range(3):
        asyncio.run(_write(i))
        assert not _ours()
    asyncio.run(db.close())


async def test_the_thread_ends_with_close(tmp_path):
    db = AsyncDB(tmp_path / "c.db", "rows", _Row, synchronous="FULL")
    await db.save(_Row(name="a"), skip_errors=False)
    assert _ours()
    await db.close()
    assert not _ours()
    await db.save(_Row(name="b"), skip_errors=False)        # and starts again
    assert await db.count() == 2
    await db.close()


async def test_stop_returns_once_the_thread_is_gone(worker):
    for i in range(50):
        assert await worker.run(lambda: i) == i
        worker.stop()
        assert not _ours()
    worker.stop()                                           # nothing to stop


async def test_an_idle_thread_ends_by_itself(worker, monkeypatch):
    monkeypatch.setattr(db_cli, "_WRITER_THREAD_IDLE", 0.02)
    for i in range(5):
        assert await worker.run(lambda: i) == i
        deadline = time.monotonic() + 5
        while _ours() and time.monotonic() < deadline:
            await asyncio.sleep(0.005)
        assert not _ours()


async def test_no_job_is_lost_as_the_thread_gives_up(worker, monkeypatch):
    """Jobs that arrive just when it has been idle for long enough."""
    monkeypatch.setattr(db_cli, "_WRITER_THREAD_IDLE", 0.001)
    for i in range(400):
        assert await asyncio.wait_for(worker.run(lambda: i), 5) == i
        await asyncio.sleep(0.0008 + (i % 5) * 0.0002)


async def test_an_idle_thread_keeps_nothing_alive(worker):
    class _Thing:
        pass

    thing = _Thing()
    ref = weakref.ref(thing)
    await worker.run(lambda t=thing: t and None)
    del thing
    await asyncio.sleep(0.05)
    assert _ours() and ref() is None
