"""In one event loop the writes of a file are done in the order in which they are called:
the last call wins, whoever writes meanwhile (docs/db.md, "Loops, threads, processes")."""
import asyncio
import contextlib
import contextvars
import random
import sqlite3
import threading
import time
from dataclasses import dataclass, field

import pytest

import esuls.db_cli as db_cli
from esuls.db_cli import AsyncDB, IdModel


@dataclass
class _Row(IdModel):
    n: int = 0
    by: int = 0                         # the call that wrote it
    __table_constraints__ = ["CHECK (n >= 0)"]


async def _open(path, synchronous=None) -> AsyncDB:
    db = AsyncDB(path / "x.db", "rows", _Row, synchronous=synchronous)
    await db.save_batch([_Row("k", 1), _Row("other", 1)])
    return db


def _call(coro) -> asyncio.Task:
    """Called now, up to its first wait, by a task that is no part of a transaction here."""
    return asyncio.Task(coro, loop=asyncio.get_running_loop(), eager_start=True,
                        context=contextvars.Context())


async def _block(db, n):
    async with db.transaction() as conn:
        await db.save(_Row("k", n), conn=conn)


# Each gives `k` the value n.
_WRITES = {
    "save": lambda db, n: db.save(_Row("k", n)),
    "update_fields": lambda db, n: db.update_fields("k", n=n),
    "update_fields, an expression": lambda db, n: db.update_fields("k", n=db.col("n") * 0 + n),
    "save_batch": lambda db, n: db.save_batch([_Row("k", n)]),
    "save_each": lambda db, n: db.save_each([_Row("k", n)]),
    "update_many": lambda db, n: db.update_many({"n": n}, id="k"),
    "transaction": _block,
}
_POINT = ("save", "update_fields")
_LOCKED = [name for name in _WRITES if name not in _POINT]


@contextlib.asynccontextmanager
async def _held_by_a_block(db):
    async with db.transaction():
        yield


@contextlib.asynccontextmanager
async def _held_by_another_program(db):
    other = sqlite3.connect(db.db_path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    try:
        yield
    finally:
        other.close()


@contextlib.asynccontextmanager
async def _free(db):
    yield


_HELD = {"a block": _held_by_a_block, "another program": _held_by_another_program, "nobody": _free}


@pytest.mark.parametrize("synchronous", ["NORMAL", "FULL"])
@pytest.mark.parametrize("held", _HELD)
@pytest.mark.parametrize("point", _POINT)
@pytest.mark.parametrize("locked", _LOCKED)
async def test_the_last_call_wins(tmp_path, locked, point, held, synchronous):
    """A point write joined the group that waited before the batch, and wrote first; or, called
    before the batch as a group was being committed, went in after it."""
    db = await _open(tmp_path, synchronous)
    for calls in ((locked, point), (point, locked), (locked, point, locked), (point, locked, point)):
        for step in (0, 0.002):
            async with _HELD[held](db):
                tasks = [_call(db.save(_Row("other", 2)))]
                await asyncio.sleep(step)
                for n, name in enumerate(calls, 2):
                    tasks.append(_call(_WRITES[name](db, n)))
                    await asyncio.sleep(step)
            await asyncio.gather(*tasks)
            assert (await db.get_by_id("k")).n == len(calls) + 1, (calls, step)
    await db.close()


@pytest.mark.parametrize("step", [0, 0.002])
async def test_a_delete_in_its_place(tmp_path, step):
    db = await _open(tmp_path)

    async def _behind_a_block(*calls):
        async with db.transaction():
            tasks = []
            for call in calls:
                tasks.append(_call(call()))
                await asyncio.sleep(step)
        await asyncio.gather(*tasks)
    await _behind_a_block(lambda: db.save(_Row("other", 2)), lambda: db.save_batch([_Row("k", 2)]),
                          lambda: db.delete("k"))
    assert await db.get_by_id("k") is None
    await _behind_a_block(lambda: db.save(_Row("k", 1)), lambda: db.delete_many(n__gte=0),
                          lambda: db.save(_Row("k", 3)))
    assert [(r.id, r.n) for r in await db.find()] == [("k", 3)]
    await db.close()


@pytest.mark.parametrize("name", _WRITES)
async def test_a_step_of_the_loop_does_not_let_the_next_call_go_first(tmp_path, name):
    """Every 10 ms a write gives the loop a step. It did so before it was in line, and the write
    that another task called in that step went in first: the older value stayed."""
    db = await _open(tmp_path)
    for after in _WRITES:
        db_cli._yielded.t = 0.0                         # a step is due
        await asyncio.gather(_call(_WRITES[name](db, 2)), _call(_WRITES[after](db, 3)))
        assert (await db.get_by_id("k")).n == 3, after
    await db.close()


@pytest.mark.parametrize("n", [2, -1])
@pytest.mark.parametrize("name", _WRITES)
async def test_a_write_gives_the_loop_its_step(tmp_path, name, n):
    """One that fails too: a loop over rows that are all wrong held the others to the end."""
    db = await _open(tmp_path)
    db_cli._yielded.t = 0.0                             # a step is due
    others = asyncio.Event()
    asyncio.get_running_loop().call_soon(others.set)
    with pytest.raises(Exception, match="CHECK") if n < 0 and name != "save_each" \
            else contextlib.nullcontext():
        await _WRITES[name](db, n)
    assert others.is_set()
    assert (await db.get_by_id("k")).n == max(n, 1)
    await db.close()


@pytest.mark.parametrize("skip_errors", [False, True])
async def test_a_cancellation_that_comes_in_the_step_of_a_write_that_failed(
    tmp_path, skip_errors,
):
    """Nothing is in the file, and the error, or the False, is not told."""
    db = await _open(tmp_path)
    db_cli._yielded.t = 0.0
    task = _call(db.save(_Row("j", -1), skip_errors=skip_errors))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await db.get_by_id("j") is None
    await db.save(_Row("j", 3))
    await db.close()


@pytest.mark.parametrize("skip_errors", [False, True])
@pytest.mark.parametrize("then", ["a write", "the end", "a wait"])
async def test_with_conn_it_tells_how_it_went_and_is_cancelled_later(tmp_path, skip_errors, then):
    db = await _open(tmp_path)
    told = []

    async def _work():
        async with db.transaction() as conn:
            await db.save(_Row("k", 2), conn=conn)
            db_cli._yielded.t = 0.0
            try:
                told.append(await db.save(_Row("j", -1), conn=conn, skip_errors=skip_errors))
            except Exception as e:
                told.append(type(e).__name__)
            if then == "a write":
                await db.save(_Row("k", 3), conn=conn)
                told.append("written")
            elif then == "a wait":
                await asyncio.sleep(1)
                told.append("waited")
        told.append("ended")
    db_cli._yielded.t = db_cli.monotonic()
    task = _call(_work())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert told == [False if skip_errors else "IntegrityError"]
    assert (await db.get_by_id("k")).n == 1
    await db.close()


@pytest.mark.parametrize("name", _WRITES)
async def test_a_cancellation_that_comes_in_that_step(tmp_path, monkeypatch, name):
    """The write is in the file, and says that it was cancelled. A block has not begun."""
    monkeypatch.setattr(db_cli, "_commits_off_loop", lambda file: False)    # else it comes before
    db = await _open(tmp_path)
    db_cli._yielded.t = 0.0
    task = _call(_WRITES[name](db, 2))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await db.get_by_id("k")).n == (1 if name == "transaction" else 2)
    await db.save(_Row("k", 3))                         # the file is free
    await db.close()


async def test_a_batch_whose_turn_has_come_is_not_overtaken(tmp_path):
    """The lock is free from the end of a block until the task that waited for it runs."""
    db = await _open(tmp_path)

    async def _a_block_and_a_save():
        async with db.transaction():
            batch.append(_call(db.save_batch([_Row("k", 2)])))
        await db.save(_Row("k", 3))
    batch: list[asyncio.Task] = []
    await _a_block_and_a_save()
    await batch[0]
    assert (await db.get_by_id("k")).n == 3
    await db.close()


async def test_a_transaction_has_its_place_from_its_async_with(tmp_path):
    db = await _open(tmp_path)
    inside, go = asyncio.Event(), asyncio.Event()

    async def _slow_block():
        async with db.transaction() as conn:
            inside.set()
            await go.wait()
            await db.save(_Row("k", 2), conn=conn)
    block = _call(_slow_block())
    await inside.wait()
    after = _call(db.save(_Row("k", 3)))
    go.set()
    await asyncio.gather(block, after)
    assert (await db.get_by_id("k")).n == 3
    await db.close()


@pytest.mark.parametrize("held", _HELD)
async def test_gather_and_create_task_call_in_the_order_they_are_given(tmp_path, held):
    db = await _open(tmp_path)
    every = list(_WRITES) * 3
    async with _HELD[held](db):
        gathered = asyncio.gather(*[_call(_WRITES[name](db, n)) for n, name in enumerate(every)])
        await asyncio.sleep(0.01)
    await gathered
    assert (await db.get_by_id("k")).n == len(every) - 1
    await asyncio.gather(*[_WRITES[name](db, n) for n, name in enumerate(every)])
    assert (await db.get_by_id("k")).n == len(every) - 1
    for task in [asyncio.create_task(_WRITES[name](db, n)) for n, name in enumerate(every)]:
        await task
    assert (await db.get_by_id("k")).n == len(every) - 1
    await db.close()


@dataclass
class _Child(IdModel):
    of: str = field(default="", metadata={"foreign_key": "rows.id"})


async def test_the_order_is_that_of_a_file_not_of_a_table(tmp_path):
    """The child went in before the batch with its parent, and broke the foreign key."""
    db = await _open(tmp_path)
    children = AsyncDB(db.db_path, "children", _Child)
    await children.count()
    async with db.transaction():
        tasks = []
        for call in (db.save(_Row("other", 2)), db.save_batch([_Row("parent")]),
                     children.save(_Child("child", "parent"))):
            tasks.append(_call(call))
            await asyncio.sleep(0)
    await asyncio.gather(*tasks)
    assert await children.count() == 1
    await children.close()
    await db.close()


async def test_a_save_waits_for_those_before_it_and_they_count_in_its_30_s(tmp_path, monkeypatch):
    """It went in with the first save, before the block."""
    db = await _open(tmp_path)
    go = asyncio.Event()

    async def _long_block():
        async with db.transaction():
            await go.wait()
    async with db.transaction():
        before = _call(db.save(_Row("other", 2)))
        await asyncio.sleep(0)
        block = _call(_long_block())
        monkeypatch.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 0.05)
        after = _call(db.save(_Row("k", 2)))
    assert await before
    with pytest.raises(Exception, match="database is locked"):
        await after
    go.set()
    await block
    assert (await db.get_by_id("k")).n == 1
    await db.close()


@pytest.mark.parametrize("name", _WRITES)
async def test_past_its_30_s_if_the_loop_stood_still(tmp_path, monkeypatch, name):
    """The point writes give up, the others go on: they have the file before they look at the
    time."""
    db = await _open(tmp_path)
    async with _held_by_another_program(db):
        monkeypatch.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 0.2)
        write = _call(_WRITES[name](db, 2))
        await asyncio.sleep(0.01)
        time.sleep(0.25)
    if name in _POINT:
        with pytest.raises(Exception, match="database is locked"):
            await write
    else:
        await write
    assert (await db.get_by_id("k")).n == (1 if name in _POINT else 2)
    await db.close()


# ─── what has no order ───────────────────────────────────────────────────

@pytest.mark.parametrize("when", ["first use", "close()", "a migration"])
@pytest.mark.parametrize("count", [False, True])
async def test_none_while_a_table_is_made_ready(tmp_path, monkeypatch, when, count):
    # A step may put them in order, and so does a COMMIT in a thread, as on a slow disk.
    monkeypatch.setattr(db_cli, "_YIELD_EVERY", 60.0)
    monkeypatch.setattr(db_cli, "_commits_off_loop", lambda file: False)
    other = AsyncDB(tmp_path / "x.db", "others", _Row)
    db = AsyncDB(tmp_path / "x.db", "rows", _Row)
    await other.count()
    if when != "first use":
        await db.count()
    if when == "close()":
        await db.close()
    if when == "a migration":
        db.migrations_dir.mkdir()
        (db.migrations_dir / "001_x.py").write_text("version = 1\nasync def upgrade(conn): pass")
        async with AsyncDB(tmp_path / "x.db", "third", _Row) as third:
            await third.count()                         # applies it

    async def _twice():
        await db.save(_Row("k", 1))
        await db.save(_Row("k", 3))
    if count:
        await db.count()
    async with _held_by_another_program(db):
        tasks = [_call(_twice()), _call(db.save(_Row("k", 2)))]     # and 3 as 1 returns
        await asyncio.sleep(0.01)
    await asyncio.gather(*tasks)
    assert (await db.get_by_id("k")).n == (3 if count else 2)
    await db.close()
    await other.close()


async def _last_of_eight(path, when, count):
    """Eight `save`s of one row, called one after the other as its table is to be made ready:
    which is in the file at the end."""
    path.mkdir()
    db = AsyncDB(path / "x.db", "rows", _Row)
    closing = None
    if when != "a new file":
        await db.count()
    if when in ("a file already there", "after close()"):
        await db.close()
    if when == "a file already there":
        db = AsyncDB(path / "x.db", "rows", _Row)
    if when == "during close()":
        closing = _call(db.close())
        await asyncio.sleep(0)
    if when == "a migration":
        db.migrations_dir.mkdir()
        (db.migrations_dir / "001_x.py").write_text("version = 1\nasync def upgrade(conn): pass")
        async with AsyncDB(path / "x.db", "third", _Row) as third:
            await third.count()                         # applies it
    if count:
        await db.count()
    await asyncio.gather(*[db.save(_Row("k", n)) for n in range(1, 9)])
    if closing is not None:
        await closing
    last = (await db.get_by_id("k")).n
    await db.close()
    return last


@pytest.mark.parametrize("when", [
    "a new file", "a file already there", "after close()", "during close()", "a migration"])
async def test_nor_among_the_writes_on_that_table(tmp_path, when):
    last = 8
    for n in range(200):                                # by chance: one in two or three
        if last != 8 or when == "a migration":          # after one: the test above
            break
        last = await _last_of_eight(tmp_path / str(n), when, count=False)
    assert last != 8 or when == "a migration"
    for n in range(20):
        assert await _last_of_eight(tmp_path / f"count{n}", when, count=True) == 8


async def test_none_between_two_event_loops(tmp_path, monkeypatch):
    """Each has a line of its own, and writes what waits in it as long as its turn lasts."""
    monkeypatch.setattr(db_cli, "_TURN_SECONDS", 60.0)
    db = await _open(tmp_path)

    def _waits():
        return any(db._file in kept.files and kept.files[db._file].lock.waits
                   for loop, kept in list(db_cli._loops.items())
                   if loop is not asyncio.get_running_loop())
    last = []
    while 2 not in last and len(last) < 20:             # theirs may find the file free in between
        async with db.transaction():
            first = threading.Thread(target=lambda: asyncio.run(db.save(_Row("k", 2))))
            first.start()
            while not _waits():
                await asyncio.sleep(0.001)
            second = _call(db.save(_Row("k", 3)))
        await second
        await asyncio.to_thread(first.join)
        last.append((await db.get_by_id("k")).n)
    assert 2 in last
    await db.close()


# ─── what is undone, or gives up ─────────────────────────────────────────

async def test_a_group_undone_by_sqlite_goes_again_in_its_place(tmp_path):
    """On some errors, a full disk first of all, SQLite undoes the whole transaction. The other
    writes of the group went again behind the batch."""
    db = await _open(tmp_path)
    raw = sqlite3.connect(db.db_path)
    raw.executescript("CREATE TRIGGER undo AFTER INSERT ON rows WHEN new.id = 'undo' "
                      "BEGIN SELECT RAISE(ROLLBACK, 'undone'); END")
    raw.close()
    async with db.transaction():
        tasks = [_call(db.save(_Row("k", 2))), _call(db.save(_Row("undo"))),
                 _call(db.save(_Row("other", 2))), _call(db.save_batch([_Row("k", 3)]))]
    done = await asyncio.gather(*tasks, return_exceptions=True)
    assert "undone" in str(done.pop(1)) and done == [True, True, 1]
    assert {r.id: r.n for r in await db.find()} == {"k": 3, "other": 2}
    await db.close()


async def test_a_group_whose_first_write_gives_up_keeps_its_place(tmp_path, monkeypatch):
    """Another program holds the file for longer than the first write waits. The others went to
    the end of the line."""
    db = await _open(tmp_path)
    async with _held_by_another_program(db):
        monkeypatch.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 0.05)
        first = _call(db.save(_Row("other", 2)))
        monkeypatch.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 30)
        tasks = [_call(db.save(_Row("k", 2))), _call(db.save_batch([_Row("k", 3)]))]
        with pytest.raises(Exception, match="database is locked"):
            await first
        await asyncio.sleep(0.01)
    await asyncio.gather(*tasks)
    assert {r.id: r.n for r in await db.find()} == {"k": 3, "other": 1}
    await db.close()


# ─── all of them, at random, against a model ─────────────────────────────

class _Failed(Exception):
    pass


_FAIL = ("bad", "undone", "failed")     # the last after a `conn.commit()`: it is in the file


class _Calls:
    """Writes called at random on a few rows. A trigger writes down each row as it is written:
    the order in the file, to compare with that of the calls."""

    def __init__(self, db: AsyncDB, seed: int) -> None:
        self.db, self.random = db, random.Random(seed)
        self.calls: list[tuple] = []            # (what, its values, its task)

    def call(self) -> asyncio.Task:
        db, by, rnd = self.db, len(self.calls) + 1, self.random
        ids = rnd.sample("abcd", rnd.randint(1, 3))
        id, n, name = ids[0], rnd.randint(0, 9), rnd.choice((
            "save", "save", "save", "bad save", "update_fields", "add", "delete",
            "save_batch", "bad batch", "update_many", "transaction", "undone transaction",
            "early transaction", "failed early transaction"))

        async def _transaction():
            async with db.transaction() as conn:
                await db.save(_Row(ids[0], n, by), conn=conn)
                for _ in range(rnd.randint(0, 2)):
                    await asyncio.sleep(0)
                await db.save_batch([_Row(i, n, by) for i in ids[1:]], conn=conn)
                if "early" in name:
                    conn.commit()
                    for _ in range(rnd.randint(0, 2)):
                        await asyncio.sleep(0)
                if name.startswith(_FAIL):
                    raise _Failed

        coro = {
            "save": lambda: db.save(_Row(id, n, by)),
            "bad save": lambda: db.save(_Row(id, -1, by)),
            "update_fields": lambda: db.update_fields(id, n=n, by=by),
            "add": lambda: db.update_fields(id, n=db.col("n") + n, by=by),
            "delete": lambda: db.delete(id),
            "save_batch": lambda: db.save_batch([_Row(i, n, by) for i in ids]),
            "bad batch": lambda: db.save_batch([_Row(id, n, by), _Row(ids[-1], -1, by)]),
            "update_many": lambda: db.update_many({"n": n, "by": by}, id__in=ids),
        }.get(name, _transaction)()
        task = _call(coro)
        self.calls.append((name, ids, n, by, task))
        return task

    def check(self, written: list[tuple]) -> dict[str, tuple[int, int]]:
        """That `written` is the calls, one after the other; gives the rows at the end. Of one
        that was cancelled there is all of it or nothing."""
        rows: dict[str, tuple[int, int]] = {}
        at = 0
        for name, ids, n, by, task in self.calls:
            if name not in ("save_batch", "update_many") and "transaction" not in name:
                ids = ids[:1]
            if name in ("update_fields", "add", "update_many", "delete"):
                ids = [i for i in ids if i in rows]
            if name.startswith(("bad", "undone")):
                ids = []
            if name == "delete":
                effect = [("delete", i, *rows[i]) for i in ids]
            else:
                effect = [("write", i, n + (rows[i][0] if name == "add" else 0), by) for i in ids]
            there = sorted(written[at:at + len(effect)])        # in a call the order is SQLite's
            if there != sorted(effect):
                assert task.cancelled(), (name, by, effect, there)
                continue
            at += len(effect)
            for what, i, *values in effect:
                if what == "delete":
                    del rows[i]
                else:
                    rows[i] = tuple(values)
        assert at == len(written), written[at:]
        return rows


async def _another_program(path) -> None:
    """Holds the file now and then, and takes no turns."""
    rnd = random.Random(0)
    other = sqlite3.connect(path, isolation_level=None, timeout=0)
    try:
        while True:
            await asyncio.sleep(rnd.choice((0, 0.001, 0.004)))
            with contextlib.suppress(sqlite3.OperationalError):
                other.execute("BEGIN IMMEDIATE")
                other.execute("UPDATE elsewhere SET n = n + 1")
                await asyncio.sleep(rnd.choice((0, 0.001, 0.004)))
                other.execute("COMMIT")
    finally:
        other.close()


async def _another_loop(path) -> None:
    """Writes with an AsyncDB, in a thread: the two take turns."""
    stop = threading.Event()

    async def _write():
        async with AsyncDB(path, "theirs", IdModel) as db:
            while not stop.is_set():
                await asyncio.gather(*[db.save(IdModel(str(i))) for i in range(5)])
                await db.save_batch([IdModel("b")])
                await asyncio.sleep(0)
    thread = threading.Thread(target=lambda: asyncio.run(_write()), daemon=True)
    thread.start()
    try:
        await asyncio.Event().wait()
    finally:
        stop.set()
        while thread.is_alive():        # it may wait for this loop
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.sleep(0.001)


@pytest.mark.parametrize("how", ["NORMAL", "FULL", "a slow disk"])
@pytest.mark.parametrize("beside", [None, _another_program, _another_loop])
@pytest.mark.parametrize("seed", range(2))
async def test_writes_at_random_go_in_the_order_of_the_calls(tmp_path, monkeypatch, how, beside, seed):
    if how == "a slow disk":
        monkeypatch.setattr(db_cli, "_commits_off_loop", lambda file: True)
    monkeypatch.setattr(db_cli, "_MAX_GROUP", 5)
    db = AsyncDB(tmp_path / "x.db", "rows", _Row, synchronous="FULL" if how == "FULL" else "NORMAL")
    await db.count()
    raw = sqlite3.connect(db.db_path)
    raw.executescript("""
        CREATE TABLE elsewhere (n INTEGER); INSERT INTO elsewhere VALUES (0);
        CREATE TABLE written (at INTEGER PRIMARY KEY, what, id, n, by);
        CREATE TRIGGER a AFTER INSERT ON rows BEGIN
            INSERT INTO written (what, id, n, by) VALUES ('write', new.id, new.n, new.by); END;
        CREATE TRIGGER b AFTER UPDATE ON rows BEGIN
            INSERT INTO written (what, id, n, by) VALUES ('write', new.id, new.n, new.by); END;
        CREATE TRIGGER c AFTER DELETE ON rows BEGIN
            INSERT INTO written (what, id, n, by) VALUES ('delete', old.id, old.n, old.by); END;
    """)
    calls = _Calls(db, seed)
    rnd, tasks = calls.random, []
    other = asyncio.create_task(beside(db.db_path)) if beside else None
    await asyncio.sleep(0.02)
    for _ in range(400):
        if rnd.random() < 0.1:
            db_cli._yielded.t = 0.0                     # a step of the loop is due
        tasks.append(calls.call())
        if rnd.random() < 0.15:
            rnd.choice(tasks[-5:]).cancel()
        if rnd.random() < 0.4:
            await asyncio.sleep(rnd.choice((0, 0, 0, 0.001, 0.003)))
    done = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 60)
    if other is not None:
        other.cancel()
        await asyncio.wait([other])
    for (name, *_), result in zip(calls.calls, done):
        assert isinstance(result, asyncio.CancelledError) or isinstance(
            result, Exception) == name.startswith(_FAIL), (name, result)
    written = raw.execute("SELECT what, id, n, by FROM written ORDER BY at").fetchall()
    raw.close()
    assert calls.check(written) == {r.id: (r.n, r.by) for r in await db.find()}
    await db.close()
