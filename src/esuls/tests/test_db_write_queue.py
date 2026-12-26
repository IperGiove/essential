"""The queue of point writes that found the writer busy: who gets into a group, who
fails and when, and what a caller is told (`esuls._db.writes`)."""
import asyncio
import contextvars
import sqlite3
import threading
from dataclasses import dataclass

import pytest
import pytest_asyncio

import esuls.db_cli as db_cli
from esuls.db_cli import AsyncDB, IdModel


@dataclass
class _Row(IdModel):
    n: int = 0


@pytest_asyncio.fixture
async def rows(tmp_path):
    db = AsyncDB(tmp_path / "x.db", "rows", _Row)
    await db.count()
    yield db
    await db.close()


def _queued(deadline: float, done: bool = False) -> "db_cli._Queued":
    fut = asyncio.get_running_loop().create_future()
    if done:
        fut.cancel()
    return db_cli._Queued(None, (), fut, deadline, False)


def _save(db, id: str) -> asyncio.Task:
    """A save by a task that is no part of the transaction under way here."""
    return asyncio.create_task(
        db.save(_Row(id=id), skip_errors=False), context=contextvars.Context())


async def _until(condition):
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.001)


async def test_a_group_leaves_out_who_gave_up_and_who_is_late(rows, monkeypatch):
    queue = rows._file.here().queue
    late, gone, a, b, c = (_queued(1.0), _queued(9.0, done=True), _queued(9.0),
                           _queued(9.0), _queued(9.0))
    queue.pending.extend((late, gone, a, b, c))
    monkeypatch.setattr(db_cli, "_MAX_GROUP", 2)
    batch: list = []
    queue.fill(batch, now=5.0)
    assert batch == [a, b] and list(queue.pending) == [c]
    with pytest.raises(Exception, match="database is locked"):
        late.fut.result()
    queue.put_back(batch)
    assert list(queue.pending) == [a, b, c]             # in the order they came
    queue.pending.clear()


async def test_a_locked_file_fails_only_those_whose_time_has_come(rows):
    queue = rows._file.here().queue
    late, early, gone = _queued(1.0), _queued(9.0), _queued(9.0, done=True)
    since = _queued(9.5)
    queue.pending.append(since)
    db_cli._fail_group(queue, [late, early, gone], db_cli._locked_out(), 5.0)
    assert late.fut.exception() is not None and not early.fut.done()
    assert list(queue.pending) == [early, since]
    queue.pending.clear()
    # Any other error is everybody's: waiting would not help.
    db_cli._fail_group(queue, [early], sqlite3.OperationalError("disk I/O error"), 5.0)
    assert "disk I/O" in str(early.fut.exception()) and not queue.pending


async def test_a_caller_that_gives_up_in_the_queue_is_not_written(rows):
    async with rows.transaction():
        saves = [_save(rows, str(i)) for i in range(4)]
        await _until(lambda: len(rows._file.here().queue.pending) == 4)
        saves[1].cancel()
        await asyncio.sleep(0)
    done = await asyncio.gather(*saves, return_exceptions=True)
    assert [d is True for d in done] == [True, False, True, True]
    assert {r.id for r in await rows.find()} == {"0", "2", "3"}


async def test_the_drain_cancelled_in_a_commit_tells_what_happened(rows, monkeypatch):
    """A loop shutting down cancels every task, the drain too: the group in the
    writer's thread ends and its callers know; the writes behind it are cancelled."""
    queue, entered, go = rows._file.here().queue, threading.Event(), threading.Event()
    real = db_cli._run_group

    def held(dbapi, batch):
        entered.set()
        assert go.wait(10)
        return real(dbapi, batch)

    monkeypatch.setattr(db_cli, "_run_group", held)
    monkeypatch.setattr(db_cli, "_commits_off_loop", lambda file: True)
    async with rows.transaction():
        first = _save(rows, "first")
        await _until(lambda: queue.pending)
    await _until(entered.is_set)
    behind = _save(rows, "behind")
    await _until(lambda: queue.pending)
    drain = queue.task
    drain.cancel()
    await asyncio.sleep(0.01)
    go.set()
    assert await first is True
    with pytest.raises(asyncio.CancelledError):
        await behind
    assert drain.cancelled() or (await asyncio.wait([drain]) and drain.cancelled())
    assert {r.id for r in await rows.find()} == {"first"}
    assert await rows.save(_Row(id="after"), skip_errors=False)
