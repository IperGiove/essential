"""Several event loops of one process on a file: each writes on a connection of its own."""
import asyncio
import contextlib
import errno
import functools
import gc
import os
import sqlite3
import sys
import threading
import time

import pytest
import sqlalchemy.exc as sa_exc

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


async def _save_and_close(db, name):
    await db.save(TestItem(name=name, value=0), skip_errors=False)
    await db.close()


def _saved_by_a_child(db):
    """What a child forked now says of a save: "saved", or the error."""
    ours, childs = os.pipe()
    pid = os.fork()
    if pid == 0:
        try:
            asyncio.run(_save_and_close(db, "child"))
            os.write(childs, b"saved")
        except BaseException as e:
            os.write(childs, type(e).__name__.encode())
        finally:
            os._exit(0)
    os.waitpid(pid, 0)
    os.close(childs)
    with open(ours) as answer:
        return answer.read()


class _InAThread:
    """An event loop that runs in a thread of its own."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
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
        await _until(lambda: not lock.turn.held)        # two steps later, if in a thread
        async with lock:                # as after waiting for it
            assert lock.turn.take()
        for k in range(5):
            await db.save(TestItem(name=str(k)), skip_errors=False)
            assert lock.turn.held
        monkeypatch.setattr(db_cli, "_TURN_SECONDS", 0.0)
        await db.save(TestItem(name="too long"), skip_errors=False)
        await _until(lambda: not lock.turn.held)


# ─── a file closed while other loops use it ──────────────────────────────


@pytest.fixture
def overlaps(monkeypatch):
    """Where a thread let go of the connections of a loop that was using them. Both take
    their time, or it would be seen once in thousands."""
    found, using = [], set()

    def _spy(owner, name, before=lambda *args: None, after=lambda *args: None):
        real = getattr(owner, name)

        def _call(*args, **kwargs):
            before(*args)
            try:
                return real(*args, **kwargs)
            finally:
                after(*args)
        monkeypatch.setattr(owner, name, _call)

    def _use(*what):
        using.add(what)
        time.sleep(0.001)

    def _closing(*what):
        if threading.current_thread().name.startswith("asyncio_"):      # not its loop's
            for _ in range(2):
                if what in using:
                    found.append(what)
                time.sleep(0.003)

    def _here():
        return reading[0].here().lock

    _spy(db_cli, "_inline_write", lambda *_: _use(_here(), "writer"),
         lambda *_: using.discard((_here(), "writer")))
    _spy(db_cli, "_begin_immediate", lambda lock, *_: _use(lock, "writer"))
    _spy(db_cli._WriteLock, "release", lambda lock: using.discard((lock, "writer")))
    _spy(db_cli._WriteLock, "_let_go", lambda lock: _closing(lock, "writer"))
    _spy(db_cli._InLoop, "drop_read_conn", lambda here: _closing(here.lock, "reader"))
    _spy(db_cli._FastRead, "rows", lambda *_: _use(_here(), "reader"),
         lambda *_: using.discard((_here(), "reader")))
    reading = [None]                    # the file of the test
    return reading, found


@pytest.mark.parametrize("stopped", [False, True], ids=["running", "stopped"])
@pytest.mark.parametrize("how", ["save", "block", "get"])
def test_a_connection_is_not_closed_under_the_loop_that_uses_it(
    temp_db, overlaps, how, stopped,
):
    """The process crashed, or a transaction was committed in part: the loop had been
    seen idle, and began again as its connection was being closed."""
    db = AsyncDB(temp_db, "items", TestItem)
    first = TestItem(name="first", value=0)
    reading, found = overlaps
    reading[0] = db._file
    asyncio.run(db.save(first, skip_errors=False))
    told, over = [], threading.Event()

    async def _once(k):
        if how == "get":
            assert (await db.get_by_id(first.id)).name == "first"
        elif how == "save":
            assert await db.save(TestItem(name=f"{k}", value=k), skip_errors=False)
            told.append(f"{k}")
        else:
            async with db.transaction() as conn:
                for i in range(5):
                    await db.save(TestItem(name=f"{k}.{i}", value=i), conn=conn)
                    await asyncio.sleep(0)
            told.extend(f"{k}.{i}" for i in range(5))

    async def _many():
        k = 0
        while not over.is_set():
            await _once(k)
            await asyncio.sleep(0)
            k += 1

    def _worker():
        loop = asyncio.new_event_loop()
        if stopped:
            k = 0
            while not over.is_set():
                loop.run_until_complete(_once(k))
                time.sleep(0.003)
                k += 1
        else:
            loop.run_until_complete(_many())
        loop.close()

    failed = []

    def _watched():
        try:
            _worker()
        except BaseException as e:
            failed.append(e)
    worker = threading.Thread(target=_watched)
    worker.start()
    longest = 0.0
    for _ in range(25):
        time.sleep(0.005)
        t0 = time.monotonic()
        asyncio.run(db.close())
        longest = max(longest, time.monotonic() - t0)
    over.set()
    worker.join(30)
    assert not found and not failed and longest < 5
    asyncio.run(db.close())
    assert _names(temp_db) == {"first", *told}


def test_close_does_not_wait_for_a_loop_with_nothing_under_way(temp_db):
    """Busy with something else, it could not answer: 30 s."""
    db = AsyncDB(temp_db, "items", TestItem)
    saved, go = threading.Event(), threading.Event()

    async def _other():
        await db.save(TestItem(name="a", value=0), skip_errors=False)
        saved.set()
        go.wait(20)                     # synchronous code

    thread = threading.Thread(target=lambda: asyncio.run(_other()))
    thread.start()
    saved.wait(10)
    t0 = time.monotonic()
    asyncio.run(db.close())
    assert time.monotonic() - t0 < 5
    go.set()
    thread.join()


def test_a_loop_that_opens_another_file_meanwhile_leaves_nothing_of_this_one(
    temp_db, tmp_path, monkeypatch,
):
    """It forgot what it kept of the file being closed, open: 30 s, and a descriptor."""
    db, another = (AsyncDB(path, "items", TestItem) for path in (temp_db, tmp_path / "b.db"))
    saved, closing, opened = threading.Event(), threading.Event(), threading.Event()
    real = db_cli._File.let_go_in_other_loops

    def _let_go(file, *args):
        if file is db._file:
            closing.set()
            opened.wait(10)
        real(file, *args)
    monkeypatch.setattr(db_cli._File, "let_go_in_other_loops", _let_go)

    async def _other():
        await db.save(TestItem(name="a", value=0), skip_errors=False)
        await db.find(limit=1)
        saved.set()
        await asyncio.to_thread(closing.wait, 10)
        await another.save(TestItem(name="b", value=0), skip_errors=False)
        opened.set()
        await asyncio.to_thread(closed.wait, 60)
        await another.close()

    closed = threading.Event()
    thread = threading.Thread(target=lambda: asyncio.run(_other()))
    thread.start()
    saved.wait(10)
    t0 = time.monotonic()
    asyncio.run(db.close())
    took, left = time.monotonic() - t0, _open_files(temp_db)
    closed.set()
    thread.join()
    assert took < 5 and not left


def test_close_does_not_wait_for_a_checkpoint_whose_loop_has_stopped(temp_db, monkeypatch):
    """Its task gives the lock back when the loop runs again, which may be never: 30 s.
    Nor does it leave the connection open: a child forked then lost what it saved."""
    db = AsyncDB(temp_db, "items", TestItem)
    loop = asyncio.new_event_loop()
    begun, go, ended = (threading.Event() for _ in range(3))
    real = db_cli._checkpoint_and_end

    def _slow(*args):
        begun.set()
        go.wait(10)
        try:
            return real(*args)
        finally:
            ended.set()
    monkeypatch.setattr(db_cli, "_checkpoint_and_end", _slow)

    async def _save():
        await db.save(TestItem(name="a", value=0), skip_errors=False)
        with monkeypatch.context() as short:
            short.setattr(db_cli, "_CHECKPOINT_FRAMES", 1)
            started.append(asyncio.ensure_future(db_cli._run_checkpoint(db._file)))
            await asyncio.to_thread(begun.wait, 10)
    started = []
    loop.run_until_complete(_save())
    go.set()
    assert ended.wait(10)
    assert not started[0].done()
    t0 = time.monotonic()
    asyncio.run(db.close())
    assert time.monotonic() - t0 < 5
    assert not _open_files(temp_db)
    # The loop goes on, and lets go of the file as it was.
    assert loop.run_until_complete(db.save(TestItem(name="next", value=0), skip_errors=False))
    loop.run_until_complete(db.close())
    assert not _open_files(temp_db)
    loop.close()
    assert _names(temp_db) == {"a", "next"}


@pytest.mark.filterwarnings("ignore::DeprecationWarning")       # a fork, with threads
@linux
def test_a_child_refuses_a_file_that_close_could_not_close(temp_db, monkeypatch):
    """A loop stopped inside a transaction: `close()` gives up on it with a warning, and
    the child, that saw a file closed, lost rows it had been told were saved."""
    monkeypatch.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 0.3)
    db = AsyncDB(temp_db, "items", TestItem)
    loop = asyncio.new_event_loop()

    async def _stop_halfway():
        kept.append(asyncio.ensure_future(_write()))
        await begun.wait()

    async def _write():
        async with db.transaction() as conn:
            await db.save(TestItem(name="late", value=0), conn=conn)
            begun.set()
            await go.wait()
    kept, begun, go = [], asyncio.Event(), asyncio.Event()
    loop.run_until_complete(_stop_halfway())
    asyncio.run(db.close())
    assert _open_files(temp_db)
    assert _saved_by_a_child(db) == "RuntimeError"
    go.set()
    loop.run_until_complete(asyncio.gather(*kept))
    loop.run_until_complete(db.close())
    loop.close()
    assert not _open_files(temp_db)
    assert _names(temp_db) == {"late"}


@pytest.mark.filterwarnings("ignore::DeprecationWarning")       # a fork, with threads
@linux
def test_a_child_refuses_a_file_that_a_read_still_has_open(temp_db):
    """`close()` waits for the writes, not for the reads. The child of a program that had
    given up a `find()` was told of 1500 saves, and 310 were in the file."""
    db = AsyncDB(temp_db, "items", TestItem)
    going, go, over = threading.Event(), threading.Event(), threading.Event()

    async def _give_up_a_read():
        await db.save(TestItem(name="a", value=0), skip_errors=False)
        reads.append(asyncio.ensure_future(asyncio.to_thread(_read)))
        await asyncio.to_thread(going.wait, 10)
        await db.close()

    def _read():
        with db._reader.connect() as conn:
            conn.exec_driver_sql("SELECT * FROM items").fetchall()
            going.set()
            go.wait(10)
        over.set()
    reads = []
    loop = asyncio.new_event_loop()
    loop.run_until_complete(_give_up_a_read())
    assert _open_files(temp_db)
    assert _saved_by_a_child(db) == "RuntimeError"
    go.set()
    assert over.wait(10)
    assert not _open_files(temp_db)
    assert _saved_by_a_child(db) == "saved"
    loop.run_until_complete(asyncio.wait(reads))
    loop.close()
    assert _names(temp_db) == {"a", "child"}


@linux
def test_a_child_refuses_a_file_the_program_has_open_with_sqlite3(temp_db, tmp_path):
    """By any of its names, and no other file: one made anew in its place is another."""
    db = AsyncDB(temp_db, "items", TestItem)
    asyncio.run(_save_and_close(db, "a"))
    link = tmp_path / "link.db"
    link.symlink_to(temp_db)
    with contextlib.closing(sqlite3.connect(link)) as conn:
        conn.execute("SELECT * FROM items").fetchall()
        assert _saved_by_a_child(db) == "RuntimeError"
        assert _saved_by_a_child(AsyncDB(tmp_path / "other.db", "items", TestItem)) == "saved"
        os.unlink(temp_db)
        assert _saved_by_a_child(db) == "saved"


@pytest.mark.parametrize("what", ["a checkpoint", "a save"])
@pytest.mark.parametrize("in_line", [True, False])
@pytest.mark.filterwarnings("ignore::DeprecationWarning")       # a fork, with threads
@linux
def test_close_does_not_wait_for_a_loop_that_stopped_as_it_waited_for_its_turn(
        temp_db, what, in_line):
    """30 s, for a program that had nothing under way: the checkpoint was esuls's own. And
    a child was then refused the file."""
    db = AsyncDB(temp_db, "items", TestItem)
    loop, other = asyncio.new_event_loop(), _InAThread()
    loop.run_until_complete(db.save(TestItem(name="a", value=0), skip_errors=False))
    if in_line:                         # else it still has the turn, and waits for the file
        loop.run_until_complete(asyncio.sleep(0.01))

    async def _hold():
        async with db.transaction():
            held.set()
            await asyncio.to_thread(go.wait, 10)

    async def _stop_as_it_waits():
        if what == "a save":
            work = db.save(TestItem(name="late", value=0), skip_errors=False)
        else:
            work = db_cli._run_checkpoint(db._file)
        kept.append(asyncio.ensure_future(work))
        await _until(db._file.here().lock.locked)
        await asyncio.sleep(0.05)
        assert (db._file.here().lock.turn.place is not None) == in_line
    held, go, kept = threading.Event(), threading.Event(), []
    block = other.start(_hold())
    assert held.wait(10)
    loop.run_until_complete(_stop_as_it_waits())
    go.set()
    block.result(10)
    t0 = time.monotonic()
    other.run(db.close())
    assert time.monotonic() - t0 < 5
    assert _saved_by_a_child(db) == "saved"
    # The loop goes on: what it waited to write is written, on the file opened anew.
    loop.run_until_complete(asyncio.gather(*kept))
    assert loop.run_until_complete(db.save(TestItem(name="next", value=0), skip_errors=False))
    loop.run_until_complete(db.close())
    other.stop()
    loop.close()
    assert not _open_files(temp_db)
    late = {"late"} if what == "a save" else set()
    assert _names(temp_db) == {"a", "child", "next"} | late


@linux
def test_a_write_waits_on_however_often_the_file_is_closed_meanwhile(temp_db):
    """By another loop, each time its own has stopped: after the third it was told "Cannot
    operate on a closed database"."""
    db = AsyncDB(temp_db, "items", TestItem)
    loop = asyncio.new_event_loop()
    loop.run_until_complete(db.save(TestItem(name="a", value=0), skip_errors=False))
    with contextlib.closing(sqlite3.connect(temp_db, isolation_level=None)) as another:
        another.execute("BEGIN IMMEDIATE")
        late = loop.create_task(db.save(TestItem(name="late", value=0), skip_errors=False))
        for _ in range(4):
            loop.run_until_complete(asyncio.sleep(0.15))
            assert not late.done()
            asyncio.run(db.close())
    assert loop.run_until_complete(late)
    loop.run_until_complete(db.close())
    loop.close()
    assert _names(temp_db) == {"a", "late"}


async def test_a_ctrl_c_as_a_thread_starts_waits_for_its_work(monkeypatch):
    """The checkpoint's went on, on a connection that its task had given back."""
    real, over = db_cli._OwnThread.start, []

    def _start(thread):
        real(thread)
        raise KeyboardInterrupt
    monkeypatch.setattr(db_cli._OwnThread, "start", _start)

    def _work():
        time.sleep(0.05)
        over.append(True)
    began = 0
    for _ in range(5):
        with pytest.raises(KeyboardInterrupt):
            db_cli._in_own_thread(_work)
        began = len(over)
        await asyncio.sleep(0.1)
        assert len(over) == began       # or it never begins


async def test_a_mutex_replaced_while_another_loop_lets_go(temp_db, monkeypatch):
    """`close()` failed at the end of it, and did all of it again on the event loop."""
    async with AsyncDB(temp_db, "items", TestItem) as db:
        await db.save(TestItem(name="a", value=0), skip_errors=False)
        here = db._file.here()

        def _replaced(there):
            there.lock.mutex = threading.RLock()
        monkeypatch.setattr(db_cli._InLoop, "drop_read_conn_if_shut", _replaced)
        assert here.close_if_shut()


def test_a_ctrl_c_that_leaves_the_mutex_held_blocks_nobody(temp_db, monkeypatch):
    """Python may raise it between taking a lock and the `with` that gives it back."""
    db = AsyncDB(temp_db, "items", TestItem)
    loop = asyncio.new_event_loop()
    loop.run_until_complete(db.save(TestItem(name="a", value=0), skip_errors=False))
    db_cli._loops[loop].files[db._file].lock.mutex.acquire()
    monkeypatch.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 1)
    done = []

    def _elsewhere():
        asyncio.run(db.close())
        done.append("closed")
        loop.close()
        done.append(asyncio.run(db.save(TestItem(name="b", value=0), skip_errors=False)))
        asyncio.run(db.close())
        done.append(_open_files(temp_db))
    thread = threading.Thread(target=_elsewhere, daemon=True)
    thread.start()
    thread.join(20)
    assert done == ["closed", True, []]


def test_a_read_as_the_file_is_closed_leaves_no_connection(temp_db, monkeypatch):
    """Opened after `close()` had seen to its loop, no later `close()` knew of it."""
    db = AsyncDB(temp_db, "items", TestItem)
    item = TestItem(name="a", value=0)
    asyncio.run(db.save(item, skip_errors=False))
    here, closed, real = threading.Event(), threading.Event(), type(db)._on_hot

    def _late(self, *args):
        here.set()
        closed.wait(10)
        return real(self, *args)
    monkeypatch.setattr(type(db), "_on_hot", _late)
    other = _InAThread()
    read = other.start(db.get_by_id(item.id))
    assert here.wait(10)
    asyncio.run(db.close())
    closed.set()
    assert read.result(10).name == "a"
    end = time.monotonic() + 3          # a thread may still be looking at the dates
    while (left := _open_files(temp_db)) and time.monotonic() < end:
        time.sleep(0.01)
    other.stop()
    assert not left


async def test_a_loop_never_has_two_locks_for_a_file(temp_db, tmp_path):
    """What it kept of a file was forgotten between two tasks that make a table: the
    second had one lock and wrote under the other. Two transactions on one connection."""
    db, another = (AsyncDB(path, "items", TestItem) for path in (temp_db, tmp_path / "b.db"))
    here = db._file.here()
    await here.init_lock.acquire()          # somebody makes a table
    first_use = asyncio.create_task(db.save(TestItem(name="a", value=0), skip_errors=False))
    await _until(lambda: here.init_lock._waiters)
    await asyncio.to_thread(asyncio.run, _closed(temp_db))
    here.init_lock.release()                # `first_use` has it from the next step on
    another._file.here()                    # looks at what can be forgotten
    assert db._file.here() is here
    assert await asyncio.wait_for(first_use, 20)
    await db.close()
    await another.close()
    assert not _open_files(temp_db)


async def test_a_forgotten_lock_is_found_again_by_who_has_only_that(temp_db):
    """As a write between two attempts: the next writer made a lock of its own."""
    db = AsyncDB(temp_db, "items", TestItem)
    await db.count()
    lock = db._file.here().lock
    await db.close()
    gc.collect()
    assert db._file not in db_cli._this_loop().files
    assert db._file.here().lock is lock


async def _closed(path):
    """Opened and closed as the last user, whoever else has it."""
    async with AsyncDB(path, "items", TestItem) as db:
        await db.count()
        db._file.users.clear()


def test_close_sees_a_loop_that_is_closed_while_it_waits(temp_db):
    """In the middle of a block, which nobody will end: 30 s."""
    db = AsyncDB(temp_db, "items", TestItem)
    inside, go, kept = threading.Event(), threading.Event(), []

    async def _block():
        async with db.transaction() as conn:
            await db.save(TestItem(name="left", value=0), conn=conn)
            inside.set()
            await asyncio.sleep(3600)

    async def _main():
        kept.append(asyncio.create_task(_block()))
        while not go.is_set():
            await asyncio.sleep(0.001)

    def _other():
        loop = asyncio.new_event_loop()
        loop.run_until_complete(_main())
        time.sleep(0.2)
        loop.close()

    thread = threading.Thread(target=_other)
    thread.start()
    inside.wait(10)
    threading.Timer(0.05, go.set).start()
    t0 = time.monotonic()
    asyncio.run(db.close())
    assert time.monotonic() - t0 < 5
    thread.join()
    assert _names(temp_db) == set()
    kept.clear()


def _batch_that_stops(started, go, count=5000):
    """Rows whose saving stops in the middle, in the writer thread, until `go`."""
    class _Slow(str):
        def __conform__(self, _):       # asked by sqlite3 as it comes to this row
            started.set()
            go.wait(10)
            return str(self)
    rows = [TestItem(name=str(i), value=i) for i in range(count)]
    rows[count // 2].name = _Slow("slow")
    return rows


async def test_a_generator_closed_with_a_batch_at_work_undoes_the_block(temp_db):
    """Its loop goes on: half of the batch was in the file."""
    db = AsyncDB(temp_db, "items", TestItem)
    await db.count()
    started, go = threading.Event(), threading.Event()

    async def _progress():
        async with db.transaction() as conn:
            batch = asyncio.create_task(db.save_batch(_batch_that_stops(started, go), conn=conn))
            while not batch.done():
                yield
                await asyncio.sleep(0.001)
    steps = _progress()
    async for _ in steps:
        if started.is_set():
            break
    threading.Timer(0.1, go.set).start()
    await steps.aclose()                # as when a client goes away
    assert go.is_set()
    assert await db.save(TestItem(name="next", value=0), skip_errors=False)
    await db.close()
    assert _names(temp_db) == {"next"}


def test_a_block_left_with_a_batch_at_work_is_undone_after_it(temp_db, monkeypatch):
    """Its task was destroyed at once, and its clean-up rolled back under the thread: the
    rows after that were committed one by one, or the process crashed."""
    db = AsyncDB(temp_db, "items", TestItem)
    asyncio.run(db.count())
    started, go = threading.Event(), threading.Event()
    rows = _batch_that_stops(started, go)
    real, too_early = db_cli._Writer.close, []

    def _close(writer):
        too_early.append(started.is_set() and not go.is_set())
        real(writer)
    monkeypatch.setattr(db_cli._Writer, "close", _close)

    async def _block():
        async with db.transaction() as conn:
            child = asyncio.create_task(db.save_batch(rows, conn=conn))
            await asyncio.sleep(3600)
            await child

    async def _main():
        task = asyncio.create_task(_block())
        assert await asyncio.to_thread(started.wait, 10)
        del task

    loop = asyncio.new_event_loop()
    loop.run_until_complete(_main())
    loop.close()
    del loop

    too_early.clear()
    asyncio.run(db.find(limit=1))       # finds the loop closed
    for _ in range(3):
        gc.collect()
    threading.Timer(0.1, go.set).start()
    assert asyncio.run(db.save(TestItem(name="next", value=0), skip_errors=False))
    asyncio.run(db.close())
    assert too_early and not any(too_early)
    assert _names(temp_db) == {"next"}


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


def test_an_fsync_that_fails_as_the_file_is_closed_is_not_forgotten(durable, monkeypatch):
    """A reader kept the -wal from being emptied: the next write on it was confirmed."""
    path = durable.db_path
    begun, fail = threading.Event(), [True]
    real = db_cli._sync_fd

    def _sync(fd):
        if not fail:
            return real(fd)
        fail.clear()
        begun.set()
        time.sleep(0.3)
        raise OSError(errno.EIO, "Input/output error")
    monkeypatch.setattr(db_cli, "_sync_fd", _sync)
    other = _InAThread()
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM items").fetchone()
        write = other.start(durable.save(TestItem(name="hit"), skip_errors=False))
        assert begun.wait(10)
        asyncio.run(durable.close())
        with pytest.raises(sa_exc.OperationalError, match="fsync"):
            write.result(10)
        with pytest.raises(sa_exc.OperationalError, match="fsync"):
            asyncio.run(durable.save(TestItem(name="after"), skip_errors=False))
    other.stop()
    asyncio.run(durable.close())        # which empties it now
    assert asyncio.run(durable.save(TestItem(name="at last"), skip_errors=False))
