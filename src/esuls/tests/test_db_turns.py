"""Processes that write to one file take turns, asleep in the kernel meanwhile.

Two locks on the -wal (`_Turn`): one held by the process that is writing, one by
the next in line. What has to hold:

* waiting costs no CPU, and ends as soon as the turn is free;
* a process with writes to do for ever still lets the others in;
* it is only good manners: a turn that never comes, a process that dies, a loop
  that closes or gets stuck must not stop anybody's writes.

The "other process" is another descriptor of the -wal: these locks belong to the
open file, so it is kept out exactly as a second process would be.
"""
import asyncio
import contextlib
import fcntl
import os
import signal
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field

import pytest
import sqlalchemy.exc as sa_exc

import esuls.db_cli as db_cli
from esuls.db_cli import AsyncDB, IdModel

# By platform and not by `db_cli._TURNS`: on 64-bit Linux it must be on.
pytestmark = pytest.mark.skipif(
    sys.platform != "linux" or sys.maxsize < 2**32, reason="OFD locks: 64-bit Linux only",
)


@dataclass
class _Row(IdModel):
    name: str = field(default="", metadata={"unique": True})


@pytest.fixture(params=["NORMAL", "FULL"])
async def db(tmp_path, request):
    d = AsyncDB(tmp_path / "turns.db", "rows", _Row, synchronous=request.param)
    await d.save(_Row(name="first"), skip_errors=False)
    yield d
    await d.close()


class _Other:
    """Another process in the queue."""

    def __init__(self, path):
        self.fd = os.open(f"{path}-wal", os.O_RDWR)
        self.came_after = None

    def _lock(self, how, what):
        fcntl.fcntl(self.fd, how, what)

    def take_turn(self) -> bool:
        try:
            self._lock(db_cli._OFD_SETLK, db_cli._TAKE_TURN)
            return True
        except BlockingIOError:
            return False

    def free_turn(self):
        self._lock(db_cli._OFD_SETLK, db_cli._FREE_TURN)

    def someone_is_next(self) -> bool:
        try:
            self._lock(db_cli._OFD_SETLK, db_cli._TAKE_NEXT)
        except BlockingIOError:
            return True
        self._lock(db_cli._OFD_SETLK, db_cli._FREE_NEXT)
        return False

    def line_up(self) -> threading.Thread:
        """Queue as a writer would; `came_after` is how long the turn took."""
        self._lock(db_cli._OFD_SETLK, db_cli._TAKE_NEXT)
        t0 = time.perf_counter()

        def _wait():
            self._lock(db_cli._OFD_SETLKW, db_cli._TAKE_TURN)
            self.came_after = time.perf_counter() - t0
            self._lock(db_cli._OFD_SETLK, db_cli._FREE_NEXT)
            time.sleep(0.02)
            self.free_turn()

        thread = threading.Thread(target=_wait, daemon=True)
        thread.start()
        return thread


@pytest.fixture
def other(db):
    o = _Other(db.db_path)
    yield o
    os.close(o.fd)


async def _until(condition, seconds=3.0):
    end = time.perf_counter() + seconds
    while not condition():
        assert time.perf_counter() < end, "it never happened"
        await asyncio.sleep(0.005)


def _in_time(condition, seconds=5.0) -> bool:
    """Whether it comes to hold, with no loop to run meanwhile."""
    end = time.perf_counter() + seconds
    while not condition():
        if time.perf_counter() > end:
            return False
        time.sleep(0.005)
    return True


@contextlib.contextmanager
def _program(code, *args):
    """Another program. What it forks reads its stdin, and lives as long as that is open."""
    program = subprocess.Popen([sys.executable, "-W", "ignore", "-c", code, *args],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    try:
        yield program
    finally:
        program.kill()
        program.stdin.close()
        program.stdout.close()
        program.wait()


def _the_child_let_go(other, parent):
    """The parent has died in its turn. Its child, that was forked in it, closes its copies of
    the descriptors as it starts: perhaps after the parent has gone on, and ended."""
    parent.wait(30)
    assert _in_time(other.take_turn), "the child has kept the turn"
    assert parent.communicate(timeout=30)[0] == b"the child ends\n"     # and not before


def _lock(db):
    return db._file.here().lock


async def _lingered():
    """A turn outlives the last write by two steps of the loop."""
    for _ in range(3):
        await asyncio.sleep(0)


def _turn(db):
    return _lock(db).turn


# ─── waiting ─────────────────────────────────────────────────────────────

async def test_waiting_sleeps_and_ends_with_the_other_ones_turn(db, other, no_disk):
    holder = sqlite3.connect(db.db_path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")
    assert other.take_turn()
    write = asyncio.create_task(db.save(_Row(name="x"), skip_errors=False))
    await _until(other.someone_is_next)
    cpu = time.process_time()
    await asyncio.sleep(0.5)
    cpu = time.process_time() - cpu
    assert not write.done()
    assert cpu < 0.05, f"waiting 0.5 s took {cpu:.3f} s of CPU"
    holder.execute("COMMIT")
    holder.close()
    t0 = time.perf_counter()
    other.free_turn()
    assert await write
    assert time.perf_counter() - t0 < 0.2
    assert not other.someone_is_next(), "we write and still are the next in line"


async def test_reads_do_not_wait_for_a_turn(db, other):
    assert other.take_turn()
    assert await asyncio.wait_for(db.count(), 0.5) == 1
    assert len(await asyncio.wait_for(db.find(name="first", limit=1), 0.5)) == 1


# ─── giving way ──────────────────────────────────────────────────────────

async def _saves(db, i):                    # never gives the event loop back
    for j in range(20):
        await db.save(_Row(name=f"s{i}-{j}"), skip_errors=False)


async def _together(db, i):
    await asyncio.gather(*(
        db.save(_Row(name=f"g{i}-{j}"), skip_errors=False) for j in range(20)
    ))


async def _transactions(db, i):
    async def one(j):
        async with db.transaction() as conn:
            await db.save(_Row(name=f"t{i}-{j}"), conn=conn, skip_errors=False)
    await asyncio.gather(*(one(j) for j in range(20)))


async def _batches(db, i):
    await asyncio.gather(*(
        db.save_batch([_Row(name=f"b{i}-{j}-{k}") for k in range(5)]) for j in range(4)
    ))


_WRITES = [_saves, _together, _transactions, _batches]


@pytest.mark.parametrize("write", _WRITES)
async def test_a_process_that_never_stops_writing_lets_the_next_one_in(db, other, write):
    for i in range(5):
        await write(db, i)
    thread = other.line_up()
    for i in range(5, 2000):
        await write(db, i)
        if other.came_after is not None:
            break
    assert other.came_after is not None, "it never got its turn"
    thread.join()
    await write(db, 5000)                   # and after it, we go on


async def test_after_its_turn_a_process_goes_to_the_back_of_the_queue(db, other, monkeypatch):
    """Not "frees the file and hopes": someone is next, so it has to line up.

    (This one never takes the turn: after a while the queue moves on without
    it, see below; the first look at the queue is put off past the test.)"""
    monkeypatch.setattr(db_cli, "_TURN_LOOK", 5.0)
    monkeypatch.setattr(db_cli, "_TURN_PATIENCE", 5.0)
    other._lock(db_cli._OFD_SETLK, db_cli._TAKE_NEXT)

    async def _writes():
        for i in range(10_000):
            await db.save(_Row(name=f"x{i}"), skip_errors=False)

    writes = asyncio.create_task(_writes())
    try:
        await _until(lambda: _turn(db).line is not None or writes.done(), 2)
        assert not writes.done(), "it went on as if nobody were waiting"
    finally:
        other._lock(db_cli._OFD_SETLK, db_cli._FREE_NEXT)
        writes.cancel()
        await asyncio.gather(writes, return_exceptions=True)


async def test_tasks_that_always_have_a_write_ready_let_the_next_one_in(db, other):
    stop = False

    async def _work(k):
        i = 0
        while not stop:
            async with db.transaction() as conn:
                await db.save(_Row(name=f"{k}-{i}"), conn=conn, skip_errors=False)
                await asyncio.sleep(0)      # so that the other tasks queue up
            i += 1

    tasks = [asyncio.create_task(_work(k)) for k in range(6)]
    await asyncio.sleep(0.05)
    thread = other.line_up()
    try:
        await _until(lambda: other.came_after is not None)
    finally:
        stop = True
        await asyncio.gather(*tasks)
        thread.join()


async def _one_after_the_other(db, i):
    for j in range(20):
        async with db.transaction() as conn:
            await db.save(_Row(name=f"o{i}-{j}"), conn=conn, skip_errors=False)
        await asyncio.sleep(0)


@pytest.mark.parametrize("write", [_transactions, _one_after_the_other])
async def test_writes_ready_here_go_on_in_the_same_turn(db, monkeypatch, write):
    """Handing the file over after each transaction would cost more than writing."""
    monkeypatch.setattr(db_cli, "_TURN_SECONDS", 60.0)
    ends = 0
    real = db_cli._Turn.end

    def _end(self):
        nonlocal ends
        ends += self.held
        real(self)

    monkeypatch.setattr(db_cli._Turn, "end", _end)
    await write(db, 0)
    await _lingered()
    if write is _transactions or db_cli._synchronous_by_path[str(db.db_path)] == "NORMAL":
        assert 1 <= ends <= 3               # under FULL a lone task waits for the disk


@pytest.mark.parametrize("write", _WRITES)
async def test_the_turn_ends_with_the_last_write(db, other, write):
    await write(db, 0)
    await _lingered()
    assert not _turn(db).held
    assert other.take_turn(), "the turn outlived the writes"
    other.free_turn()


async def test_the_turn_ends_when_writes_fail_or_are_cancelled(db, other):
    with pytest.raises(sa_exc.IntegrityError):
        await db.save(_Row(name="first"), skip_errors=False)
    with contextlib.suppress(ZeroDivisionError):
        async with db.transaction():
            1 / 0
    await _lingered()
    assert other.take_turn()
    other.free_turn()

    inside = asyncio.Event()

    async def _long():
        async with db.transaction():
            inside.set()
            await asyncio.sleep(30)

    running = asyncio.create_task(_long())
    await inside.wait()
    assert not other.take_turn()
    queued = [asyncio.create_task(db.save_batch([_Row(name=f"q{i}")])) for i in range(3)]
    queued.append(asyncio.create_task(db.save(_Row(name="q"), skip_errors=False)))
    await asyncio.sleep(0.02)
    for task in (running, *queued):
        task.cancel()
    await asyncio.gather(running, *queued, return_exceptions=True)
    await _until(other.take_turn)
    other.free_turn()


async def test_the_turn_ends_when_whoever_it_was_kept_for_is_cancelled(db, monkeypatch):
    """Released with a writer waiting, so kept; and that writer never runs."""
    monkeypatch.setattr(db_cli, "_TURN_SECONDS", 60.0)
    lock = _lock(db)
    await db.count()

    async def _through_the_lock():
        return asyncio.create_task(lock.acquire())

    async def _through_the_queue():
        save = asyncio.create_task(db.save(_Row(name="never"), skip_errors=False))
        saves.append(save)
        for _ in range(10):
            await asyncio.sleep(0)
            for task in asyncio.all_tasks():
                if task.get_coro().__name__ == "_write_group":
                    return task
        raise AssertionError("the save never queued")

    saves: list = []
    for start in (_through_the_lock, _through_the_queue):
        await lock.acquire()
        assert lock.turn.take()
        waiter = await start()
        await asyncio.sleep(0)
        lock.release()
        assert lock.turn.held and not lock.locked()
        waiter.cancel()
        await asyncio.gather(waiter, *saves, return_exceptions=True)
        await _lingered()
        assert not lock.turn.held, start.__name__


# ─── only good manners ───────────────────────────────────────────────────

async def test_a_turn_that_never_comes_does_not_stop_the_writes(db, other, monkeypatch):
    """A process stopped (SIGSTOP, a debugger) between two writes of its turn.

    The first write waits for the turn as long as it is patient; once the file
    turns out free (it is next in line: 20 ms), it queues in the next generation, and the next writes do
    not wait for that turn again (the 0.23.1 audit, C2: an idle holder used to
    cost every write elsewhere 0.1 s)."""
    assert other.take_turn()
    t0 = time.perf_counter()
    assert await db.save(_Row(name="x"), skip_errors=False)
    assert 0.015 < time.perf_counter() - t0 < 2
    assert _turn(db).gen.number == 1, "it still queues behind the one that does not run"
    # Counted, not timed: under FULL 20 fsyncs of a busy disk take as long as the waits.
    waits, queue = [], db_cli._Turn.queue

    def _queue(turn, *args):
        waits.append(turn)
        return queue(turn, *args)
    monkeypatch.setattr(db_cli._Turn, "queue", _queue)
    for i in range(20):
        async with db.transaction() as conn:
            await db.save(_Row(name=f"y{i}"), conn=conn, skip_errors=False)
    assert not waits
    other.free_turn()
    # The place it gave up wakes, and lets go of the turn that came too late.
    await _until(other.take_turn)
    other.free_turn()


# ─── a process that does not run ─────────────────────────────────────────
#
# Stopped (SIGSTOP, Ctrl-Z, a paused container) it keeps whatever it holds in
# the queue. The others move on without it (the 0.27.0 audit, C10).

def _generation(n):
    return db_cli._generation(n)


class _Noise:
    """Somebody who does not take turns, holding the file 1 ms in every 3."""

    def __init__(self, db):
        self.conn = sqlite3.connect(db.db_path, isolation_level=None, check_same_thread=False)
        self.conn.execute("PRAGMA synchronous=OFF")    # 1 ms, not 1 ms and an fsync
        self.conn.execute("CREATE TABLE IF NOT EXISTS noise (n INTEGER)")
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        while not self.stop.is_set():
            with contextlib.suppress(sqlite3.OperationalError):
                self.conn.execute("BEGIN IMMEDIATE")
                self.conn.execute("INSERT INTO noise VALUES (1)")
                time.sleep(0.001)
                self.conn.execute("COMMIT")
            time.sleep(0.002)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.thread.join()
        self.conn.close()


async def test_a_next_in_line_that_does_not_run_is_left_behind(db, other, no_disk, monkeypatch):
    """It holds NEXT and never takes the free turn. Before, every write
    elsewhere that met another at BEGIN waited 0.1 s for that turn: here 10 s, and 5 are too many
    for one of these writes on the busiest machine."""
    monkeypatch.setattr(db_cli, "_TURN_PATIENCE", 10.0)
    looks, real = [], db_cli._Turn.look
    monkeypatch.setattr(db_cli._Turn, "look", lambda *args: looks.append(1) or real(*args))
    other._lock(db_cli._OFD_SETLK, db_cli._TAKE_NEXT)
    await asyncio.sleep(2 * db_cli._TURN_SECONDS)     # the fixture's turn is over
    async with asyncio.timeout(5):
        assert await db.save(_Row(name="x"), skip_errors=False)
    assert _turn(db).gen.number == 1
    assert len(looks) == 3 and db_cli._TURN_LOOK + sum(db_cli._TURN_RELOOKS) < 0.08
    took = []
    with _Noise(db):
        for i in range(60):
            t1 = time.perf_counter()
            async with asyncio.timeout(5), db.transaction() as conn:
                await db.save(_Row(name=f"y{i}"), conn=conn, skip_errors=False)
            took.append(time.perf_counter() - t1)
    assert statistics.median(took) < 0.08
    other._lock(db_cli._OFD_SETLK, db_cli._FREE_NEXT)


def _blocked_on(offset: int) -> bool:
    """Whether a request for that byte of a lock sleeps in the kernel."""
    with open("/proc/locks") as f:
        return any("->" in line and f" {offset} " in f"{line.rstrip()} " for line in f)


async def test_a_process_stopped_in_the_queue_holds_up_nobody_behind_it(db, other, no_disk):
    """Another process lined up for NEXT, then was stopped. Linux wakes the
    requests behind one through it, but takes the request of a stopped process
    out of the queue: only what it holds stays held. `_Turn` counts on that."""
    holder = sqlite3.connect(db.db_path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")           # so that it waits for its turn
    assert other.take_turn()
    other._lock(db_cli._OFD_SETLK, db_cli._TAKE_NEXT)
    next_at = _generation(0).next_at
    code = (
        "import fcntl, os, struct, time\n"
        f"fd = os.open({str(db.db_path) + '-wal'!r}, os.O_RDWR)\n"
        f"fcntl.fcntl(fd, 38, struct.pack('hhqqi4x', fcntl.F_WRLCK, 0, {next_at}, 1, 0))\n"
        "time.sleep(60)\n"
    )
    stopped = subprocess.Popen([sys.executable, "-c", code])
    write = None
    try:
        await _until(lambda: _blocked_on(next_at))
        os.kill(stopped.pid, signal.SIGSTOP)
        write = asyncio.create_task(db.save(_Row(name="x"), skip_errors=False))
        await _until(lambda: _turn(db).line is not None)
        await asyncio.sleep(0.05)               # its request sleeps after the stopped one
        other._lock(db_cli._OFD_SETLK, db_cli._FREE_NEXT)
        await _until(other.someone_is_next, 1.0)
        holder.execute("COMMIT")
        t0 = time.perf_counter()
        other.free_turn()
        assert await asyncio.wait_for(write, 5)
        assert time.perf_counter() - t0 < 0.08, "the turn did not come to it"
    finally:
        holder.close()
        stopped.kill()
        os.kill(stopped.pid, signal.SIGCONT)
        stopped.wait()
        if write is not None:
            write.cancel()
            await asyncio.gather(write, return_exceptions=True)


async def test_a_moment_between_two_turns_is_not_a_stuck_queue(db, other):
    """NEXT held and TURN free is also what a turn changing hands looks like."""
    assert other.take_turn()
    other._lock(db_cli._OFD_SETLK, db_cli._TAKE_NEXT)
    await asyncio.sleep(2 * db_cli._TURN_SECONDS)     # the fixture's turn is over
    turn = _turn(db)
    write = asyncio.create_task(db.save(_Row(name="x"), skip_errors=False))
    await _until(lambda: turn.line is not None)
    # From here on the loop does not run: these are the only looks.
    relooks = len(db_cli._TURN_RELOOKS)
    other.free_turn()
    assert [turn.look() for _ in range(relooks)] == [db_cli._WAIT] * relooks
    assert other.take_turn()                    # it was changing hands
    assert turn.look() is db_cli._WAIT
    other.free_turn()
    assert [turn.look() for _ in range(relooks)] == [db_cli._WAIT] * relooks
    assert turn.gen.number == 0
    assert turn.look() is db_cli._AGAIN and turn.gen.number == 1
    other._lock(db_cli._OFD_SETLK, db_cli._FREE_NEXT)
    assert await asyncio.wait_for(write, 5)


async def test_a_long_queue_is_not_a_stuck_turn(db, other):
    """The patience with the turn's holder starts when we are next, not when we
    lined up: it gives way to who is next, within `_TURN_SECONDS`."""
    holder = sqlite3.connect(db.db_path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")           # so that it waits for its turn
    assert other.take_turn()
    await asyncio.sleep(2 * db_cli._TURN_SECONDS)     # the fixture's turn is over
    turn = _turn(db)
    write = asyncio.create_task(db.save(_Row(name="x"), skip_errors=False))
    await _until(lambda: turn.place is not None and turn.place.has_next)
    place = turn.place
    place.born -= 60
    place.next_try -= 60
    place.next_since = time.monotonic()
    assert turn.look() is db_cli._WAIT, "in line for long, next for no time"
    place.next_since -= 60
    place.next_try -= 60
    assert turn.look() is db_cli._TRY_PAST
    holder.execute("COMMIT")
    holder.close()
    other.free_turn()
    assert await asyncio.wait_for(write, 5)


async def test_the_others_moved_on_and_it_follows(db, other, monkeypatch):
    """At the start of a turn, and when the file turns out locked during one."""
    gen1 = _generation(1)
    other._lock(db_cli._OFD_SETLK, gen1.take_turn)
    await asyncio.sleep(2 * db_cli._TURN_SECONDS)     # the fixture's turn is over
    write = asyncio.create_task(db.save(_Row(name="x"), skip_errors=False))
    await _until(lambda: _turn(db).gen.number == 1)
    other._lock(db_cli._OFD_SETLK, gen1.free_turn)
    assert await asyncio.wait_for(write, 5)

    # In its turn of generation 1, it finds the file locked by one in 2.
    monkeypatch.setattr(db_cli, "_TURN_SECONDS", 60.0)
    gen2 = _generation(2)
    lock = _lock(db)
    async with lock:
        assert lock.turn.take() and lock.turn.gen.number == 1
    holder = sqlite3.connect(db.db_path, isolation_level=None, check_same_thread=False)
    holder.execute("BEGIN IMMEDIATE")
    other._lock(db_cli._OFD_SETLK, gen2.take_turn)

    def _let_go():
        holder.execute("COMMIT")
        holder.close()
        other._lock(db_cli._OFD_SETLK, gen2.free_turn)

    timer = threading.Timer(0.15, _let_go)
    timer.start()
    try:
        assert await db.save(_Row(name="y"), skip_errors=False)
        assert _turn(db).gen.number == 2
    finally:
        timer.join()


def test_a_descriptor_collected_while_another_opens(tmp_path):
    """The garbage collector closes a `_Turn`'s in whatever thread it runs."""
    (tmp_path / "x.db-wal").touch()
    fd = db_cli._open_turn_fd(str(tmp_path / "x.db"))

    def _collected():
        with db_cli._turn_fds_guard:
            db_cli._close_turn_fd(fd)

    thread = threading.Thread(target=_collected, daemon=True)
    thread.start()
    thread.join(3)
    assert not thread.is_alive(), "it waits for itself"
    assert fd not in db_cli._turn_fds


def test_a_child_forked_in_a_turn_that_came_through_the_queue(tmp_path):
    """Such a turn is held by a descriptor of its own (`_Place`)."""
    path = tmp_path / "forkq.db"
    code = f"""
import asyncio, os, sys
from dataclasses import dataclass
from esuls.db_cli import AsyncDB, IdModel

@dataclass
class Row(IdModel):
    name: str = ""

async def main():
    db = AsyncDB({str(path)!r}, "rows", Row)
    await db.count()
    print("ready", flush=True)
    await asyncio.to_thread(sys.stdin.readline)
    async with db.transaction():
        if os.fork() == 0:
            os.read(0, 1)
            print("the child ends", flush=True)
            os._exit(0)
        turn = db._file.here().lock.turn
        print("up", turn.held and turn.holder != turn.fd, flush=True)
        os._exit(0)

asyncio.run(main())
"""
    async def _create():
        async with AsyncDB(path, "rows", _Row) as db:
            await db.count()

    asyncio.run(_create())
    keep = sqlite3.connect(path)
    keep.execute("SELECT COUNT(*) FROM rows").fetchone()
    other = _Other(path)
    holder = sqlite3.connect(path, isolation_level=None)
    try:
        with _program(code) as parent:
            assert parent.stdout.readline() == b"ready\n"
            assert _in_time(other.take_turn)        # it had it for its `count()`
            holder.execute("BEGIN IMMEDIATE")       # or it writes without its turn
            parent.stdin.write(b"go\n")
            parent.stdin.flush()
            assert _in_time(other.someone_is_next, 30)
            other.free_turn()
            time.sleep(0.05)
            holder.execute("COMMIT")
            assert parent.stdout.readline() == b"up True\n"         # on the place's descriptor
            _the_child_let_go(other, parent)
    finally:
        os.close(other.fd)
        holder.close()
        keep.close()


async def test_giving_up_hands_the_place_on(db, other, monkeypatch):
    """The wait's deadline, and a caller cancelled in the queue."""
    monkeypatch.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 0.3)
    holder = sqlite3.connect(db.db_path, isolation_level=None)
    try:
        assert other.take_turn()
        holder.execute("BEGIN IMMEDIATE")
        t0 = time.perf_counter()
        with pytest.raises(sa_exc.OperationalError, match="locked"):
            await db.save(_Row(name="late"), skip_errors=False)
        assert 0.25 < time.perf_counter() - t0 < 1.5
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(db.save_batch([_Row(name="cancelled")]), 0.1)
    finally:
        holder.close()
    other.free_turn()
    await _until(lambda: _turn(db).line is None)
    assert other.take_turn()
    other.free_turn()
    assert await db.save(_Row(name="next"), skip_errors=False)
    assert {r.name for r in await db.find()} == {"first", "next"}


async def test_a_stuck_loop_passes_its_turn_on(db, other):
    assert other.take_turn()
    write = asyncio.create_task(db.save(_Row(name="x"), skip_errors=False))
    await _until(other.someone_is_next)
    other.free_turn()
    time.sleep(0.5)                         # the loop cannot answer
    assert other.take_turn(), "a process that does nothing kept the file"
    other.free_turn()
    assert await asyncio.wait_for(write, 5)


def test_a_ctrl_c_as_the_turn_comes_does_not_stop_the_writes(tmp_path):
    """The loop waited for good for a turn it had had, past the deadline too."""
    db = AsyncDB(tmp_path / "turns.db", "rows", _Row)
    loop = asyncio.new_event_loop()
    run = loop.run_until_complete
    run(db.save(_Row(name="first"), skip_errors=False))
    run(asyncio.sleep(2 * db_cli._TURN_SECONDS))
    other = _Other(db.db_path)
    assert other.take_turn()
    write = loop.create_task(db.save(_Row(name="x"), skip_errors=False))
    run(_until(other.someone_is_next))

    class _Interrupted(threading.Event):
        def set(self):
            first = not self.is_set()
            super().set()
            if first:
                raise KeyboardInterrupt
    db_cli._loops[loop].files[db._file].lock.turn.place.answered = _Interrupted()
    other.free_turn()
    with pytest.raises(KeyboardInterrupt):
        run(asyncio.wait_for(asyncio.shield(write), 5))
    assert run(asyncio.wait_for(write, 5))
    run(asyncio.sleep(2 * db_cli._TURN_SECONDS))
    assert other.take_turn(), "the turn is nobody's, and nobody can have it"
    other.free_turn()
    os.close(other.fd)
    run(db.close())
    loop.close()


def test_a_loop_closed_in_the_queue_leaves_nothing_behind(tmp_path):
    db = AsyncDB(tmp_path / "closed.db", "rows", _Row)
    asyncio.run(db.save(_Row(name="a"), skip_errors=False))
    other = _Other(db.db_path)
    try:
        assert other.take_turn()

        async def _give_up():
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(db.save(_Row(name="b"), skip_errors=False), 0.01)

        asyncio.run(_give_up())
        other.free_turn()
        end = time.perf_counter() + 3
        while any(t.name == "esuls-turn" for t in threading.enumerate()):
            assert time.perf_counter() < end
            time.sleep(0.01)
        assert other.take_turn(), "a closed loop kept the turn"
        other.free_turn()
        asyncio.run(db.save(_Row(name="c"), skip_errors=False))
    finally:
        os.close(other.fd)
        asyncio.run(db.close())


async def test_a_process_that_does_not_queue_is_met_at_begin(db, monkeypatch):
    """An older esuls, the sqlite3 shell, or any system without these locks."""
    for turns in (True, False):
        monkeypatch.setattr(db_cli, "_TURNS", turns)
        shell = sqlite3.connect(db.db_path, isolation_level=None, check_same_thread=False)
        shell.execute("BEGIN IMMEDIATE")
        timer = threading.Timer(0.3, lambda: (shell.execute("COMMIT"), shell.close()))
        timer.start()
        t0 = time.perf_counter()
        assert await db.save(_Row(name=f"x{turns}"), skip_errors=False)
        assert time.perf_counter() - t0 > 0.2
        timer.join()


async def test_reopening_the_file_queues_on_the_new_wal(db):
    """Closing the last connection deletes the -wal: a lock on it meets nobody."""
    def _same_file():
        return os.fstat(_turn(db).fd).st_ino == os.stat(f"{db.db_path}-wal").st_ino

    assert _same_file()
    await db.close()
    assert _turn(db).fd is None, "close() left the -wal open"
    await db.save(_Row(name="again"), skip_errors=False)
    assert _same_file()

    # Closed from another event loop: this one only finds a new connection.
    # (Closing ANOTHER instance would not do: the connections stay open while
    # any AsyncDB on the file is in use.)
    keep = os.open(f"{db.db_path}-wal", os.O_RDONLY)        # or the inode is reused
    try:
        await asyncio.to_thread(lambda: asyncio.run(db.close()))
        await db.save(_Row(name="once more"), skip_errors=False)
        assert os.fstat(keep).st_ino != os.stat(f"{db.db_path}-wal").st_ino
        assert _same_file()
    finally:
        os.close(keep)


def test_exit_and_fork_do_not_keep_the_turn(tmp_path):
    """Exiting does not wait for the queue, and a forked child does not inherit
    the turn of a parent that dies in the middle of it."""
    path = tmp_path / "exit.db"
    code = f"""
import asyncio, os, sys
from dataclasses import dataclass
from esuls.db_cli import AsyncDB, IdModel

@dataclass
class Row(IdModel):
    name: str = ""

async def main():
    db = AsyncDB({str(path)!r}, "rows", Row)
    await db.count()
    if sys.argv[1] == "exit":
        print("up", flush=True)
        with __import__("contextlib").suppress(TimeoutError):
            await asyncio.wait_for(db.save(Row(name="a"), skip_errors=False), 0.3)
        return
    async with db.transaction():
        if os.fork() == 0:
            os.read(0, 1)
            print("the child ends", flush=True)
            os._exit(0)
        print("up", flush=True)
        os._exit(0)

asyncio.run(main())
"""
    async def _create():
        async with AsyncDB(path, "rows", _Row) as db:
            await db.count()

    asyncio.run(_create())
    keep = sqlite3.connect(path)            # so that the -wal outlives them all
    keep.execute("SELECT COUNT(*) FROM rows").fetchone()
    other = _Other(path)
    try:
        assert other.take_turn()
        t0 = time.perf_counter()
        subprocess.run([sys.executable, "-c", code, "exit"], check=True, timeout=20)
        assert time.perf_counter() - t0 < 15
        other.free_turn()

        with _program(code, "fork") as parent:
            assert parent.stdout.readline() == b"up\n"
            _the_child_let_go(other, parent)
    finally:
        os.close(other.fd)
        keep.close()


# ─── a task destroyed by the garbage collector ────────────────────────────
#
# One left waiting in a loop that was closed. Its clean-up runs wherever the
# collector does, also in a thread that is inside one of the queue's locks.


def _ends(call) -> bool:
    """Whether `call()` ends, in a thread of its own."""
    thread = threading.Thread(target=call, daemon=True)
    thread.start()
    thread.join(5)
    return not thread.is_alive()


async def test_a_destroyed_wait_for_the_turn_lets_its_descriptor_go(db, other):
    """In the place's own thread, as the turn comes. A descriptor left open keeps
    the turn from every other process."""
    class Place(db_cli._Place):
        """Given up as its thread, under `mutex`, writes that it has the turn."""
        __slots__ = ("in_thread", "_over")

        @property
        def over(self):
            return self._over

        @over.setter
        def over(self, value):
            self._over = value
            if getattr(self, "in_thread", False):
                self.in_thread = False
                self.drop()

    file = db._file
    fd = db_cli._open_turn_fd(file.path)
    place = Place(file, fd, db_cli._generation(file.generation),
                  asyncio.get_running_loop(), lambda place: None)
    place.in_thread = True
    assert _ends(lambda: db_cli._line_up(place, fd))
    assert place.dropped and place.fd is None
    assert other.take_turn(), "the turn is still taken"
    other.free_turn()
