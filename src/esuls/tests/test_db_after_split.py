"""What the review of the branch that divided `db_cli` found. One test per defect; each
fails on the code before its fix."""
import ast
import asyncio
import contextlib
import dis
import errno
import inspect
import os
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import types
import typing
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, make_dataclass
from datetime import UTC, date, datetime
from datetime import time as dtime
from decimal import Decimal
from pathlib import Path

import pytest
import sqlalchemy.exc as sa_exc
from sqlalchemy import text

import esuls.db_cli as db_cli
from esuls._db import checkpoints, lifecycle, threads, turns
from esuls.db_cli import AsyncDB, BaseModel, IdModel, utcnow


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


# ─── waits end ───────────────────────────────────────────────────────────

async def _block_in(first, then):
    """A write on `then`, inside a `transaction()` on `first`."""
    async with first.transaction():
        await asyncio.sleep(0.02)
        async with then.transaction():
            pass


async def _batch_in(first, then):
    async with first.transaction():
        await asyncio.sleep(0.02)
        await then.save_batch([_Row()])


async def _first_use_in(first, then):
    async with first.transaction():
        await asyncio.sleep(0.02)
        await AsyncDB(then.db_path, "others", _Row).count()


async def _checkpoint_in(first, then):
    async with first.transaction():
        await asyncio.sleep(0.02)
        await then.checkpoint()


async def _close_in(first, then):
    async with first.transaction():
        await asyncio.sleep(0.02)
        await then.close()


@pytest.mark.parametrize("how", [_block_in, _batch_in, _first_use_in, _checkpoint_in, _close_in])
async def test_two_transactions_that_wait_for_each_other_give_up(tmp_path, monkeypatch, how):
    """Each inside its own on the file the other wants: they waited for ever, with both
    files locked for every process."""
    monkeypatch.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 0.3)
    a, b = (AsyncDB(tmp_path / f"{name}.db", "rows", _Row) for name in "ab")
    await a.count(), await b.count()
    told = await asyncio.wait_for(
        asyncio.gather(how(a, b), how(b, a), return_exceptions=True), 5)
    assert any("database is locked" in str(e) for e in told)
    assert await a.save(_Row(id="a"), skip_errors=False)
    assert await b.save(_Row(id="b"), skip_errors=False)
    await a.close(), await b.close()


async def test_transactions_may_wait_long_for_each_other_on_one_file(db, monkeypatch):
    """The 30 s are for what may never come: another process, another file."""
    monkeypatch.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 0.1)

    async def _slow():
        async with db.transaction():
            await asyncio.sleep(0.08)
    await asyncio.gather(*[_slow() for _ in range(5)])


@pytest.mark.parametrize("what", ["save_batch", "first use"])
async def test_every_call_waits_from_when_it_was_made(db, monkeypatch, what):
    """Eight together on a file locked by another program: the last gave up after 240 s,
    eight times 30, and a batch tried again past its 30 s."""
    monkeypatch.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 0.4)
    other = sqlite3.connect(db.db_path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    new = AsyncDB(db.db_path, "others", _Row)

    async def _call():
        start = time.monotonic()
        with pytest.raises(sa_exc.OperationalError, match="database is locked"):
            await (db.save_batch([_Row()]) if what == "save_batch" else new.get_by_id("a"))
        return time.monotonic() - start

    took = await asyncio.gather(*[_call() for _ in range(8)])
    other.close()
    assert max(took) < 0.8


async def test_the_wait_after_a_long_migration_begins_when_it_ends(tmp_path, monkeypatch):
    """A migration longer than the 30 s left none for the rest of the table's first use:
    another program writing just then made it fail."""
    monkeypatch.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 0.3)
    path = tmp_path / "x.db"
    async with AsyncDB(path, "rows", _Row) as db:
        await db.count()
    (tmp_path / "migrations").mkdir()
    (tmp_path / "migrations" / "0001_slow.py").write_text(
        "import asyncio\n"
        "version = 1\ndescription = 'slow'\n"
        "async def upgrade(conn):\n"
        "    await asyncio.sleep(0.4)\n"
    )
    other = sqlite3.connect(path, isolation_level=None)
    real = AsyncDB._run_migrations

    async def _then_another_writes(self, lock, deadline):
        applied = await real(self, lock, deadline)
        other.execute("BEGIN IMMEDIATE")
        asyncio.get_running_loop().call_later(0.1, other.execute, "COMMIT")
        return applied
    monkeypatch.setattr(AsyncDB, "_run_migrations", _then_another_writes)
    async with AsyncDB(path, "rows", _Row) as db:
        assert await db.count() == 0
    other.close()


async def test_a_commit_of_a_file_closed_meanwhile_leaves_no_descriptor(tmp_path, monkeypatch):
    """The fsync it waited for was of the file opened next, which nobody closes."""
    db = AsyncDB(tmp_path / "x.db", "rows", _Row, synchronous="FULL")
    await db.count()
    was, real = db._file.opened, db_cli._after_commit

    def _closed_by_another_loop(file, writer):
        real(file, writer)
        file.shut().disposed.set()
    monkeypatch.setattr(db_cli, "_after_commit", _closed_by_another_loop)
    await db.save(_Row(id="a"), skip_errors=False)
    monkeypatch.undo()
    assert db._file.opened.wal_fd.fd is None
    assert was.wal_fd.fd is not None                    # `close()` lets it go
    db_cli._drop_wal_fd(was)
    was.reader.dispose()
    await db.close()


# ─── what is written ends in the file ────────────────────────────────────

def _rows_in(path) -> list[int]:
    with contextlib.closing(sqlite3.connect(path)) as conn:
        return [n for n, in conn.execute("SELECT n FROM rows ORDER BY n")]


async def _save(path, *numbers, synchronous="NORMAL"):
    db = AsyncDB(path, "rows", _Row, synchronous=synchronous)
    for n in numbers:
        await db.save(_Row(name=str(n), n=n), skip_errors=False)
    return db


def test_a_program_that_ends_without_close_leaves_its_rows_in_the_file(tmp_path):
    """And not in the -wal alone, where a copy of the file did not have them."""
    code = """if True:
        import asyncio, sys
        from dataclasses import dataclass, field
        from esuls.db_cli import AsyncDB
        @dataclass
        class Row:
            n: int = field(metadata={"primary_key": True})
        async def save(*numbers):
            db = AsyncDB(sys.argv[1], "rows", Row)
            for n in numbers:
                await db.save(Row(n))
        asyncio.run(save(1, 2))
        asyncio.run(save(3))
    """
    subprocess.run([sys.executable, "-c", code, str(tmp_path / "a.db")], check=True)
    assert os.listdir(tmp_path) == ["a.db"]
    assert _rows_in(tmp_path / "a.db") == [1, 2, 3]


@pytest.mark.parametrize("other", [None, "idle", "writing"])
async def test_close_saves_what_was_in_a_wal_that_was_deleted(tmp_path, other):
    """By another program. The connections still have it open, and the last one that is
    closed, not on an event loop, moves it into the file."""
    path = tmp_path / "a.db"
    db = await _save(path, 1)
    there, writes = asyncio.new_event_loop(), asyncio.Event()

    async def _write():
        async with db.transaction() as conn:
            await db.save(_Row(name="2", n=2), conn=conn, skip_errors=False)
            here.call_soon_threadsafe(writes.set)
            await asyncio.sleep(0.2 if other == "writing" else 0)
    here = asyncio.get_running_loop()
    if other:
        writing = asyncio.create_task(asyncio.to_thread(there.run_until_complete, _write()))
        await (writes.wait() if other == "writing" else writing)
    os.unlink(f"{path}-wal")
    await db.close()
    if other:
        await writing
    there.close()
    assert _rows_in(path) == ([1, 2] if other else [1])


async def test_a_wal_that_was_deleted_confirms_nothing(tmp_path):
    """It was taken for one that `close()` had emptied: told True with no fsync."""
    path = tmp_path / "a.db"
    db = await _save(path, 1, synchronous="FULL")
    os.unlink(f"{path}-wal")
    with pytest.raises(sa_exc.OperationalError, match="not confirmed on disk"):
        await db.save(_Row(name="2", n=2), skip_errors=False)
    await db.close()
    await db.save(_Row(name="3", n=3), skip_errors=False)
    await db.close()
    assert _rows_in(path) == [1, 2, 3]


async def test_an_io_error_of_a_file_closed_since_does_not_distrust_the_next(db, monkeypatch):
    def fail(key, dbapi, lock):
        was = db._file.shut()                   # `close()`, in another loop
        db._file.trust(was)
        was.disposed.set()
        lock.hand_over()
        error = sqlite3.OperationalError("disk I/O error")
        error.sqlite_errorcode = sqlite3.SQLITE_IOERR_FSYNC
        raise error
    monkeypatch.setattr(db_cli, "_checkpoint_and_end", fail)
    monkeypatch.setattr(db_cli, "_wal_salts_at", lambda *_: b"")
    await db.save(_Row(name="a"), skip_errors=False)
    reader = db._file.opened.reader
    await db_cli._run_checkpoint(db._file)
    assert db._file.fsync_failed is None
    reader.dispose()


async def test_a_checkpoint_ends_beside_reads_that_overlap(db):
    """Asked for again and again, not to wait for the readers with the write lock held, it
    found one at every attempt: 30 s, and the WAL as long as before."""
    path, stop = db._path_str, threading.Event()

    def _read():
        with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as conn:
            while not stop.is_set():
                conn.execute("BEGIN")
                conn.execute("SELECT count(*) FROM rows").fetchone()
                time.sleep(0.01)
                conn.execute("COMMIT")

    def _write():
        with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as conn:
            while not stop.is_set():
                conn.execute("UPDATE rows SET n = n + 1")
                time.sleep(0.005)
    await db.save(_Row(name="a"), skip_errors=False)
    threads = [threading.Thread(target=f) for f in (_read, _read, _read, _write)]
    for thread in threads:
        thread.start()
    try:
        await asyncio.sleep(0.05)
        async with asyncio.timeout(5):
            assert (await db.checkpoint("TRUNCATE"))[0] == 0
    finally:
        stop.set()
        for thread in threads:
            thread.join()


async def test_a_checkpoint_gives_up_before_the_writes_that_wait_for_it(db, monkeypatch):
    """A long read keeps it waiting, and it has the write lock: after 30 s the writes of
    other processes failed."""
    assert db_cli._CHECKPOINT_WAIT < 30
    monkeypatch.setattr(db_cli, "_CHECKPOINT_WAIT", 0.2)
    await db.save(_Row(name="a"), skip_errors=False)
    with contextlib.closing(sqlite3.connect(db._path_str, isolation_level=None)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM rows").fetchall()
        await db.save(_Row(name="b"), skip_errors=False)
        assert (await db.checkpoint("TRUNCATE"))[0] == 1


@pytest.mark.parametrize("read", [False, True])
def test_a_child_that_ends_does_not_delete_what_others_wrote(tmp_path, read):
    """Python closed the connections the child had inherited: SQLite took itself for the
    last one on the file, and deleted the -wal."""
    code = """if True:
        import asyncio, os, subprocess, sys
        from dataclasses import dataclass, field
        from esuls.db_cli import AsyncDB
        @dataclass
        class Row:
            n: int = field(metadata={"primary_key": True})
        db = AsyncDB(sys.argv[1], "rows", Row)
        async def use():
            await db.save(Row(1), skip_errors=False)
            if sys.argv[2] == "True":
                await db.count()
        asyncio.run(use())
        go_on, tell = os.pipe()
        child = os.fork()
        if not child:
            os.close(tell)
            os.read(go_on, 1)
            sys.exit()
        asyncio.run(db.close())
        subprocess.run([sys.executable, "-c", sys.argv[3], sys.argv[1]], check=True)
        os.close(tell)
        os.waitpid(child, 0)
    """
    other = """if True:
        import os, sqlite3, sys
        conn = sqlite3.connect(sys.argv[1], isolation_level=None)
        conn.execute("INSERT INTO rows VALUES (2)")
        os._exit(0)
    """
    path = tmp_path / "a.db"
    subprocess.run([sys.executable, "-W", "ignore", "-c", code, str(path), str(read), other],
                   check=True)
    assert _rows_in(path) == [1, 2]


def test_a_child_forked_with_a_read_open_does_not_delete_the_wal(tmp_path):
    """The read had a connection of its own after `close()`, which the child closed as it
    ended: the last one of the file, for SQLite, which deletes the -wal."""
    code = """if True:
        import asyncio, os, signal, sys, time
        from dataclasses import dataclass, field
        from sqlalchemy import text
        from esuls.db_cli import AsyncDB
        @dataclass
        class Row:
            n: int = field(metadata={"primary_key": True})
        db = AsyncDB(sys.argv[1], "rows", Row)
        async def first():
            await db.save(Row(0), skip_errors=False)
            read = db.transaction(read_only=True)
            conn = await read.__aenter__()
            (await conn.execute(text("SELECT count(*) FROM rows"))).fetchall()
            await db.close()
            return read
        async def then():
            await read.__aexit__(None, None, None)
            await db.close()
            for n in range(1, 50):
                await db.save(Row(n), skip_errors=False)
        loop = asyncio.new_event_loop()
        read = loop.run_until_complete(first())
        gone, parent = os.pipe()
        if not os.fork():
            os.close(parent)
            os.read(gone, 1)
            time.sleep(0.3)
            sys.exit(0)                     # as a program does, closing what it has
        loop.run_until_complete(then())
        os.kill(os.getpid(), signal.SIGKILL)
    """
    path = tmp_path / "a.db"
    # With its output read to the end, the child has ended too.
    subprocess.run([sys.executable, "-W", "ignore", "-c", code, str(path)],
                   timeout=30, stdout=subprocess.PIPE)
    assert _rows_in(path) == list(range(50))


def test_a_child_forked_as_a_thread_is_inside_sqlite_does_not_hang(tmp_path):
    """It inherits a mutex of SQLite's that nobody gives back."""
    code = """if True:
        import asyncio, os, sqlite3, sys, threading, time
        from dataclasses import dataclass, field
        import esuls._db.locks as locks
        from esuls.db_cli import AsyncDB
        @dataclass
        class Row:
            n: int = field(metadata={"primary_key": True})
        def work():
            conn = sqlite3.connect(":memory:", cached_statements=0)
            for n in range(60):
                conn.execute(f"CREATE TABLE t{n} (a, b, c UNIQUE)")
            tables = ",".join(f"(SELECT count(*) FROM t{n} WHERE a = b)" for n in range(60))
            while not stop:
                conn.execute("SELECT " + tables).fetchall()
        async def save(n):
            await AsyncDB(f"{sys.argv[1]}/{n}.db", "rows", Row).save(Row(1), skip_errors=False)
        def child(n):
            locks._WRITE_LOCK_TIMEOUT = 0.5
            for again in range(2):
                start = time.monotonic()
                try:
                    asyncio.run(save(n))
                except RuntimeError as e:
                    assert "SQLite does not answer" in str(e)
                    assert not again or time.monotonic() - start < 0.4
        stop, bad = False, []
        threads = [threading.Thread(target=work) for _ in range(3)]
        for thread in threads:
            thread.start()
        for n in range(3):
            pid = os.fork()
            if not pid:
                code = 1
                try:
                    child(n)
                    code = 0
                finally:
                    os._exit(code)
            end = time.monotonic() + 10
            while not (ended := os.waitpid(pid, os.WNOHANG))[0] and time.monotonic() < end:
                time.sleep(0.01)
            if not ended[0]:
                os.kill(pid, 9)
                os.waitpid(pid, 0)
            if ended != (pid, 0):
                bad.append(ended)
        stop = True
        for thread in threads:
            thread.join()
        sys.exit(f"hung or failed: {bad}" if bad else 0)
    """
    subprocess.run([sys.executable, "-W", "ignore", "-c", code, str(tmp_path)], check=True)


@pytest.fixture
def disk(monkeypatch):
    """`disk.fails`: how many of the next fsyncs of a -wal do. `disk.after`: what was in the
    database file as each of the others was made."""
    class disk:
        fails, after, path = 0, [], None

    def _sync(fd):
        if disk.fails:
            disk.fails -= 1
            raise OSError(errno.EIO, "Input/output error")
        if disk.path is not None:
            disk.after.append(disk.path.read_bytes())
    monkeypatch.setattr(db_cli, "_sync_fd", _sync)
    return disk


@pytest.mark.parametrize("synchronous", ["NORMAL", "FULL"])
@pytest.mark.parametrize("how", ["PASSIVE", "TRUNCATE", "background", "close"])
async def test_after_a_failed_fsync_the_wal_is_written_again_before_a_checkpoint(
        tmp_path, disk, synchronous, how):
    """Linux had forgotten the pages it could not write. With the file already newer than
    what was left of the WAL, a power cut made it malformed."""
    path = tmp_path / "a.db"
    db = await _save(path, 1, synchronous=synchronous)
    await db.checkpoint("TRUNCATE")
    disk.fails, disk.path, before = 1, path, path.read_bytes()
    if synchronous == "FULL":
        with pytest.raises(sa_exc.OperationalError, match="fsync"):
            await db.save(_Row(name="2", n=2), skip_errors=False)
    else:
        await db.save(_Row(name="2", n=2), skip_errors=False)
        with contextlib.suppress(OSError):
            db_cli._fsync_wal(db._file.opened, False)
    assert disk.fails == 0
    wal = Path(f"{path}-wal").read_bytes()
    if how == "close":
        await db.close()
    elif how == "background":
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(checkpoints, "_wal_salts_at", lambda *_: b"")
            await db_cli._run_checkpoint(db._file)
    else:
        await db.checkpoint(how)
        assert Path(f"{path}-wal").read_bytes() in (wal, b"")
    assert before in disk.after                     # an fsync of the WAL, and then the file
    assert path.read_bytes() != before
    await db.close()
    assert _rows_in(path) == [1, 2]


@pytest.mark.parametrize("synchronous", ["NORMAL", "FULL"])
async def test_a_wal_that_cannot_be_written_again_is_not_moved_into_the_file(
        tmp_path, disk, synchronous):
    path = tmp_path / "a.db"
    db = await _save(path, 1, synchronous=synchronous)
    await db.checkpoint("TRUNCATE")
    disk.fails, before = 1000, path.read_bytes()
    if synchronous == "FULL":
        with pytest.raises(sa_exc.OperationalError, match="fsync"):
            await db.save(_Row(name="2", n=2))
    else:
        await db.save(_Row(name="2", n=2))
    with contextlib.suppress(OSError):
        db_cli._fsync_wal(db._file.opened, False)
    for mode in "PASSIVE", "TRUNCATE":
        with pytest.raises(sa_exc.OperationalError, match="fsync"):
            await db.checkpoint(mode)
    with contextlib.suppress(sa_exc.OperationalError):      # FULL: its own fsync, too
        async with db.transaction():
            with pytest.raises(sa_exc.OperationalError, match="fsync"):
                await db.checkpoint()
    await db.close()
    assert path.read_bytes() == before              # and the rows are in the -wal
    assert _rows_in(path) == [1, 2]
    await db.count()                                # it knows, opened again
    with pytest.raises(sa_exc.OperationalError, match="fsync"):
        await db.checkpoint()
    disk.fails = 0
    await db.close()
    assert not os.path.exists(f"{path}-wal")
    assert _rows_in(path) == [1, 2]


async def _fsync_fails(db, disk) -> None:
    disk.fails += 1
    with contextlib.suppress(OSError):
        db_cli._fsync_wal(db._file.opened, False)
    assert db._file.opened.holed is not None


async def test_a_failure_during_the_rewriting_of_the_wal_is_not_forgotten(
        tmp_path, disk, monkeypatch):
    db = await _save(tmp_path / "a.db", 1)
    await _fsync_fails(db, disk)
    real, opened = os.pwrite, db._file.opened

    def _pwrite(*args):
        assert opened.holed is not None             # other loops look at it meanwhile
        opened.holed = OSError(errno.EIO, "another")
        return real(*args)
    with monkeypatch.context() as patch:
        patch.setattr(os, "pwrite", _pwrite)
        db_cli._mend_wal(opened)
    assert str(opened.holed) == "[Errno 5] another"
    await db.close()


async def test_the_error_of_another_process_is_seen_before_a_checkpoint(tmp_path, disk):
    """Linux tells it to the descriptors that were open: under NORMAL there was none."""
    db = await _save(tmp_path / "a.db", 1)
    opened = db._file.opened
    assert opened.wal_fd.fd is not None
    mended, disk.fails = [], 1
    real = os.pwrite
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "pwrite", lambda *args: mended.append(1) or real(*args))
        await db.checkpoint()
    assert mended and opened.holed is None
    await db.close()


async def test_sqlite_does_not_move_a_wal_with_a_hole_inside_a_commit(tmp_path, disk):
    path = tmp_path / "a.db"
    db = await _save(path, 1)
    await db.checkpoint("TRUNCATE")
    before = path.read_bytes()
    await _fsync_fails(db, disk)
    disk.fails = 1000
    await db.save_batch([_Row(id=f"{i:0>3000}") for i in range(12_000)])
    assert os.path.getsize(f"{path}-wal") > 10_000 * 4096
    assert path.read_bytes() == before
    disk.fails = 0
    await db.close()
    assert not os.path.exists(f"{path}-wal")


async def test_a_disk_that_always_fails_is_not_tried_at_every_write(tmp_path, disk, monkeypatch):
    db = await _save(tmp_path / "a.db", 1)
    await _fsync_fails(db, disk)
    disk.fails, tries = 10_000, []
    real = db_cli._checkpoint_and_end

    def _tried(*args):
        tries.append(1)
        return real(*args)
    monkeypatch.setattr(db_cli, "_checkpoint_and_end", _tried)
    monkeypatch.setattr(checkpoints, "_CHECKPOINT_FRAMES", 2)
    for n in range(300):
        await db.save(_Row(id=str(n), n=n), skip_errors=False)
        await asyncio.sleep(0)
    assert 1 <= len(tries) <= 3                     # 1 s, 2 s, 4 s...
    disk.fails = 0
    await db.close()


def test_a_program_that_ends_without_close_does_not_move_a_wal_with_a_hole(tmp_path):
    code = """if True:
        import asyncio, errno, sys
        from dataclasses import dataclass, field
        from esuls._db import fsync
        from esuls.db_cli import AsyncDB
        @dataclass
        class Row:
            n: int = field(metadata={"primary_key": True})
        def fails(fd):
            raise OSError(errno.EIO, "Input/output error")
        async def main():
            db = AsyncDB(sys.argv[1], "rows", Row)
            await db.save(Row(1), skip_errors=False)
            await db.checkpoint("TRUNCATE")
            await db.save(Row(2), skip_errors=False)
            fsync._sync_fd = fails
            try:
                fsync._fsync_wal(db._file.opened, False)
            except OSError:
                pass
            print(len(open(sys.argv[1], "rb").read().split(b"\\x02")), flush=True)
        asyncio.run(main())
    """
    path = tmp_path / "a.db"
    subprocess.run([sys.executable, "-W", "ignore", "-c", code, str(path)], check=True)
    assert os.path.getsize(f"{path}-wal") > 0       # left for the next who opens it
    assert _rows_in(path) == [1, 2]


def test_a_program_that_ends_with_a_hole_does_not_wait_for_a_thread_that_reads(tmp_path):
    """At its end it set an option on the connections of the others, which waits for their
    statement with the GIL held: one that sorts Decimals needs it."""
    code = """if True:
        import asyncio, errno, sys, threading, time
        from dataclasses import dataclass, field
        from decimal import Decimal
        from esuls._db import fsync
        from esuls.db_cli import AsyncDB
        @dataclass
        class Row:
            n: int = field(metadata={"primary_key": True})
            d: Decimal = Decimal(0)
        def fails(fd):
            raise OSError(errno.EIO, "Input/output error")
        async def main():
            db = AsyncDB(sys.argv[1], "rows", Row)
            await db.save_batch([Row(n, Decimal(n) / 7) for n in range(3000)])
            fsync._sync_fd = fails
            try:
                fsync._fsync_wal(db._file.opened, False)
            except OSError:
                pass
        async def read():
            db = AsyncDB(sys.argv[1], "rows", Row)
            while True:
                await db.find(n__in=list(range(900)), order_by="d", limit=1)
                begun.set()
                await asyncio.sleep(0)
        asyncio.run(main())
        begun = threading.Event()
        threading.Thread(target=lambda: asyncio.run(read()), daemon=True).start()
        begun.wait()
        time.sleep(0.1)
    """
    path = tmp_path / "a.db"
    subprocess.run([sys.executable, "-W", "ignore", "-c", code, str(path)],
                   timeout=15, stderr=subprocess.DEVNULL)
    assert os.path.getsize(f"{path}-wal") > 0       # left for the next who opens it
    assert _rows_in(path) == list(range(3000))


@pytest.mark.parametrize("known", ["before", "as it closes"])
async def test_who_opens_a_file_as_it_is_closed_knows_of_the_hole(
        tmp_path, disk, monkeypatch, known):
    db = await _save(tmp_path / "a.db", 1)
    file, seen = db._file, []
    if known == "before":
        await _fsync_fails(db, disk)
    else:
        disk.fails = 1                              # another process's
    mend = lifecycle._mend_apart

    def _mend_apart(*args):
        seen.append(file.opened.holed)
        return mend(*args)
    monkeypatch.setattr(lifecycle, "_mend_apart", _mend_apart)
    await db.close()
    assert len(seen) == 1 and seen[0] is not None
    assert file.opened.holed is None                # written again since


def test_a_writer_closed_off_the_loop_does_not_move_a_wal_with_a_hole(tmp_path):
    path = str(tmp_path / "a.db")
    first = sqlite3.connect(path)
    first.execute("PRAGMA journal_mode=WAL")
    opened = db_cli._Opened(path)
    writer = db_cli._Writer(opened)
    writer.dbapi.execute("CREATE TABLE t (n)")
    first.close()
    opened.holed = OSError(errno.EIO, "Input/output error")
    writer.close()
    assert os.path.getsize(f"{path}-wal") > 0


# ─── a file closed by two loops, or as it is opened ──────────────────────

async def test_close_waits_for_the_one_of_another_loop(tmp_path, monkeypatch):
    """It found nothing open, and returned with the rows in the -wal alone."""
    path = tmp_path / "a.db"
    db = await _save(path, 1)
    there = asyncio.new_event_loop()
    await asyncio.to_thread(there.run_until_complete, db.save(_Row(name="2", n=2)))
    real, closing = db_cli._File.let_go_in_other_loops, threading.Event()

    def slowly(*args):
        closing.set()
        time.sleep(0.2)
        real(*args)
    monkeypatch.setattr(db_cli._File, "let_go_in_other_loops", slowly)
    other = asyncio.create_task(asyncio.to_thread(there.run_until_complete, db.close()))
    await asyncio.to_thread(closing.wait)
    await db.close()
    copy = tmp_path / "copy.db"
    copy.write_bytes(path.read_bytes())
    await other
    there.close()
    assert _rows_in(copy) == [1, 2]


async def test_close_does_not_need_a_thread_of_the_pool(db):
    """They may all be waiting for it: 35 s."""
    await db.save(_Row(name="a"), skip_errors=False)
    pool, go_on = ThreadPoolExecutor(1), threading.Event()
    asyncio.get_running_loop().set_default_executor(pool)
    pool.submit(go_on.wait, 3)
    t0 = time.monotonic()
    await db.close()
    assert time.monotonic() - t0 < 2
    go_on.set()


def test_a_ctrl_c_as_close_begins_does_not_stop_it(tmp_path, monkeypatch):
    """It came as the thread that closes the connections started: they stayed open, and the
    next `close()` waited 35 s for it."""
    loop, go_on = asyncio.new_event_loop(), threading.Event()
    db = loop.run_until_complete(_save(tmp_path / "a.db", 1))
    was, start, run = db._file.opened, db_cli._OwnThread.start, db_cli._OwnThread.run

    def _interrupted(thread):
        start(thread)
        raise KeyboardInterrupt

    def _late(thread):
        go_on.wait(5)
        run(thread)
    with monkeypatch.context() as patch:
        patch.setattr(db_cli._OwnThread, "start", _interrupted)
        patch.setattr(db_cli._OwnThread, "run", _late)
        with pytest.raises(KeyboardInterrupt):
            loop.run_until_complete(db.close())
        go_on.set()
        assert was.disposed.wait(5)
    loop.close()
    assert not was.writers and os.listdir(tmp_path) == ["a.db"]


@pytest.mark.parametrize("waiting", [False, True])
async def test_whose_connections_are_closed_under_the_mutex_of_their_loop(db, monkeypatch, waiting):
    """Not one that is idle: the last writer closed moves the WAL into the file, 100 ms for
    19 MB, and its loop stood still meanwhile at its first use of any file. But that of a
    loop stopped as it waits to begin, which may go on just then: the process crashed."""
    there = asyncio.new_event_loop()
    await asyncio.to_thread(there.run_until_complete, db.save(_Row(name="a")))
    lock = db_cli._loops[there].files[db._file].lock
    writer, real, held = lock.writer(), db_cli._Writer.close, {}

    def close(closed):
        def _try():
            held[closed] = not lock.mutex.acquire(blocking=False)
            if not held[closed]:
                lock.mutex.release()
        thread = threading.Thread(target=_try)
        thread.start()
        thread.join()
        real(closed)
    with contextlib.closing(sqlite3.connect(db._path_str, isolation_level=None)) as other:
        if waiting:
            other.execute("BEGIN IMMEDIATE")
            save = there.create_task(db.save(_Row(name="b"), skip_errors=False))
            await asyncio.to_thread(there.run_until_complete, asyncio.sleep(0.1))
        monkeypatch.setattr(db_cli._Writer, "close", close)
        await db.close()
    assert held[writer] is waiting
    if waiting:
        assert await asyncio.to_thread(there.run_until_complete, save)
        await asyncio.to_thread(there.run_until_complete, db.close())
    there.close()


async def test_a_migration_whose_connection_was_closed_as_it_waited(tmp_path):
    """By `close()` in another loop, while its own was stopped: "foreign keys still on:
    migrations not run", and nothing saved."""
    path = tmp_path / "a.db"
    await (await _save(path, 1)).close()
    (tmp_path / "migrations").mkdir()
    (tmp_path / "migrations" / "001_ten.py").write_text(
        "from sqlalchemy import text\n"
        "version = 1\n"
        "async def upgrade(conn):\n"
        "    await conn.execute(text('UPDATE rows SET n = n * 10'))\n")
    db = AsyncDB(path, "rows", _Row)
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        there = asyncio.new_event_loop()
        save = there.create_task(db.save(_Row(name="2", n=2), skip_errors=False))
        await asyncio.to_thread(there.run_until_complete, asyncio.sleep(0.1))
        await db.close()
    await asyncio.to_thread(there.run_until_complete, save)
    await asyncio.to_thread(there.run_until_complete, db.close())
    there.close()
    assert _rows_in(path) == [2, 10]


async def test_a_ctrl_c_does_not_close_the_connection_a_thread_uses(tmp_path, monkeypatch):
    """The one that puts the file in WAL mode: the process crashed, now and then."""
    begun, go_on, done, errors = (*(threading.Event() for _ in range(3)), [])

    def slowly(file, fn, *args):
        begun.set()
        go_on.wait(5)
        try:
            fn(*args)
        except Exception as e:
            errors.append(e)
        done.set()
    monkeypatch.setattr(db_cli, "_timed_fsync", slowly)
    db = AsyncDB(tmp_path / "a.db", "rows", _Row)
    first_use = db_cli._ensure_wal(db._file)
    first_use.send(None)
    begun.wait(5)
    with pytest.raises(KeyboardInterrupt):
        first_use.throw(KeyboardInterrupt())
    go_on.set()
    await asyncio.to_thread(done.wait, 5)
    assert not errors


# ─── what `conn.execute()` gives, in a block that writes ─────────────────

async def test_the_rows_of_a_statement_are_those_of_when_it_ran(db):
    """Read little by little, a loop that updated what it was reading met its rows again,
    251 times for 50; and what a DELETE took away was missing from a SELECT before it."""
    await db.save_batch([_Row(id=str(i), name=str(i), n=i) for i in range(50)])
    async with db.transaction() as conn:
        await conn.execute(text("CREATE INDEX by_n ON rows (n)"))
        seen = 0
        for id, n in await conn.execute(text("SELECT id, n FROM rows WHERE n >= 0")):
            seen += 1
            assert seen <= 50
            await conn.execute(text("UPDATE rows SET n = :n WHERE id = :id"), {"n": n + 99, "id": id})
        before = await conn.execute(text("SELECT id FROM rows"))
        gone = await conn.execute(text("DELETE FROM rows WHERE n < 109 RETURNING id"))
        assert gone.rowcount == 10
        await db.delete_many(conn=conn, n__lt=119)
        assert len(before.fetchall()) == 50 and len(gone.fetchall()) == 10
        first = await conn.execute(text("SELECT id FROM rows"))
        assert first.fetchone()
        with contextlib.suppress(ZeroDivisionError), conn.begin_nested():
            await conn.execute(text("CREATE TABLE other (a)"))
            raise ZeroDivisionError
        assert len(first.fetchall()) == 29


async def test_a_failure_halfway_through_the_rows_is_sqlalchemys(db):
    async with db.transaction() as conn:
        with pytest.raises(sa_exc.OperationalError, match="integer overflow"):
            await conn.execute(text(
                "SELECT abs(v) FROM (SELECT 1 AS v UNION ALL SELECT -9223372036854775808)"))
        assert (await conn.execute(text("SELECT 1"))).scalar() == 1


async def test_a_migration_may_copy_a_table_into_itself(tmp_path):
    """It never ended: each row it added was the next one it read."""
    path = tmp_path / "a.db"
    with contextlib.closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE rows (id TEXT PRIMARY KEY, name TEXT, n INTEGER)")
        conn.executemany("INSERT INTO rows VALUES (?, ?, 0)", [(str(i), str(i)) for i in range(50)])
    (tmp_path / "migrations").mkdir()
    (tmp_path / "migrations" / "001_twice.py").write_text(
        "from sqlalchemy import text\n"
        "version = 1\n"
        "async def upgrade(conn):\n"
        "    for n, (id,) in enumerate(await conn.execute(text('SELECT id FROM rows'))):\n"
        "        assert n < 50\n"
        "        await conn.execute(text('INSERT INTO rows VALUES (:id, :id, 1)'), {'id': id + 'x'})\n")
    db = AsyncDB(path, "rows", _Row)
    assert await db.count() == 100
    await db.close()


# ─── tables that differ from the dataclass ───────────────────────────────

@pytest.mark.parametrize("declared, kind, values", [
    ("TEXT", int, [9, 10, 100]), ("TEXT", float, [9.5, 10.0, 1e300]), ("TEXT", bool, [True, False]),
    ("INTEGER", str, ["9", "10", "x"]), ("REAL", int, [9, 10, 100]), ("", float, [0.1, 2.0]),
    ("INTEGER", int, [9, -1, 2**62])])
async def test_a_long_list_of_values_finds_what_a_short_one_does(tmp_path, declared, kind, values):
    """Past 1000 values, numbers in a TEXT column were all "not in" the list:
    `delete_many(n__not_in=...)` deleted them."""
    row = make_dataclass("Row", [("id", int, field(metadata={"primary_key": True})), ("n", kind)])
    path = tmp_path / "a.db"
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute(f"CREATE TABLE rows (id INTEGER PRIMARY KEY, n {declared})")
    db = AsyncDB(path, "rows", row)
    await db.save_batch([row(i, v) for i, v in enumerate(values)])
    more = [kind(i) for i in range(20_000, 21_500)] if kind is not bool else [True] * 1500
    for some in (values, values[:1], more[:1]):
        for op in ("n__in", "n__not_in"):
            short = await db.count(**{op: some})
            assert await db.count(**{op: some + more}) == (
                short if kind is not bool else await db.count(**{op: some + more[:9]})), (op, some)
    assert await db.delete_many(n__not_in=values + more) == 0
    await db.close()


async def test_names_in_another_case_are_the_same_names(tmp_path, caplog):
    """A table made by hand: each start added its indexes once more, and its foreign key
    was said to be missing."""
    @dataclass
    class Parent:
        id: int = field(metadata={"primary_key": True})

    @dataclass
    class Child:
        id: int = field(metadata={"primary_key": True})
        email: str = field(default="", metadata={"unique": True})
        pid: int | None = field(default=None, metadata={
            "foreign_key": "parent.id", "on_delete": "CASCADE", "index": True})
    path = tmp_path / "a.db"
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE Parent (ID INTEGER PRIMARY KEY)")
        conn.execute("CREATE TABLE Child (ID INTEGER PRIMARY KEY, Email TEXT, "
                     "PID INTEGER REFERENCES Parent(ID) ON DELETE CASCADE)")

    def _indexes():
        with contextlib.closing(sqlite3.connect(path)) as conn:
            return conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()
    for _ in range(3):
        parents = AsyncDB(path, "parent", Parent)
        db = AsyncDB(path, "child", Child, strict_schema=True)
        await db.count()
        assert len(_indexes()) == 2
        await db.close()
        await parents.close()


async def test_an_index_on_an_expression_is_not_one_on_a_column(tmp_path):
    @dataclass
    class Row:
        id: int = field(metadata={"primary_key": True})
        none: int = field(default=0, metadata={"index": True})
    path = tmp_path / "a.db"
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE rows (id INTEGER PRIMARY KEY, none INTEGER NOT NULL)")
        conn.execute("CREATE INDEX by_expression ON rows (none + 1)")
    async with AsyncDB(path, "rows", Row) as db:
        await db.count()
    with contextlib.closing(sqlite3.connect(path)) as conn:
        assert len(conn.execute("PRAGMA index_list(rows)").fetchall()) == 2


async def test_two_index_names_that_differ_only_in_case(tmp_path):
    """`idx_User_group_code` and `idx_user_group_code` are one name for SQLite: the second
    table could not be used."""
    @dataclass
    class User:
        id: int = field(metadata={"primary_key": True})
        group_code: int = field(default=0, metadata={"index": True})

    @dataclass
    class Group:
        id: int = field(metadata={"primary_key": True})
        code: int = field(default=0, metadata={"index": True})
    for first, second in ((("User", User), ("user_group", Group)),
                          (("user_group", Group), ("User", User))):
        path = tmp_path / f"{first[0]}.db"
        for table, schema in (first, second):
            async with AsyncDB(path, table, schema) as db:
                await db.save(schema(1), skip_errors=False)
                assert await db.count() == 1


async def test_an_update_where_a_foreign_key_refers_to_a_primary_key_of_two_columns(tmp_path):
    @dataclass
    class Parent:
        a: int = field(metadata={"primary_key": True})
        b: int = field(metadata={"primary_key": True})
        x: int = 0
        u: int = field(default=0, metadata={"unique": True})
    path = tmp_path / "a.db"
    async with AsyncDB(path, "par", Parent) as db:
        await db.save_batch([Parent(1, 1, u=7)], on_conflict=["a", "b"])
    with contextlib.closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE ch (id INTEGER PRIMARY KEY, a INT, b INT, "
                     "FOREIGN KEY (a, b) REFERENCES par ON UPDATE CASCADE)")
        conn.execute("INSERT INTO ch VALUES (1, 1, 1)")
    async with AsyncDB(path, "par", Parent) as db:
        assert await db.update_many({"x": 5}, u=7) == 1
        assert await db.update_many({"b": 2}, u=7) == 1
    with contextlib.closing(sqlite3.connect(path)) as conn:
        assert conn.execute("SELECT a, b FROM ch").fetchall() == [(1, 2)]


async def test_a_table_with_a_generated_column_can_be_read(tmp_path):
    @dataclass
    class Row:
        id: int = field(metadata={"primary_key": True})
        a: int = 0
        b: int | None = None
    path = tmp_path / "a.db"
    with contextlib.closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE rows (id INTEGER PRIMARY KEY, a INTEGER NOT NULL, "
                     "b INTEGER GENERATED ALWAYS AS (a * 2) VIRTUAL)")
        conn.execute("INSERT INTO rows (id, a) VALUES (1, 5)")
    async with AsyncDB(path, "rows", Row) as db:
        assert await db.find(b=10) == [Row(1, 5, 10)]


# ─── the order of a block's writes ───────────────────────────────────────

@dataclass
class _Child(IdModel):
    parent: str | None = field(default=None, metadata={
        "foreign_key": "rows.id", "on_delete": "CASCADE"})


@pytest.mark.parametrize("beside", [True, False])
@pytest.mark.parametrize("first", ["save_batch", "save_each", "update_many"])
async def test_the_tasks_of_a_block_write_in_order_of_arrival(tmp_path, first, beside):
    """A long write waited for the one under way, and then queued again to have the thread,
    behind what had come after it: the older value was the one that stayed."""
    from esuls._db.threads import _yielded
    db, other = (AsyncDB(tmp_path / "a.db", t, _Row) for t in ("rows", "others"))
    await other.count()
    await db.save(_Row(id="0", n=0))
    old = [_Row(id=str(i), n=1) for i in range(1500)]
    async with db.transaction() as conn:
        writes = {
            "save_batch": lambda: db.save_batch(old, conn=conn),
            "save_each": lambda: db.save_each(old, conn=conn),
            "update_many": lambda: db.update_many({"n": 1}, n__lt=5, conn=conn),
        }
        batch = [_Row(id=str(i)) for i in range(2000)]
        _yielded.t = time.monotonic() if beside else 0      # a step of the loop is due
        await asyncio.gather(
            *([other.save_batch(batch, conn=conn)] if beside else []),
            writes[first](), db.update_fields("0", n=2, conn=conn),
            db.save(_Row(id="last", n=3), conn=conn))
    assert (await db.get_by_id("0")).n == 2
    await db.close()


async def test_a_delete_that_takes_others_with_it_keeps_its_place(tmp_path):
    db, children, other = (AsyncDB(tmp_path / "a.db", t, c) for t, c in (
        ("rows", _Row), ("children", _Child), ("others", _Row)))
    for table in db, children, other:
        await table.count()
    await db.save(_Row(id="p"))
    await children.save_batch([_Child(parent="p") for _ in range(1500)])
    async with db.transaction() as conn:
        await asyncio.gather(
            other.save_batch([_Row(id=str(i)) for i in range(2000)], conn=conn),
            db.delete("p", conn=conn), db.save(_Row(id="p", n=2), conn=conn))
    assert (await db.get_by_id("p")).n == 2
    assert await children.count() == 0
    await db.close()


@pytest.mark.parametrize("second", ["save", "update_fields", "batch"])
@pytest.mark.parametrize("first", ["save", "update_fields", "update_many", "short batch"])
async def test_the_first_writes_after_a_pause_keep_their_order(db, first, second):
    """The loop is due a step then: the first write took it outside its turn."""
    async def _write(how, name, conn):
        if how == "update_fields":
            await db.update_fields("1", name=name, conn=conn)
        elif how == "update_many":
            await db.update_many({"name": name}, id="1", conn=conn)
        elif how == "save":
            await db.save(_Row(id="1", name=name), conn=conn)
        else:
            await db.save_batch([_Row(id="1", name=name)], conn=conn)
    await db.save(_Row(id="1"))
    for _ in range(3):
        async with db.transaction() as conn:
            await asyncio.sleep(0.012)
            await asyncio.gather(_write(first, "first", conn), _write(second, "second", conn))
        assert (await db.get_by_id("1")).name == "second"


async def test_a_save_as_the_loop_is_due_a_step_is_not_in_the_savepoint_of_another(db):
    async with db.transaction() as conn:
        await conn.execute(text("SELECT 1"))
        await asyncio.sleep(0.012)
        task = asyncio.create_task(db.save(_Row(id="1"), conn=conn))
        await asyncio.sleep(0)
        savepoint = conn.begin_nested()
        await conn.execute(text("SELECT 1"))
        savepoint.rollback()
        assert await task
    assert await db.get_by_id("1") is not None


def _uncovered_jumps(code, path=()):
    """Lines where a loop jumps back out of the handlers its head is under: there CPython
    3.14 looks for signals, and what a `with` took is not given back."""
    def _handler(offset):
        found = [e for e in entries if e.start <= offset < e.end]
        return found[-1].target if found else None
    entries = dis.Bytecode(code).exception_entries
    before = None
    for ins in dis.get_instructions(code):
        if ins.opname.startswith("JUMP_BACKWARD") and before == "NOT_TAKEN":
            if _handler(ins.offset) != _handler(ins.jump_target):
                yield ins.positions.lineno
        before = ins.opname
    for const in code.co_consts:
        if hasattr(const, "co_code"):
            yield from _uncovered_jumps(const)


def test_no_lock_is_held_where_a_ctrl_c_would_leave_it_so():
    """`[x for x in xs if ...]` under a guard, 1 interrupt of 2,000: the next to need the
    guard waited for ever."""
    from esuls import _db
    found = []
    for part in sorted(Path(_db.__file__).parent.glob("*.py")):
        source = part.read_text()
        held = [
            (item.context_expr, node.body[0].lineno, node.body[-1].end_lineno)
            for node in ast.walk(ast.parse(source))
            if isinstance(node, (ast.With, ast.AsyncWith)) for item in node.items
            if re.search(r"guard|mutex|lock\b", ast.unparse(item.context_expr))]
        assert held or part.name not in ("state.py", "turns.py", "writes.py")
        for line in _uncovered_jumps(compile(source, str(part), "exec")):
            found += [f"{part.name}:{line} under {ast.unparse(what)}"
                      for what, first, last in held if first <= line <= last]
    assert not found


# ─── a thread at work, and who waits for it interrupted ──────────────────

@pytest.mark.parametrize("how", ["batch", "block", "task of a block"])
def test_two_ctrl_c_do_not_leave_a_write_in_part(tmp_path, monkeypatch, how):
    """The second came as the task waited for the thread: the ROLLBACK ran under the
    INSERTs, and those that followed were committed one by one."""
    path, rows = tmp_path / "a.db", [_Row(id=str(i), n=i) for i in range(20_000)]
    interrupted = []

    async def _interrupted(*args):
        while not _a_thread_is_in("do_executemany"):
            time.sleep(0.0005)
        time.sleep(0.003)
        interrupted.append(_a_thread_is_in("do_executemany"))
        raise KeyboardInterrupt

    async def _write():
        db = AsyncDB(path, "rows", _Row)
        await db.count()
        # Where the first Ctrl-C, a cancellation, has the task wait for the thread; or
        # the block, for its task.
        if how == "task of a block":
            monkeypatch.setattr(db_cli._TransactionConn, "settled", _interrupted)
        else:
            monkeypatch.setattr(db_cli, "_wait_out", _interrupted)
        cancel = asyncio.current_task().cancel
        if how == "batch":
            asyncio.get_running_loop().call_later(0, cancel)
            await db.save_batch(rows)
        async with db.transaction() as conn:
            if how == "block":
                asyncio.get_running_loop().call_later(0, cancel)
                await db.save_batch(rows, conn=conn)
            task = asyncio.create_task(db.save_batch(rows, conn=conn))
            while not _a_thread_is_in("do_executemany"):
                await asyncio.sleep(0)
            cancel()
            await asyncio.sleep(10)
            await task
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(_write())
    assert interrupted == [True]
    time.sleep(0.2)                         # what the thread still writes, if it does
    assert len(_rows_in(path)) in (0, 20_000)


async def test_a_rollback_that_a_ctrl_c_stops_leaves_the_transaction_open(tmp_path):
    """A third one: what the thread goes on writing is committed by nobody."""
    db = await _save(tmp_path / "a.db", 1)
    lock = db._file.here().lock
    dbapi, go = lock.writer().dbapi, threading.Event()
    db_cli._begin(dbapi)

    def _write():
        go.wait()
        for n in range(100):
            dbapi.execute("INSERT INTO rows (id, n) VALUES (?, 7)", (f"late {n}",))
    job = lock.thread.submit(_write)
    signal.setitimer(signal.ITIMER_REAL, 0.05)
    old = signal.signal(signal.SIGALRM, signal.default_int_handler)
    try:
        with pytest.raises(KeyboardInterrupt):
            dbapi.rollback()
    finally:
        signal.signal(signal.SIGALRM, old)
    go.set()
    await db.save(_Row(id="next"), skip_errors=False)       # undoes it, once it has ended
    await job
    assert len(_rows_in(db.db_path)) == 2
    await db.close()


async def test_a_ctrl_c_as_a_job_is_told_ended_does_not_lose_it(monkeypatch):
    """`asyncio.run()` then waits for the task, which waited for that alone."""
    loop, thread = asyncio.get_running_loop(), db_cli._WriterThread()
    real, handles = loop.call_soon_threadsafe, []

    def _call_soon_threadsafe(callback, *args):
        handles.append(callback)
        if len(handles) == 1:                   # interrupted inside: it never ran to its end
            return real(lambda: None)
        return real(callback, *args)
    monkeypatch.setattr(loop, "call_soon_threadsafe", _call_soon_threadsafe)
    assert await asyncio.wait_for(thread.run(lambda: 7), 2) == 7
    handles.clear()
    assert await asyncio.wait_for(db_cli._in_own_thread(lambda: 8), 2) == 8
    monkeypatch.undo()
    thread.stop()


def _a_thread_is_in(function: str) -> bool:
    return any(f.f_code.co_name == function for f in sys._current_frames().values())


def test_a_ctrl_c_does_not_roll_back_under_a_group_of_saves(tmp_path, monkeypatch):
    path, under = tmp_path / "a.db", []
    run_group, rollback = db_cli._run_group, db_cli._rollback_quietly

    def _slow_group(*args):
        time.sleep(0.1)
        return run_group(*args)

    def _rollback(dbapi):
        rollback(dbapi)
        under.append(_a_thread_is_in("_slow_group"))

    async def _wait_out(fut):
        while not _a_thread_is_in("_slow_group"):
            time.sleep(0.0005)
        raise KeyboardInterrupt

    async def _write():
        db = AsyncDB(path, "rows", _Row)
        await db.count()
        for name, new in (("_run_group", _slow_group), ("_rollback_quietly", _rollback),
                          ("_wait_out", _wait_out), ("_commits_off_loop", lambda file: True)):
            monkeypatch.setattr(db_cli, name, new)
        await asyncio.gather(*(db.save(_Row(id=str(i), n=i)) for i in range(20)))
    with pytest.raises(KeyboardInterrupt):
        asyncio.run(_write())
    assert under and not any(under)


async def test_a_cancellation_at_every_step_of_the_loop_leaves_the_thread_its_time(db):
    """As anyio does, until the task ends: the loop spun, and the thread had no time."""
    await db.count()
    loop, steps = asyncio.get_running_loop(), 0

    def _again():
        nonlocal steps
        if not task.done():
            steps += 1
            task.cancel("of the scope")
            loop.call_soon(_again)
    task = asyncio.create_task(db.save_batch([_Row(name=str(i)) for i in range(20_000)]))
    await asyncio.sleep(0.005)
    start = time.monotonic()
    _again()
    with pytest.raises(asyncio.CancelledError) as e:
        await task
    assert e.value.args == ("of the scope",)        # by which it knows its own
    assert steps < 1500 * (time.monotonic() - start) + 20


@pytest.mark.parametrize("what", ["stream", "close", "first use"])
async def test_the_cancellation_raised_is_the_one_that_came(tmp_path, monkeypatch, what):
    db = AsyncDB(tmp_path / "a.db", "rows", _Row)
    if what != "first use":
        await db.save_batch([_Row(name=str(i)) for i in range(3000)])
    real, cancel = threads._wait_out, ["of the scope"]

    async def _slowly(fut):
        if cancel:                      # once: two in a step are of two that cancel
            asyncio.get_running_loop().call_soon(task.cancel, cancel.pop())
        return await real(fut)
    for part in threads, lifecycle:
        monkeypatch.setattr(part, "_wait_out", _slowly)

    async def _use():
        if what == "stream":
            async for _ in db.stream():
                pass
        await (db.close() if what == "close" else db.count())
    task = asyncio.create_task(_use())
    with pytest.raises(asyncio.CancelledError) as e:
        await task
    assert e.value.args == ("of the scope",)
    monkeypatch.undo()
    await db.close()


@pytest.mark.parametrize("message, together, left", [
    ((), True, ()), ((), False, ()), (("of a scope around",), False, ("of the scope",)),
    (("of a scope around",), True, ("of the scope",))])
@pytest.mark.parametrize("what", ["thread", "own thread", "block"])
async def test_a_cancel_after_that_of_a_scope_is_not_taken_for_the_scopes(
        db, what, message, together, left):
    """A server that stops, or a timeout around: the scope knew the message, and the task
    went on."""
    loop, go = asyncio.get_running_loop(), threading.Event()
    thread = db._file.here().lock.thread

    async def _block():
        async with db.transaction() as conn:
            batch = asyncio.create_task(conn.in_turn(lambda: (go.wait, True)))
            await asyncio.sleep(0)
            try:
                raise ValueError
            finally:
                del batch
    await db.count()
    task = asyncio.create_task(
        thread.run(go.wait) if what == "thread"
        else db_cli._own_thread_to_the_end(go.wait) if what == "own thread" else _block())
    await asyncio.sleep(0.02)
    task.cancel("of the scope")
    if not together:
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    task.cancel(*message)
    loop.call_later(0.01, go.set)
    with pytest.raises(asyncio.CancelledError) as e:
        await task
    assert e.value.args == left


@pytest.mark.parametrize("who", ["block", "child"])
def test_a_block_ends_after_a_ctrl_c_that_took_what_keeps_its_connection(tmp_path, who):
    """It came between taking the connection for a batch and giving it back: the ROLLBACK
    waited for that for ever, and with it every other write."""
    db = AsyncDB(tmp_path / "a.db", "rows", _Row)

    async def _interrupted(conn):
        await conn.alone().__aenter__()
        raise ValueError("a Ctrl-C")

    async def _block():
        async with db.transaction() as conn:
            await db.save(_Row(id="undone"), conn=conn)
            if who == "block":
                await _interrupted(conn)
            await asyncio.gather(_interrupted(conn))
    loop = asyncio.new_event_loop()
    try:
        loop.call_later(5, loop.stop)
        with pytest.raises(ValueError):
            loop.run_until_complete(_block())
        assert loop.run_until_complete(db.save(_Row(id="after")))
        assert loop.run_until_complete(db.count()) == 1
        loop.run_until_complete(db.close())
    finally:
        loop.close()


async def test_a_block_goes_on_after_a_ctrl_c_in_a_task_of_it(db):
    async with db.transaction() as conn:
        go = threading.Event()
        ended = []

        async def _interrupted():
            keep = conn.alone()
            await keep.__aenter__()
            conn._thread.submit(lambda: (go.wait(), ended.append(True)))
            raise ValueError("a Ctrl-C")
        with pytest.raises(ValueError):
            await asyncio.create_task(_interrupted())
        threading.Timer(0.05, go.set).start()
        async with asyncio.timeout(5):
            assert await db.save(_Row(id="1"), conn=conn)
        assert ended                            # not beside the job of that task
    assert await db.count() == 1


_IN_BLOCK = {
    "save": lambda db, conn, i: db.save(_Row(id=str(i), n=1), conn=conn),
    "update": lambda db, conn, i: db.update_fields(str(i), conn=conn, n=1),
    "delete": lambda db, conn, i: db.delete(str(i), conn=conn),
    "update_many": lambda db, conn, i: db.update_many({"n": 1}, conn=conn, id=str(i)),
    "save_batch": lambda db, conn, i: db.save_batch([_Row(id=str(i), n=1)], conn=conn),
}


@pytest.mark.parametrize("what", _IN_BLOCK)
async def test_a_write_in_a_block_told_cancelled_is_not_in_the_file(db, what):
    """The loop had its step after the write, and the cancellation that came in it was told
    of the write: tried again, an id=None made two rows."""
    exists = what in ("update", "delete", "update_many")
    if exists:
        await db.save_batch([_Row(id=str(i)) for i in range(4000)])
    done = 0

    async def _series(conn):
        nonlocal done
        for i in range(4000):
            time.sleep(0.00002)
            await _IN_BLOCK[what](db, conn, i)
            done += 1
    async with db.transaction() as conn:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.03):
                await _series(conn)
    assert 0 < done < 4000                      # it came, and not after all of them
    there = await db.count() if not exists else (
        4000 - await db.count() if what == "delete" else await db.count(n=1))
    assert there == done


@pytest.mark.parametrize("mode", ["NORMAL", "FULL"])
async def test_a_cancellation_put_off_by_the_last_write_comes_before_the_commit(tmp_path, mode):
    db = AsyncDB(tmp_path / "a.db", "rows", _Row, synchronous=mode)
    await db.count()
    told = []

    async def _block():
        async with db.transaction() as conn:
            await asyncio.sleep(0.012)          # the loop is due a step
            asyncio.get_running_loop().call_soon(task.cancel)
            told.append(await db.save(_Row(id="1"), conn=conn))
    task = asyncio.create_task(_block())
    with pytest.raises(asyncio.CancelledError):
        await task
    assert told == [True]
    assert await db.count() == 0
    await db.close()


async def _save_as_it_is_cancelled(db, conn, id):
    """A write of a block, with a `cancel()` in the step that the loop has after it."""
    await asyncio.sleep(0.012)                  # the loop is due one
    asyncio.get_running_loop().call_soon(asyncio.current_task().cancel)
    return await db.save(_Row(id=id), conn=conn)


async def test_a_task_that_ends_with_its_write_in_a_block_is_not_told_cancelled(db):
    """`t = create_task(db.save(...)); t.cancel()`: the row was in the file."""
    async with db.transaction() as conn:
        task = asyncio.create_task(_save_as_it_is_cancelled(db, conn, "1"))
        assert await task
    assert await db.count() == 1


async def test_a_cancellation_put_off_by_a_write_in_a_block_comes_where_the_task_waits(db):
    async with db.transaction() as conn:
        assert await _save_as_it_is_cancelled(db, conn, "1")
        with pytest.raises(asyncio.CancelledError):
            async with asyncio.timeout(5):
                await asyncio.Event().wait()
        assert asyncio.current_task().uncancel() == 0       # one
        await db.save(_Row(id="2"), conn=conn)
        await asyncio.sleep(0.001)                          # and not again
    assert await db.count() == 2


@pytest.mark.parametrize("how", ["Ctrl-C", "cancel"])
def test_a_ctrl_c_as_a_block_writes_stops_it(tmp_path, how):
    """`asyncio.run()` cancels the task at whatever line it is, as it runs: that was taken
    for one of before, and the block wrote to its end."""
    db, done = AsyncDB(tmp_path / "a.db", "rows", _Row), []

    async def _block():
        async with db.transaction() as conn:
            for i in range(20_000):
                if i == 300:
                    if how == "cancel":
                        asyncio.current_task().cancel()
                    else:
                        signal.raise_signal(signal.SIGINT)
                await db.save(_Row(id=str(i)), conn=conn)
                done.append(i)
    # Python's own handler: a shell starts what it runs in the background with none.
    handler = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        with pytest.raises(asyncio.CancelledError if how == "cancel" else KeyboardInterrupt):
            asyncio.run(_block())
    finally:
        signal.signal(signal.SIGINT, handler)
    assert 300 <= len(done) < 20_000
    assert asyncio.run(db.count()) == 0
    asyncio.run(db.close())


@pytest.mark.parametrize("kind", ["timeout", "scope"])
async def test_a_timeout_left_with_the_write_done_cancels_nothing_after_it(db, kind):
    """In a task cancelled before, that went on: its COMMIT was, and the block undone."""
    anyio = pytest.importorskip("anyio")

    async def _block():
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.Event().wait()
        async with db.transaction() as conn:
            await asyncio.sleep(0.012)
            if kind == "timeout":
                async with asyncio.timeout(0):
                    await db.save(_Row(id="1"), conn=conn)
            else:
                with anyio.CancelScope() as scope:
                    asyncio.get_running_loop().call_soon(scope.cancel)
                    await db.save(_Row(id="1"), conn=conn)
                    assert scope.cancel_called
            await db.save(_Row(id="2"), conn=conn)
        await asyncio.sleep(0.001)
        return asyncio.current_task().cancelling()
    task = asyncio.create_task(_block())
    await asyncio.sleep(0)
    task.cancel()
    assert await task == 1
    assert await db.count() == 2


@pytest.mark.parametrize("shield", [True, False])
async def test_what_a_scope_shields_is_written_after_a_cancellation_put_off(db, shield):
    anyio = pytest.importorskip("anyio")
    async with db.transaction() as conn:
        await asyncio.sleep(0.012)
        with anyio.CancelScope() as scope:
            asyncio.get_running_loop().call_soon(scope.cancel)
            await db.save(_Row(id="1"), conn=conn)
            assert scope.cancel_called
            with anyio.CancelScope(shield=shield):
                await db.save(_Row(id="clean-up"), conn=conn)
    assert await db.count() == 1 + shield


async def test_a_close_that_is_cancelled_leaves_nothing_of_the_file(tmp_path, monkeypatch):
    from esuls._db.files import _kept
    db = await _save(tmp_path / "a.db", 1)
    file, before = db._file, len(_kept)
    file.fsync_failed = OSError("of before")
    real = threads._wait_out

    async def _cancelled(fut):
        asyncio.get_running_loop().call_soon(task.cancel)
        return await real(fut)
    monkeypatch.setattr(lifecycle, "_wait_out", _cancelled)
    task = asyncio.create_task(db.close())
    with pytest.raises(asyncio.CancelledError):
        await task
    assert file not in _kept and len(_kept) == before - 1
    assert file.fsync_failed is None                # the WAL is in the file
    assert file not in db_cli._this_loop().files


def test_two_loops_find_a_place_given_up_each():
    """Looking for one, a loop took the whole list: another that looked meanwhile found it
    empty, and started a thread more for each write that gave up under load."""
    class _Place:
        gen, fd = "gen", 1

        def take_over(self, loop, arrived):
            if not others:              # the other loop looks while this one is at it
                others.append(None)
                others[0] = turns._place_given_up(file, "gen", loop, arrived)
            return True

    others: list = []
    first, second = _Place(), _Place()
    file = types.SimpleNamespace(given_up=[first, second])
    found = turns._place_given_up(file, "gen", None, None)
    assert {id(found), id(others[0])} == {id(first), id(second)}
    assert file.given_up == []


def test_writes_that_give_up_do_not_leave_a_thread_each(tmp_path):
    """With two loops waiting, the place one gave up was taken for lost."""
    db = asyncio.run(_save(tmp_path / "a.db", 1))
    held = sqlite3.connect(db.db_path, isolation_level=None)
    code = """if True:
        import asyncio, sys
        from esuls.db_cli import AsyncDB
        from esuls.tests.test_db_after_split import _Row
        async def main():
            db = AsyncDB(sys.argv[1], "rows", _Row)
            async with db.transaction() as conn:
                await db.save(_Row(id="other"), conn=conn)
                print("in", flush=True)
                await asyncio.to_thread(sys.stdin.read, 1)
            await db.close()
        asyncio.run(main())
    """
    other = subprocess.Popen([sys.executable, "-c", code, db._path_str],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    assert other.stdout.readline() == b"in\n"

    async def _give_up():
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(0.02):
                await db.save(_Row(id="mine"))

    def _use():
        for _ in range(40):
            asyncio.run(_give_up())
    users = [threading.Thread(target=_use) for _ in range(3)]
    try:
        for user in users:
            user.start()
        for user in users:
            user.join()
        assert sum(t.name == "esuls-turn" for t in threading.enumerate()) <= 20
    finally:
        other.communicate(b"x")
        held.close()
    asyncio.run(db.close())


# ─── a lock a Ctrl-C leaves held ─────────────────────────────────────────

def _held_by_this_thread(lock) -> bool:
    got = []

    def _try():
        got.append(lock.acquire(blocking=False))
        if got[0]:
            lock.release()
    thread = threading.Thread(target=_try)
    thread.start()
    thread.join()
    return not got[0]


@pytest.mark.parametrize("nested", [False, True])
def test_a_ctrl_c_as_a_lock_is_taken_does_not_leave_it_held(nested):
    """It did, more than once in two of these: what waited for the lock next, in another
    thread, waited for ever."""
    from esuls._db.threads import _Guard

    def _interrupt(*_):
        raise KeyboardInterrupt

    def _use(lock):
        with lock:
            if nested:
                with lock:
                    pass
    was = signal.signal(signal.SIGALRM, _interrupt)
    held = 0
    try:
        for n in range(400):
            lock = _Guard()
            try:
                signal.setitimer(signal.ITIMER_REAL, 2e-5 + n % 20 * 1e-5)
                while True:
                    _use(lock)
            except KeyboardInterrupt:
                held += _held_by_this_thread(lock)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, was)
    assert held == 0


def test_every_lock_is_one_a_ctrl_c_does_not_leave_held():
    parts = Path(db_cli.__file__).parent / "_db"
    assert [p.name for p in parts.glob("*.py")
            if re.search(r"threading\.R?Lock\(|with [\w.]*fewer_writers", p.read_text())] == []


async def test_a_block_does_not_write_over_what_a_task_of_it_saved_later(db):
    """`save()` has taken the values of the row before the loop gets its step: with the step
    before the write, a task that began in it changed the row, saved it, and the older
    values went over it, both told True."""
    async with db.transaction() as conn:
        rows, now = [_Row(id=str(i)) for i in range(40)], {}

        async def _done():
            now["row"].n = 7
            now["told"] = now["row"].id, await db.save(now["row"], conn=conn)
        task = asyncio.create_task(_done())
        for row in rows:
            now["row"] = row
            time.sleep(0.0005)
            await db.save(row, conn=conn)
        await task
    id, told = now["told"]
    assert told and (await db.get_by_id(id)).n == 7


# ─── plain numbers in a TEXT column ──────────────────────────────────────

@dataclass
class _Plain(IdModel):
    flag: bool | None = None
    n: int | None = None
    x: float | None = None


@pytest.fixture
def text_columns(tmp_path):
    """The table of a class whose fields were aliases up to 0.28, or `str`."""
    path = tmp_path / "text.db"
    with contextlib.closing(sqlite3.connect(path)) as c:
        c.executescript("""
            CREATE TABLE t (id TEXT NOT NULL PRIMARY KEY, flag TEXT, n TEXT, x TEXT,
                            created_at TEXT, updated_at TEXT);
            INSERT INTO t (id, flag, n, x) VALUES
                ('a', 'false', '9', '9.5'), ('b', 'true', '10', '10.0'),
                ('c', '0', '100', '100.25'), ('d', '1', '5', '5'), ('e', NULL, NULL, NULL);
        """)
    return path


async def test_a_plain_bool_in_a_text_column_reads_as_it_was_saved(text_columns):
    """'0' and 'false' are strings that are not empty: a False read back True, and
    `flag=False` did not find it."""
    db = AsyncDB(text_columns, "t", _Plain)
    try:
        assert [r.flag for r in await db.find(order_by="id")] == [False, True, False, True, None]
        await db.save(_Plain(id="f", flag=False), skip_errors=False)
        await db.save(_Plain(id="g", flag=True), skip_errors=False)
        await db.update_many({"flag": False}, id="b")
        assert (await db.get_by_id("f")).flag is False
        assert (await db.get_by_id("g")).flag is True

        async def ids(**where):
            return [r.id for r in await db.find(**where, order_by="id")]
        assert await ids(flag=False) == await ids(flag__in=[False]) == ["a", "b", "c", "f"]
        assert await ids(flag=True) == await ids(flag__neq=False) == ["d", "g"]
        assert await db.count(flag=False) == 4
        groups = await db.aggregate(group_by="flag", count=True)
        assert {g["flag"]: g["count"] for g in groups} == {None: 1, False: 4, True: 2}
    finally:
        await db.close()


async def test_a_text_column_stores_and_compares_as_the_declared_type(text_columns):
    """Bound as they were, 1 and 1.0 of a `float` were two values, a Decimal was refused,
    and a `bool` took "no"."""
    db = AsyncDB(text_columns, "t", _Plain)
    try:
        await db.save(_Plain(id="f", n=7.0, x=1), skip_errors=False)
        await db.save(_Plain(id="g", n=Decimal(7), x=Decimal("1.0")), skip_errors=False)
        for same in (1, 1.0, Decimal(1)):
            assert [r.id for r in await db.find(x=same, order_by="id")] == ["f", "g"], same
        for same in (7, 7.0, Decimal(7)):
            assert [r.id for r in await db.find(n=same, order_by="id")] == ["f", "g"], same
            assert await db.count(n__in=[same, 1.5]) == 2
        row = await db.get_by_id("f")
        assert (row.n, type(row.n), row.x, type(row.x)) == (7, int, 1.0, float)
        assert await db.aggregate(group_by="x", count=True, x__lt=2) == [{"x": 1.0, "count": 2}]
        with pytest.raises(sa_exc.StatementError, match="Not a boolean value"):
            await db.save(_Plain(id="h", flag="no"), skip_errors=False)
        assert await db.count(x__like="10%") == 2                   # 10.0 and 100.25
        # Past 64 bits, or not finite: no integer of SQLite's.
        for far in (1e20, Decimal("1e30"), float("inf"), Decimal("Infinity")):
            assert await db.count(n__lt=far) == await db.count(n__gt=-far) == 6
            assert await db.count(n=far) == 0
        assert await db.count(flag__between=(0.5, 2)) == 2
    finally:
        await db.close()


async def test_plain_numbers_in_a_text_column_are_numbers(text_columns):
    """They read as strings, and '10' came before '9'."""
    db = AsyncDB(text_columns, "t", _Plain)
    try:
        await db.save(_Plain(id="f", n=20, x=20.5), skip_errors=False)
        rows = {r.id: (r.n, r.x) for r in await db.find()}
        assert rows == {"a": (9, 9.5), "b": (10, 10.0), "c": (100, 100.25), "d": (5, 5.0),
                        "e": (None, None), "f": (20, 20.5)}
        assert {type(n) for n, _ in rows.values()} == {int, type(None)}
        assert {type(x) for _, x in rows.values()} == {float, type(None)}
        assert [r.id for r in await db.find(n__gt=9, order_by="n")] == ["b", "f", "c"]
        assert [r.id for r in await db.find(x__lt=10, order_by="-x")] == ["a", "d"]
        assert [r.id for r in await db.find(n=10)] == ["b"]
    finally:
        await db.close()


# ─── what the review of docs/db.md found ─────────────────────────────────

@dataclass
class _Call(IdModel):
    n: int = 0
    conn: str | None = None


@pytest.fixture
async def calls(tmp_path):
    """A table with a column named as a parameter."""
    async with AsyncDB(tmp_path / "calls.db", "calls", _Call) as d:
        await d.save_batch([_Call("1", 1, "x"), _Call("2", 1), _Call("3", 2)])
        yield d


async def test_none_for_a_column_named_conn_is_a_filter(calls):
    """It was dropped: `delete_many(conn=None, n=1)` deleted every row with n=1."""
    assert await calls.update_many({"n": 9}, conn=None, id="1") == 0
    assert await calls.update_many({"n": 9}, conn=None) == 2
    assert await calls.delete_many(conn=None, n=9) == 2
    assert await calls.fetch_all() == [_Call("1", 1, "x")]


async def test_none_for_a_column_named_conn_is_a_value(calls):
    """`update_fields` gave False, and changed nothing."""
    assert await calls.update_fields("1", conn=None)
    assert await calls.update_fields("2", conn="y")
    assert await calls.update_fields("2", n=calls.col("n") + 1)
    async with calls.transaction() as conn:
        assert await calls.update_fields("3", n=calls.col("n") + 1, conn=conn)
        assert await calls.update_many({"conn": "z"}, id="3", conn=conn) == 1
    assert await calls.find(order_by="id") == [_Call("1", 1), _Call("2", 2, "y"), _Call("3", 3, "z")]


async def test_no_connection_given_by_hand(db):
    """`conn=None` of a table with no such column: written on its own, as before."""
    await db.save(_Row("1"))
    assert await db.update_fields("1", n=1, conn=None)
    assert await db.update_fields("1", n=db.col("n") + 1, conn=None)
    assert await db.update_many({"name": "a"}, n=2, conn=None) == 1
    assert await db.delete_many(name="a", conn=None) == 1


@dataclass
class _When(IdModel):
    at: datetime | None = None
    clock: dtime | None = None


@pytest.mark.parametrize("wrong", [
    {"clock": datetime(2026, 1, 1, 10)}, {"clock": date(2026, 1, 1)}, {"clock": "10:00"},
    {"at": dtime(10)}, {"at": dtime(10, tzinfo=UTC)}, {"at": date(2026, 1, 1)}])
@pytest.mark.parametrize("alias", [False, True])
async def test_a_time_and_a_datetime_do_not_take_each_other(tmp_path, wrong, alias):
    """A datetime in a `time` was saved, having `isoformat()`, and a time without a zone in a
    `datetime`: every read of the table raised ValueError from then on."""
    cls = _When
    if alias:
        cls = make_dataclass("Aliased", [("at", typing.NewType("At", datetime), None),
                                         ("clock", typing.NewType("Clock", dtime), None)], bases=(IdModel,))
    async with AsyncDB(tmp_path / "a.db", "t", cls) as db:
        await db.save(cls("1"))
        for write in (db.save(cls("2", **wrong), skip_errors=False), db.save_batch([cls("2", **wrong)]),
                      db.update_fields("1", **wrong), db.update_many(wrong, id="1")):
            with pytest.raises(sa_exc.StatementError):
                await write
        assert await db.fetch_all() == [cls("1")]


@pytest.mark.parametrize("wrong", [
    {"clock__lt": datetime(2026, 1, 1)}, {"clock": datetime(2026, 1, 1)}, {"clock__gte": date(2026, 1, 1)},
    {"clock__in": [datetime(2026, 1, 1)]}, {"at__gt": dtime(10)}, {"at": dtime(10)}])
async def test_nor_do_they_in_a_filter(tmp_path, wrong):
    """They were compared as text: `delete_many(clock__lt=datetime(2026, 1, 1))` deleted what
    was before 20:00."""
    async with AsyncDB(tmp_path / "a.db", "t", _When) as db:
        rows = [_When("1", datetime(2026, 1, 1, tzinfo=UTC), dtime(9)), _When("2", None, dtime(21))]
        await db.save_batch(rows)
        for call in (db.find(**wrong), db.count(**wrong), db.exists(**wrong),
                     db.update_many({"clock": dtime(1)}, **wrong), db.delete_many(**wrong)):
            with pytest.raises(sa_exc.StatementError):
                await call
        assert await db.find(order_by="id") == rows


async def test_a_row_with_a_datetime_in_a_time_is_put_right_by_its_id(tmp_path):
    async with AsyncDB(tmp_path / "a.db", "t", _When) as db:
        await db.save_batch([_When("1"), _When("2")])
        async with db.transaction() as conn:
            await conn.execute(text("UPDATE t SET clock = '2026-01-01T10:00:00'"))
        with pytest.raises(ValueError, match="2026-01-01T10:00:00"):
            await db.fetch_all()
        assert await db.update_fields("1", clock=dtime(10)) and await db.delete("2")
        assert await db.fetch_all() == [_When("1", clock=dtime(10))]


@dataclass
class _Contact(IdModel):
    email: str | None = field(default=None, metadata={"unique": True})
    phone: str | None = field(default=None, metadata={"unique": True})
    room: str | None = None
    place: int | None = None

    __unique_together__ = [("room", "place")]


@dataclass
class _TwoKeys:
    a: str = field(metadata={"primary_key": True})
    b: str = field(metadata={"primary_key": True})
    n: int = 0


@pytest.mark.parametrize("target", [
    ("email", "phone"), ("id", "email"), ("email", "email"), ("room", "place", "room"), (), "room"])
async def test_columns_that_are_not_unique_together_are_no_on_conflict(tmp_path, target):
    """Two columns each unique by itself passed, and SQLite refused them: `save` gave
    False, as if the row were wrong."""
    async with AsyncDB(tmp_path / "a.db", "t", _Contact) as db:
        for write in (db.save(_Contact("1"), on_conflict=target),
                      db.save_batch([_Contact("1")], on_conflict=target),
                      db.save_each([_Contact("1")], on_conflict=target)):
            with pytest.raises(ValueError, match="on_conflict="):
                await write


async def test_on_conflict_takes_what_is_unique(tmp_path):
    async with AsyncDB(tmp_path / "a.db", "t", _Contact) as db:
        await db.save(_Contact("1", "e", "p", "r", 1))
        for target in ("email", ("phone",), ["id"], ("room", "place"), ["place", "room"]):
            assert await db.save(_Contact("1", "e", "p", "r", 1), on_conflict=target), target
        assert await db.count() == 1
    async with AsyncDB(tmp_path / "a.db", "two", _TwoKeys) as db:
        for n, target in enumerate([("a", "b"), ["b", "a"]]):
            assert await db.save(_TwoKeys("x", "y", n), on_conflict=target)
        assert await db.fetch_all() == [_TwoKeys("x", "y", 1)]
        for half in ("a", ("b",)):
            with pytest.raises(ValueError, match="on_conflict="):
                await db.save(_TwoKeys("x", "z"), on_conflict=half)


async def test_what_is_read_whole_leaves_the_loop(tmp_path):
    """None is in any number of rows of a unique column: `find(email=None)` made 100,000
    objects on the loop. And the second column of a primary key has no index of its own."""
    async with AsyncDB(tmp_path / "a.db", "t", _Contact) as db:
        assert db._bounded({"email": "a"}, None) and db._bounded({"email__in": ["a", None]}, None)
        assert db._bounded({"email": None, "id": "1"}, None) and db._bounded({"email": None}, 10)
        for filters in ({"email": None}, {"email__eq": None}, {"email": None, "place": 1}):
            assert not db._bounded(filters, None), filters
        assert not db._bounded({"email": None, "place": 1}, 10)
    async with AsyncDB(tmp_path / "a.db", "two", _TwoKeys) as db:
        assert db._bounded({"a": "x"}, 10) and db._bounded({}, 10, "a")
        assert not db._bounded({"b": "x"}, 10) and not db._bounded({}, 10, "b")


async def test_update_fields_always_sets_updated_at(tmp_path):
    """With an expression among the values it kept the one given."""
    old = datetime(2000, 1, 1, tzinfo=UTC)
    Row = make_dataclass("Row", [("n", int, 0)], bases=(BaseModel,))
    async with AsyncDB(tmp_path / "a.db", "t", Row) as db:
        await db.save(Row(id="1", created_at=old, updated_at=old))
        for given in (old, db.col("created_at")):
            for n in (5, db.col("n") + 1):
                async with db.transaction() as conn:
                    await conn.execute(text("UPDATE t SET updated_at = created_at"))
                start = utcnow()
                assert await db.update_fields("1", n=n, updated_at=given)
                assert (await db.get_by_id("1")).updated_at >= start, (given, n)
        assert await db.update_many({"n": db.col("n") + 1, "updated_at": old}, id="1")
        assert await db.fetch_all() == [Row("1", old, old, 7)]


@pytest.mark.parametrize("sql", [
    ";COMMIT", " ; ;\n END", ";/* a */;-- b\n ; ROLLBACK", "/* COMMIT */;COMMIT", "; rollback transaction",
    "\ufeffCOMMIT", " \ufeffEND", ";\ufeffROLLBACK", "\ufeff;COMMIT", "ROLLBACK -- TO s", "ROLLBACK /* TO s */",
    "ROLLBACK TRANSACTION TO$", "ROLLBACK TRANSACTION TO\ufeff", "ROLLBACK TRANSACTION \xa0TO"])
async def test_nothing_hides_the_end_of_a_block(db, sql):
    """SQLite skips empty statements and U+FEFF in front; and `TRANSACTION` takes a name,
    `TO$` say. The row was in the file, and the block raised that it had been rolled back."""
    with pytest.raises(sa_exc.InvalidRequestError, match="conn.commit"):
        async with db.transaction() as conn:
            await db.save(_Row("1"), conn=conn)
            await conn.execute(text(sql))
    assert await db.count() == 0


TO_A_SAVEPOINT = [
    "ROLLBACK TO s", ";ROLLBACK TO s", " /* a */ ROLLBACK TRANSACTION TO s", "ROLLBACK /* c */ TO s",
    "ROLLBACK/**/TO s", "ROLLBACK -- c\n TO SAVEPOINT s", "rollback/**/transaction -- c\n \ufeffto s"]


@pytest.mark.parametrize("sql", TO_A_SAVEPOINT)
async def test_a_rollback_to_a_savepoint_goes_through(db, sql):
    """With a comment inside it was taken for a ROLLBACK."""
    async with db.transaction() as conn:
        await db.save(_Row("1"), conn=conn)
        await conn.execute(text("SAVEPOINT s"))
        await db.save(_Row("2"), conn=conn)
        await conn.execute(text(sql))
    assert await db.fetch_all() == [_Row("1")]


async def test_sql_with_the_indentation_of_the_code(db):
    """Each space in front of a statement doubled the time to look at it: with 26 of them the
    loop stood still for 3.6 s. Looked at after each, or the last ones would never end."""
    async with db.transaction() as conn:
        for before in (*[" " * n for n in range(18, 28)], ("\n" + " " * 20) * 3, "-- a\n" * 100,
                       "/* a */ " * 100, "\ufeff; " * 1000):
            start = time.thread_time()
            assert (await conn.execute(text(before + "SELECT 1"))).scalar_one() == 1
            assert time.thread_time() - start < 0.2, before


@pytest.mark.parametrize("sql, refused", [
    ("; COMMIT", "may not run COMMIT"), ("/* a */ rollback", "may not run ROLLBACK"),
    ("\ufeffBEGIN", "may not run BEGIN"), (" " * 26 + "UPDATE rows SET n = 1", None),
    ("SAVEPOINT s; UPDATE rows SET n = 1; SAVEPOINT s; UPDATE rows SET n = 2; ROLLBACK /* c */ TO s", None)])
async def test_the_same_in_a_migration(tmp_path, sql, refused):
    async with AsyncDB(tmp_path / "a.db", "rows", _Row) as db:
        await db.save(_Row("1"))
    (tmp_path / "migrations").mkdir()
    (tmp_path / "migrations" / "001_x.py").write_text(
        "from sqlalchemy import text\nversion = 1\ndescription = 'x'\n"
        f"async def upgrade(conn):\n    for sql in {[sql] if refused else sql.split('; ')!r}:\n"
        f"        await conn.execute(text(sql))\n")
    async with AsyncDB(tmp_path / "a.db", "rows", _Row) as db:
        start = time.process_time()             # it runs in a thread
        if refused:
            with pytest.raises(RuntimeError, match=refused):
                await db.count()
        else:
            assert await db.fetch_all() == [_Row("1", n=1)]
        assert time.process_time() - start < 2
