"""What the review of the branch that divided `db_cli` found. One test per defect; each
fails on the code before its fix."""
import asyncio
import errno
import inspect
import os
import threading
import time
import typing
from dataclasses import dataclass, field

import pytest
import sqlalchemy.exc as sa_exc
from sqlalchemy import text

import esuls.db_cli as db_cli
from esuls.db_cli import AsyncDB, IdModel


@dataclass
class _Row(IdModel):
    name: str | None = field(default=None, metadata={"unique": True})
    n: int = 0


@pytest.fixture
async def db(tmp_path):
    d = AsyncDB(tmp_path / "a.db", "rows", _Row)
    await d.count()
    yield d
    await d.close()


# ─── the end of a block ──────────────────────────────────────────────────

@pytest.mark.parametrize("how", ["save", "save_batch", "execute", "run_sync", "nested"])
async def test_a_write_as_the_block_ends_is_refused_and_not_there(tmp_path, monkeypatch, how):
    """By another task of the block, while its COMMIT runs in the thread: told it had
    failed, a batch was in the file all the same, and tried again it was there twice."""
    db = AsyncDB(tmp_path / "a.db", "rows", _Row, synchronous="FULL")
    await db.count()
    real = db_cli._TransactionConn.commit_now

    def commit_now(conn):
        time.sleep(0.02)
        real(conn)
        time.sleep(0.02)
    monkeypatch.setattr(db_cli._TransactionConn, "commit_now", commit_now)
    insert = "INSERT INTO rows (id, name, n) VALUES (:id, :id, 0)"

    async def _write(conn, id):
        if how == "save":
            await db.save(_Row(id=id), conn=conn)
        elif how == "save_batch":
            await db.save_batch([_Row(id=id)], conn=conn)
        elif how == "execute":
            await conn.execute(text(insert), {"id": id})
        elif how == "run_sync":
            await conn.run_sync(lambda c: c.execute(text(insert), {"id": id}))
        else:
            with conn.begin_nested():
                await db.save(_Row(id=id), conn=conn)

    told = {}

    async def _go_on(conn):
        for i in range(200):
            late = conn.done
            try:
                await _write(conn, str(i))
                told[str(i)] = "late" if late else "saved"
            except Exception:
                told[str(i)] = "refused"
                if late:
                    return
            await asyncio.sleep(0.0005)

    async with db.transaction() as conn:
        await conn.execute(text("SELECT 1"))
        others = asyncio.create_task(_go_on(conn))
        await asyncio.sleep(0.005)
    await others
    there = {row.id for row in await db.find()}
    await db.close()
    assert "late" not in told.values()
    assert there == {id for id, what in told.items() if what == "saved"}


# ─── synchronous="FULL", with more than one loop ─────────────────────────

def _in_loops(*mains):
    threads = [threading.Thread(target=asyncio.run, args=(main,)) for main in mains]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)


def test_a_failed_fsync_is_of_every_loop(tmp_path, monkeypatch):
    """Linux reports it once for each descriptor, and the loops share one: the second,
    whose fsync waited for the first's, was told that its write was safe."""
    db = AsyncDB(tmp_path / "a.db", "rows", _Row, synchronous="FULL")
    asyncio.run(db.save(_Row(id="0"), skip_errors=False))
    real, failing = db_cli._sync_fd, threading.Event()

    def _sync_fd(fd):
        if not failing.is_set():
            failing.set()
            time.sleep(0.1)
            raise OSError(errno.EIO, "Input/output error")
        real(fd)
    monkeypatch.setattr(db_cli, "_sync_fd", _sync_fd)
    told = {}

    async def _save(id):
        if id == "second":
            await asyncio.to_thread(failing.wait)
        try:
            told[id] = await db.save(_Row(id=id), skip_errors=False)
        except sa_exc.OperationalError as e:
            told[id] = "refused" if "fsync" in str(e) else str(e)

    _in_loops(_save("first"), _save("second"))
    assert told == {"first": "refused", "second": "refused"}
    asyncio.run(db.close())


def _open_wals(path):
    found = []
    for fd in os.listdir("/proc/self/fd"):
        try:
            found.append(os.readlink(f"/proc/self/fd/{fd}"))
        except OSError:                 # the listing's own
            continue
    return [name for name in found if name.startswith(f"{path}-wal")]


def test_an_fsync_that_comes_after_close_leaves_no_descriptor(tmp_path, monkeypatch):
    """Of another loop than the one that closes: each left a deleted -wal open."""
    db = AsyncDB(tmp_path / "a.db", "rows", _Row, synchronous="FULL")
    real, late, closed = db_cli._fsync_wal, threading.Event(), threading.Event()

    def _fsync_wal(opened, sync_dir):
        late.set()
        closed.wait(10)
        real(opened, sync_dir)

    async def _close():
        await asyncio.to_thread(late.wait)
        await db.close()
        await db.count()                # another -wal, for the late fsync to open
        closed.set()

    async def _save():
        await db.save(_Row(id="a"), skip_errors=False)

    asyncio.run(db.count())
    monkeypatch.setattr(db_cli, "_fsync_wal", _fsync_wal)
    _in_loops(_save(), _close())
    asyncio.run(db.close())
    assert _open_wals(db.db_path) == []


async def test_a_wal_deleted_while_it_is_being_opened_is_no_wal(tmp_path, monkeypatch):
    kept, wal, real = db_cli._WalFd(), tmp_path / "a.db-wal", os.stat
    wal.touch()

    def _stat(path, **kwargs):
        found = real(path, **kwargs)
        if path == str(wal):
            wal.unlink()
        return found
    monkeypatch.setattr(os, "stat", _stat)
    assert kept.keep(str(wal)) is None


# ─── what programs see ───────────────────────────────────────────────────

@pytest.mark.parametrize("name", [
    name for name, _ in inspect.getmembers(AsyncDB, callable) if not name.startswith("__")])
def test_the_signatures_can_be_read(name):
    """By `inspect`, and what is built on it: NameError, "ConnLike"."""
    method = getattr(AsyncDB, name)
    inspect.signature(method)
    typing.get_type_hints(method)


async def test_a_batch_of_none_saves_nothing(db):
    assert await db.save_batch(None) == 0
    assert await db.save_each(None) == 0


@pytest.mark.parametrize("call", [
    lambda db: db.find(limit=1), lambda db: db.get_by_id("a"), lambda db: db.count()])
async def test_a_call_as_another_task_closes_opens_the_file_again(db, monkeypatch, call):
    """TypeError: 'NoneType' object is not subscriptable."""
    real = AsyncDB._ensure_schema_initialized
    await db.save(_Row(id="a"))
    await db.close()

    async def _closed_meanwhile(self, conn=None):
        await real(self, conn)
        monkeypatch.setattr(AsyncDB, "_ensure_schema_initialized", real)
        await asyncio.create_task(self.close())
    monkeypatch.setattr(AsyncDB, "_ensure_schema_initialized", _closed_meanwhile)
    assert await call(db)
