"""The rest of what the audit of 0.23.1 found (0.26.0).

A failed fsync forgotten, a fork after opening the file, a 30 s limit that was
per attempt, a read-only transaction that took writes, the event loop held for
seconds, a batch committed in part, statistics never saved, and edge cases:
paths, long IN lists, primary keys not named `id`. The letters are the audit's.
"""
import asyncio
import collections
import multiprocessing
import os
import sqlite3
import sys
import textwrap
import threading
import time
import traceback
from dataclasses import dataclass, field
from typing import Optional

import pytest
import sqlalchemy.exc as sa_exc
from sqlalchemy import text

import esuls.db_cli as db_cli
from esuls.db_cli import AsyncDB, IdModel


@dataclass
class _Row(IdModel):
    name: Optional[str] = field(default=None, metadata={"unique": True})
    n: int = field(default=0, metadata={"index": True})
    kind: str = ""


def _ids(path, table="rows"):
    c = sqlite3.connect(path)
    try:
        return sorted(r[0] for r in c.execute(f"SELECT id FROM {table}"))
    finally:
        c.close()


# ─── B7: a failed fsync of the WAL is not forgotten ──────────────────────


async def test_b7_after_a_failed_fsync_nothing_is_confirmed_durable(tmp_path, monkeypatch):
    path = tmp_path / "x.db"
    db = AsyncDB(path, "rows", _Row, synchronous="FULL")
    await db.save(_Row(id="before"), skip_errors=False)
    real, fail = db_cli._sync_fd, [True]

    def _once(fd):
        if fail:
            fail.clear()
            raise OSError(5, "Input/output error")
        return real(fd)

    monkeypatch.setattr(db_cli, "_sync_fd", _once)
    with pytest.raises(sa_exc.OperationalError, match="fsync"):
        await db.save(_Row(id="failing"), skip_errors=False)
    # The next fsync would succeed: it is not trusted any more.
    for i in range(3):
        with pytest.raises(sa_exc.OperationalError, match="fsync"):
            await db.save(_Row(id=f"after{i}"), skip_errors=False)
        with pytest.raises(sa_exc.OperationalError, match="fsync"):
            async with db.transaction() as conn:
                await db.save(_Row(id=f"tx{i}"), conn=conn, skip_errors=False)
    await db.close()
    db = AsyncDB(path, "rows", _Row, synchronous="FULL")     # opened again
    assert await db.save(_Row(id="reopened"), skip_errors=False)
    await db.close()


# ─── B12: a fork after the file was opened ───────────────────────────────


def _child_writes(path, q):
    async def main():
        db = AsyncDB(path, "rows", _Row)
        try:
            await db.save(_Row(id=f"child{os.getpid()}"), skip_errors=False)
            q.put("wrote")
        except RuntimeError as e:
            q.put(str(e))
        await db.close()
    asyncio.run(main())


@pytest.mark.parametrize("closed_first", [False, True])
def test_b12_a_forked_child_never_uses_the_parents_connection(tmp_path, closed_first):
    path = tmp_path / "x.db"
    db = AsyncDB(path, "rows", _Row)
    asyncio.run(db.save(_Row(id="parent"), skip_errors=False))
    if closed_first:
        asyncio.run(db.close())
    ctx = multiprocessing.get_context("fork")
    q = ctx.Queue()
    child = ctx.Process(target=_child_writes, args=(str(path), q))
    child.start()
    said = q.get(timeout=30)
    child.join(30)
    if closed_first:
        assert said == "wrote"
        assert len(_ids(path)) == 2
    else:
        assert "forked" in said
        assert _ids(path) == ["parent"]
        asyncio.run(db.close())


# ─── C3: the 30 s are in total, from the call ────────────────────────────


async def test_c3_the_limit_runs_from_the_call(tmp_path, monkeypatch):
    monkeypatch.setattr(db_cli, "_WRITE_LOCK_TIMEOUT", 0.3)
    path = tmp_path / "x.db"
    db = AsyncDB(path, "rows", _Row)
    await db.save(_Row(id="seed"), skip_errors=False)
    holder = sqlite3.connect(path, isolation_level=None)
    holder.execute("BEGIN IMMEDIATE")              # another process keeps the file
    try:
        async def tx(i):
            t0 = time.monotonic()
            with pytest.raises(sa_exc.OperationalError, match="locked"):
                async with db.transaction() as conn:
                    await db.save(_Row(id=f"t{i}"), conn=conn)
            return time.monotonic() - t0

        waited = await asyncio.gather(*(tx(i) for i in range(5)))
        assert max(waited) < 0.9, waited           # not 5 x 0.3 s one after the other
    finally:
        holder.close()
    assert await db.save(_Row(id="after"), skip_errors=False)
    await db.close()


# ─── C4: a read-only transaction refuses writes ──────────────────────────


async def test_c4_read_only_means_read_only(tmp_path):
    db = AsyncDB(tmp_path / "x.db", "rows", _Row)
    await db.save(_Row(id="a"), skip_errors=False)
    async with db.transaction(read_only=True) as conn:
        with pytest.raises(sa_exc.OperationalError, match="readonly"):
            await db.save(_Row(id="b"), conn=conn)
        with pytest.raises(sa_exc.OperationalError, match="readonly"):
            await conn.execute(text("UPDATE rows SET n = 5"))
        assert (await conn.execute(text("SELECT count(*) FROM rows"))).scalar() == 1
    assert await db.save(_Row(id="c"), skip_errors=False)     # the pool's connection is fine
    async with db.transaction(read_only=True) as conn:
        assert (await conn.execute(text("SELECT count(*) FROM rows"))).scalar() == 2
    await db.close()


# ─── C5: the event loop is not held ──────────────────────────────────────


class _Gap(float):
    """The longest stop of the loop, and where its thread was meanwhile."""
    where: str = ""



async def _worst_gap(work):
    worst, stop, last = [0.0], False, [time.perf_counter()]
    loop_thread = threading.get_ident()
    seen: "collections.Counter[str]" = collections.Counter()

    ended = [0.0]

    async def beat():
        while not stop:
            await asyncio.sleep(0.001)
            now = time.perf_counter()
            if now - last[0] > worst[0]:
                worst[0], ended[0] = now - last[0], now
            last[0] = now

    def watch():
        # Where the loop's thread is while the loop stands still: on a CI
        # runner a failure says nothing else.
        while not stop:
            time.sleep(0.005)
            if time.perf_counter() - last[0] > 0.04:
                frame = sys._current_frames().get(loop_thread)
                if frame is not None:
                    seen["".join(traceback.format_stack(frame)[-6:])] += 1

    task = asyncio.create_task(beat())
    await asyncio.sleep(0.01)
    worst[0] = 0.0
    watcher = threading.Thread(target=watch, daemon=True)
    watcher.start()
    try:
        await work()
    finally:
        stop = True
        await task
        watcher.join()
    gap = _Gap(worst[0])
    gap.ended = ended[0]
    gap.where = "\n".join(f"--- {n} x 5 ms\n{s}" for s, n in seen.most_common(3))
    return gap


def _disk_timeline(monkeypatch):
    """When each fsync of the WAL and each slow COMMIT ran: on a CI runner a
    failure says nothing else."""
    events, t0 = [], time.perf_counter()
    real_fsync, real_inline = db_cli._fsync_wal, db_cli._inline_write

    def fsync(path, sync_dir):
        start = time.perf_counter()
        try:
            return real_fsync(path, sync_dir)
        finally:
            events.append((start - t0, "fsync of the WAL", time.perf_counter() - start))

    def inline(*args):
        start = time.perf_counter()
        try:
            return real_inline(*args)
        finally:
            took = time.perf_counter() - start
            if took > 0.005:
                events.append((start - t0, "COMMIT on the loop", took))

    monkeypatch.setattr(db_cli, "_fsync_wal", fsync)
    monkeypatch.setattr(db_cli, "_inline_write", inline)
    # Whether the loop was offered its steps: how long since the last one at
    # each call that may give one.
    since, real_ensure = [], AsyncDB._ensure_engines

    def ensure(self):
        since.append(db_cli.monotonic() - db_cli._yielded.t)
        return real_ensure(self)

    monkeypatch.setattr(AsyncDB, "_ensure_engines", ensure)
    def text(gap):
        events.append((gap.ended - gap - t0, "the loop stands still", float(gap)))
        steps = sum(x > db_cli._YIELD_EVERY for x in since)
        return (f"{len(since)} calls that may give the loop a step, {steps} gave one; "
                f"since the last step: max {max(since, default=0) * 1000:.1f} ms, "
                f"min {min(since, default=0) * 1000:.1f} ms; clock "
                f"{time.get_clock_info('monotonic')}\n" + "\n".join(
                    f"{at * 1000:9.1f} ms  {what}: {took * 1000:.1f} ms"
                    for at, what, took in sorted(events)))
    return text


async def test_c5_a_loop_of_writes_gives_the_loop_steps(tmp_path, monkeypatch, capsys):
    timeline = _disk_timeline(monkeypatch)
    db = AsyncDB(tmp_path / "x.db", "rows", _Row)
    await db.count()

    def many(run):
        async def _many():
            for i in range(12_000):
                await db.save(_Row(id=f"{run}{i}", name=f"{run}{i}"), skip_errors=False)
            for i in range(12_000):
                await db.get_by_id(f"{run}{i}")
        return _many

    # Without the steps the loop stands still for the whole run, ~0.4 s here
    # and more on a slower machine; with them, a step every 10 ms. Twice, and
    # the shorter of the two: a shared CI runner stops a process now and then
    # for 0.2-0.3 s wherever it is (its fsyncs took 2-6 ms), and that is no
    # stop of esuls's. A loop that never gets a step stops in both runs.
    first = await _worst_gap(many("a"))
    second = await _worst_gap(many("b"))
    gap = min(first, second, key=float)
    story = timeline(gap)
    if os.environ.get("GITHUB_ACTIONS"):
        with capsys.disabled():                 # (for a while)
            print(f"\n[c5] {first:.3f} / {second:.3f} s\n{story.splitlines()[0]}")
    assert gap < 0.15, (f"the loop stood still {first:.3f} and {second:.3f} s; its "
                        f"thread meanwhile:\n{gap.where}\ntimeline:\n{story}")
    await db.close()


async def test_c5_reads_that_may_read_the_table_leave_the_loop(tmp_path):
    db = AsyncDB(tmp_path / "x.db", "rows", _Row)
    for key, limit, order, bounded in [
        ({"n": 1}, None, None, False),              # equality on an index: any number of rows
        ({"n": 1}, 10, None, True),                 # ...at most 10
        ({"id": "1"}, None, None, True),            # one row at most
        ({}, 20, None, True),
        ({"n__gte": 0}, None, None, False),         # a range on it: maybe every row
        ({"kind": "z"}, 1, None, False),            # LIMIT that cannot stop early
        ({}, 20, "-kind", False),                   # LIMIT after sorting the table
        ({}, 20, "-n", True),
        ({}, 50_000, None, False),
    ]:
        assert db._bounded(key, limit, order) is bounded, (key, limit, order)
    # Counted, not made into objects: on an index it stays on the loop.
    assert db._bounded({"n": 1}, None, rows=False)
    # An OFFSET is read too (found re-running the audit on 0.27.0).
    assert not db._bounded({}, 50, None, 390_000)
    assert db._bounded({}, 50, None, 100)
    await db.save_batch([_Row(id=str(i), name=str(i), n=i) for i in range(3000)])
    assert len(await db.find(n__gte=0)) == 3000
    assert await db.update_many({"kind": "x"}, n__gte=0) == 3000
    await db.close()


# ─── C7: a batch inside a transaction, writes after the caller's end ─────


async def test_c7_a_batch_in_a_transaction_is_all_or_nothing(tmp_path):
    path = tmp_path / "x.db"
    db = AsyncDB(path, "rows", _Row)
    await db.count()
    async with db.transaction() as conn:
        await db.save(_Row(id="0", name="taken"), conn=conn)
        with pytest.raises(sa_exc.IntegrityError):
            await db.save_batch([_Row(id="1", name="a"), _Row(id="2", name="b"),
                                 _Row(id="3", name="taken"), _Row(id="4", name="d")], conn=conn)
    assert _ids(path) == ["0"]
    await db.close()


async def test_c7_a_write_after_the_callers_commit_fails(tmp_path):
    path = tmp_path / "x.db"
    db = AsyncDB(path, "rows", _Row)
    with pytest.raises(sa_exc.InvalidRequestError, match="ended"):
        async with db.transaction() as conn:
            await db.save(_Row(id="1", name="a"), conn=conn)
            conn.commit()
            await db.save(_Row(id="2", name="b"), conn=conn)
    assert _ids(path) == ["1"]
    assert await db.save(_Row(id="3", name="c"), skip_errors=False)
    await db.close()


# ─── C11: constraints written as SQL ─────────────────────────────────────


async def test_c11_constraints_as_text(tmp_path):
    @dataclass
    class _Person(IdModel):
        age: int = 0
        first: str = ""
        last: str = ""
        __table_constraints__ = ["CHECK (age >= 0)", "UNIQUE (first, last)"]

    db = AsyncDB(tmp_path / "x.db", "people", _Person)
    assert await db.save(_Person(id="a", age=3, first="A", last="B"), skip_errors=False)
    with pytest.raises(sa_exc.IntegrityError, match="CHECK"):
        await db.save(_Person(id="b", age=-1), skip_errors=False)
    with pytest.raises(sa_exc.IntegrityError, match="UNIQUE"):
        await db.save(_Person(id="c", first="A", last="B"), skip_errors=False)
    await db.close()

    @dataclass
    class _Bad(IdModel):
        __table_constraints__ = ["FOREIGN KEY (x) REFERENCES y(id)"]

    with pytest.raises(ValueError, match="CHECK"):
        AsyncDB(tmp_path / "y.db", "bad", _Bad)


# ─── C12: paths, long IN lists and other edges ───────────────────────────


async def test_c12_paths(tmp_path, monkeypatch):
    for bad in (":memory:", ""):
        with pytest.raises(ValueError, match="file"):
            AsyncDB(bad, "rows", _Row)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    home = AsyncDB("~/x.db", "rows", _Row)
    assert home.db_path == (tmp_path / "home" / "x.db").resolve()
    one, two = AsyncDB(tmp_path / "shop?1.db", "rows", _Row), AsyncDB(tmp_path / "shop?2.db", "rows", _Row)
    await one.save(_Row(id="one"), skip_errors=False)
    assert await two.fetch_all() == []
    assert _ids(tmp_path / "shop?1.db") == ["one"]
    gone = AsyncDB(tmp_path / "gone.db", "rows", _Row)
    await gone.save(_Row(id="x"), skip_errors=False)
    for suffix in ("", "-wal", "-shm"):
        (tmp_path / f"gone.db{suffix}").unlink(missing_ok=True)
    await gone.close()
    assert not (tmp_path / "gone.db").exists()      # close() does not make it again
    for db in (home, one, two):
        await db.close()


async def test_c12_long_in_lists_and_odd_arguments(tmp_path):
    db = AsyncDB(tmp_path / "x.db", "rows", _Row)
    await db.save_batch([_Row(id=str(i), name=str(i), n=i) for i in range(50)])
    assert len(await db.find(n__in=list(range(40_000)))) == 50
    assert await db.count(id__not_in=[str(i) for i in range(10, 40_000)]) == 10
    assert len(await db.find(n__in=range(5, 8))) == 3
    with pytest.raises(ValueError, match="batch_size"):
        async for _ in db.stream(batch_size=0):
            pass
    assert await db.find_columns("id", limit=1, order_by="id") == [{"id": "0"}]
    await db.close()


async def test_c12_schemas_the_library_did_not_expect(tmp_path):
    from datetime import datetime

    @dataclass
    class _FloatStamps(IdModel):
        updated_at: float = 0.0

    @dataclass
    class _Derived(IdModel):
        a: int = 1
        calc: int = field(default=0, init=False)

    @dataclass
    class _Code:
        code: str = field(default="", metadata={"primary_key": True})
        v: int = 0

    @dataclass
    class _Dunder(IdModel):
        a__b: int = 1

    path = tmp_path / "x.db"
    stamps = AsyncDB(path, "s", _FloatStamps)
    assert await stamps.save(_FloatStamps(id="1", updated_at=2.5), skip_errors=False)
    assert (await stamps.get_by_id("1")).updated_at == 2.5
    derived = AsyncDB(path, "d", _Derived)
    assert await derived.save(_Derived(id="1", a=2), skip_errors=False)
    assert (await derived.get_by_id("1")).a == 2
    codes = AsyncDB(path, "c", _Code)
    assert await codes.save(_Code("x", 1), skip_errors=False)
    assert await codes.save(_Code("x", 2), skip_errors=False)
    assert (await codes.get_by_id("x")).v == 2
    assert await codes.update_fields("x", v=3)
    assert await codes.delete("x")
    dunder = AsyncDB(path, "u", _Dunder)
    await dunder.save(_Dunder(id="1", a__b=7), skip_errors=False)
    assert [r.id for r in await dunder.find(a__b=7)] == ["1"]
    assert [r.id for r in await dunder.find(a__b__gt=5)] == ["1"]
    for db in (stamps, derived, codes, dunder):
        await db.close()


async def test_c12_an_asyncdb_used_by_a_migration_of_its_file_fails_at_once(tmp_path):
    path = tmp_path / "a.db"
    db = AsyncDB(path, "rows", _Row)
    await db.save(_Row(id="1"), skip_errors=False)
    await db.close()
    import sys, types
    mod = types.ModuleType("_esuls_test_appdb")
    mod.DB = AsyncDB(path, "rows", _Row)
    sys.modules[mod.__name__] = mod
    try:
        (tmp_path / "migrations").mkdir()
        (tmp_path / "migrations" / "001_read.py").write_text(textwrap.dedent('''
            version = 1
            description = "reads through an AsyncDB"
            async def upgrade(conn):
                from _esuls_test_appdb import DB
                await DB.fetch_all()
        '''))
        with pytest.raises(RuntimeError, match="migration"):
            await asyncio.wait_for(mod.DB.count(), 10)
    finally:
        await mod.DB.close()
        del sys.modules[mod.__name__]

