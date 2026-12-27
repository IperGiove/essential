"""The point writes that found the writer busy: who gets into a group, who fails and when,
and what a caller is told (`esuls._db.writes`). Their order: test_db_write_order.py."""
import asyncio
import contextlib
import contextvars
import gc
import sqlite3
import threading
import time
from dataclasses import dataclass

import pytest
import pytest_asyncio
import sqlalchemy.exc as sa_exc
from sqlalchemy import ForeignKeyConstraint

import esuls.db_cli as db_cli
from esuls._db import writes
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


def _last(db) -> "db_cli._Group | None":
    return db._file.here().lock.last


async def _until(condition):
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.001)


def _sizes(monkeypatch) -> list[int]:
    """How many writes each group commits."""
    real, sizes = db_cli._run_group, []

    def _run_group(dbapi, batch):
        sizes.append(len(batch))
        return real(dbapi, batch)
    monkeypatch.setattr(db_cli, "_run_group", _run_group)
    return sizes


async def test_who_waits_together_shares_a_commit(rows, monkeypatch):
    assert db_cli._MAX_GROUP == 256
    sizes = _sizes(monkeypatch)
    async with rows.transaction():
        saves = [_save(rows, str(i)) for i in range(10)]
        await asyncio.sleep(0)
        batch = asyncio.create_task(rows.save_batch([_Row("b")]), context=contextvars.Context())
        await asyncio.sleep(0)
        saves += [_save(rows, str(i)) for i in range(10, 14)]
        await asyncio.sleep(0)
    await asyncio.gather(*saves, batch)
    assert sizes == [10, 4]                 # one more for the batch between them
    monkeypatch.setattr(db_cli, "_MAX_GROUP", 4)
    async with rows.transaction():
        saves = [_save(rows, str(i)) for i in range(10)]
        await asyncio.sleep(0)
    await asyncio.gather(*saves)
    assert sizes[2:] == [4, 4, 2]


async def test_a_wait_for_the_lock_fails_only_those_whose_time_has_come(rows):
    loop = asyncio.get_running_loop()
    now = loop.time()
    late, gone, a = _queued(now - 1), _queued(now - 1, done=True), _queued(now + 9)
    group = db_cli._Group(late)
    group.items += [gone, a]
    db_cli._expire_at_deadline(group, loop)
    with pytest.raises(Exception, match="database is locked"):
        late.fut.result()
    assert gone.fut.cancelled() and not a.fut.done()
    assert group.timer.when() == a.deadline
    group.stop_timer()


@contextlib.asynccontextmanager
async def _held_by_another_program(db):
    other = sqlite3.connect(db.db_path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    yield
    other.close()


@pytest.mark.parametrize("held", [AsyncDB.transaction, _held_by_another_program])
async def test_a_loop_that_stood_still_does_not_write_what_has_waited_too_long(
    rows, monkeypatch, held,
):
    """"After the 30 s it is `OperationalError`, and nothing has been written": the lock, or the
    file, came before the timer that says so."""
    async with held(rows):
        monkeypatch.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 0.1)
        late = _save(rows, "late")
        await asyncio.sleep(0)
        monkeypatch.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 30.0)
        in_time = _save(rows, "in time")
        await asyncio.sleep(0.01)
        time.sleep(0.15)
    with pytest.raises(sa_exc.OperationalError, match="database is locked"):
        await late
    assert await in_time
    assert [row.id for row in await rows.find()] == ["in time"]


async def test_who_goes_again_has_had_the_file_in_time(rows, monkeypatch):
    """SQLite undid the group, as a full disk makes it do, and the 30 s ended meanwhile: the
    others were told that the file was locked."""
    raw = sqlite3.connect(rows.db_path)
    raw.executescript("CREATE TRIGGER undo AFTER INSERT ON rows WHEN new.n = 1 "
                      "BEGIN SELECT RAISE(ROLLBACK, 'undone'); END")
    raw.close()
    real = db_cli._run_group

    def _slow(dbapi, batch):
        try:
            return real(dbapi, batch)
        finally:
            time.sleep(0.3)
    monkeypatch.setattr(db_cli, "_run_group", _slow)
    monkeypatch.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 0.25)
    async with rows.transaction():
        saves = [asyncio.create_task(rows.save(_Row(id, n)), context=contextvars.Context())
                 for id, n in (("a", 0), ("b", 1), ("c", 1), ("d", 0))]
        await asyncio.sleep(0)
    a, b, c, d = await asyncio.gather(*saves, return_exceptions=True)
    assert "undone" in str(b) and "undone" in str(c)
    assert a is d is True
    assert {row.id for row in await rows.find()} == {"a", "d"}


async def test_a_locked_file_fails_only_those_whose_time_has_come(rows):
    late, early, gone = _queued(1.0), _queued(9.0), _queued(1.0, done=True)
    db_cli._fail_group([late, early, gone], db_cli._locked_out(), 5.0)
    assert late.fut.exception() is not None and not early.fut.done()
    # Any other error is everybody's: waiting would not help.
    db_cli._fail_group([early], sqlite3.OperationalError("disk I/O error"), 5.0)
    assert "disk I/O" in str(early.fut.exception())


async def test_a_caller_that_gives_up_in_the_queue_is_not_written(rows):
    async with rows.transaction():
        saves = [_save(rows, str(i)) for i in range(4)]
        await _until(lambda: _last(rows) and len(_last(rows).items) == 4)
        saves[1].cancel()
        await asyncio.sleep(0)
    done = await asyncio.gather(*saves, return_exceptions=True)
    assert [d is True for d in done] == [True, False, True, True]
    assert {r.id for r in await rows.find()} == {"0", "2", "3"}


async def test_a_group_cancelled_in_a_commit_tells_what_happened(rows, monkeypatch):
    """A loop shutting down cancels every task, those of the groups too: the group in the
    writer's thread ends and its callers know; the writes behind it are cancelled."""
    entered, go = threading.Event(), threading.Event()
    real = db_cli._run_group

    def held(dbapi, batch):
        entered.set()
        assert go.wait(10)
        return real(dbapi, batch)

    monkeypatch.setattr(db_cli, "_run_group", held)
    monkeypatch.setattr(db_cli, "_commits_off_loop", lambda file: True)
    async with rows.transaction():
        first = _save(rows, "first")
        await _until(lambda: _last(rows))
    await _until(entered.is_set)
    behind = _save(rows, "behind")
    await _until(lambda: _last(rows))
    groups = [t for t in asyncio.all_tasks() if t.get_coro().__name__ == "_write_group"]
    assert len(groups) == 2
    for group in groups:
        group.cancel()
    await asyncio.sleep(0.01)
    go.set()
    assert await first is True
    with pytest.raises(asyncio.CancelledError):
        await behind
    await asyncio.wait(groups)
    assert all(group.cancelled() for group in groups)
    assert {r.id for r in await rows.find()} == {"first"}
    assert await rows.save(_Row(id="after"), skip_errors=False)


@pytest.mark.parametrize("synchronous, what", [
    ("NORMAL", "_after_commit"), ("FULL", "_after_commit"), ("FULL", "_durability_ticket")])
async def test_an_error_after_the_commit_leaves_nobody_waiting(
    tmp_path, monkeypatch, synchronous, what,
):
    """The rows are in the file: the callers are told so, not to write them again. With FULL
    and no fsync asked for, they are told the error, as when the fsync fails."""
    db = AsyncDB(tmp_path / "x.db", "rows", _Row, synchronous=synchronous)
    await db.count()
    unheard = []
    asyncio.get_running_loop().set_exception_handler(
        lambda loop, context: unheard.append(context["exception"]))
    error = RuntimeError("after the commit")

    def _raises(*args):
        raise error
    with monkeypatch.context() as patch:
        async with db.transaction():
            saves = [_save(db, str(i)) for i in range(3)]
            await asyncio.sleep(0)
            patch.setattr(writes, what, _raises)            # for the group, not for the block
        _, waiting = await asyncio.wait(saves, timeout=5)
    assert not waiting
    if what == "_durability_ticket":
        assert [save.exception() for save in saves] == [error] * 3
    else:
        assert [save.result() for save in saves] == [True] * 3
    gc.collect()
    assert unheard == ([] if what == "_durability_ticket" else [error])     # it is not lost
    assert await db.count() == 3
    await db.save(_Row("after"))
    await db.close()


async def test_an_error_of_the_commit_is_of_the_whole_group(rows):
    @dataclass
    class _Child(IdModel):
        of: str = ""
        __table_constraints__ = [ForeignKeyConstraint(
            ["of"], ["rows.id"], deferrable=True, initially="DEFERRED")]
    children = AsyncDB(rows.db_path, "children", _Child)
    await children.count()
    await rows.save(_Row("parent"))
    async with rows.transaction():
        saves = [asyncio.create_task(db.save(row), context=contextvars.Context()) for db, row in (
            (children, _Child("1", "parent")), (children, _Child("2", "nobody")),
            (rows, _Row("other")))]
        await asyncio.sleep(0)
    errors = await asyncio.gather(*saves, return_exceptions=True)
    assert [type(error) for error in errors] == [sa_exc.IntegrityError] * 3
    assert (await children.count(), await rows.count()) == (0, 1)
    await children.close()
