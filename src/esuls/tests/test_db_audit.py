"""What the audit of 0.23.1 found and 0.23.2 fixes, one test per defect.

Each one uses the library in a way the other tests did not: several AsyncDB on
one file, several event loops, a disk that fills up, a read that fails, a task
factory other than asyncio's own. The letters are the audit's (A = critical,
B = serious).
"""
import asyncio
import gc
import sqlite3
import threading
import time
import weakref
from dataclasses import dataclass, field

import pytest
import sqlalchemy.exc as sa_exc
from sqlalchemy import text

import esuls.db_cli as db_cli
from esuls.db_cli import AsyncDB, IdModel


@dataclass
class _Acc(IdModel):
    email: str = field(default="", metadata={"index": True})
    balance: int = 0


@dataclass
class _Led(IdModel):
    note: str = ""


@dataclass
class _Wallet(IdModel):
    name: str = ""


@dataclass
class _Account(IdModel):
    name: str = ""


@dataclass
class _Trade(IdModel):
    account: str = field(default="", metadata={"foreign_key": "accounts.id"})


def _ids_in(path, table="acc") -> list:
    """What is in the file, read by a connection of its own."""
    raw = sqlite3.connect(path)
    try:
        return sorted(r[0] for r in raw.execute(f"SELECT id FROM {table}"))
    finally:
        raw.close()


def _file_is_free(path) -> bool:
    """Another connection, as another process would, can take the write lock."""
    raw = sqlite3.connect(path, timeout=0, isolation_level=None)
    try:
        raw.execute("BEGIN IMMEDIATE")
        raw.execute("ROLLBACK")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        raw.close()


@pytest.fixture
def fsyncs(monkeypatch):
    """Every fsync of a WAL, counted once it is over."""
    done = []
    real = db_cli._fsync_wal

    def _spy(*args):
        real(*args)
        done.append(time.monotonic())

    monkeypatch.setattr(db_cli, "_fsync_wal", _spy)
    return done


# ─── A1: close() of one AsyncDB while another one writes ─────────────────


async def _open_and_close(path):
    """A request that opens the same file with `async with` and leaves."""
    async with AsyncDB(path, "acc", _Acc) as other:
        await other.count()


@pytest.mark.parametrize("mode", ["NORMAL", "FULL"])
@pytest.mark.parametrize("second", ["save", "execute", "batch", "each"])
async def test_a1_closing_another_instance_leaves_a_transaction_whole(tmp_path, mode, second):
    path = tmp_path / "x.db"
    db = AsyncDB(path, "acc", _Acc, synchronous=mode)
    await db.count()
    async with db.transaction() as conn:
        await db.save(_Acc(id="debit"), conn=conn, skip_errors=False)
        await asyncio.create_task(_open_and_close(path))
        if second == "save":
            await db.save(_Acc(id="credit"), conn=conn, skip_errors=False)
        elif second == "execute":
            await conn.execute(text("INSERT INTO acc (id, email, balance) VALUES ('credit', '', 0)"))
        elif second == "batch":
            await db.save_batch([_Acc(id="credit")], conn=conn)
        else:
            assert await db.save_each([_Acc(id="credit")], conn=conn) == 1
    assert _ids_in(path) == ["credit", "debit"]
    await db.close()


async def test_a1_closing_another_instance_during_a_batch(tmp_path):
    path = tmp_path / "x.db"
    acc, led = AsyncDB(path, "acc", _Acc), AsyncDB(path, "led", _Led)
    await acc.count()
    await led.count()
    batch = asyncio.create_task(acc.save_batch([_Acc(id=str(k)) for k in range(20_000)]))
    await asyncio.sleep(0.005)
    assert not batch.done()
    await led.close()
    assert await batch == 20_000
    assert len(_ids_in(path)) == 20_000
    await acc.close()


async def test_a1_the_last_instance_closes_after_the_writes_in_flight(tmp_path):
    path = tmp_path / "x.db"
    db = AsyncDB(path, "acc", _Acc)
    await db.count()
    batch = asyncio.create_task(db.save_batch([_Acc(id=str(k)) for k in range(20_000)]))
    await asyncio.sleep(0.005)
    assert not batch.done()
    await db.close()
    assert await batch == 20_000
    assert len(_ids_in(path)) == 20_000
    assert str(db.db_path) not in db_cli._engines_by_path


async def test_a1_the_last_instance_cannot_close_inside_its_own_transaction(tmp_path):
    db = AsyncDB(tmp_path / "x.db", "acc", _Acc)
    with pytest.raises(RuntimeError, match="transaction"):
        async with db.transaction() as conn:
            await db.save(_Acc(id="a"), conn=conn, skip_errors=False)
            await asyncio.wait_for(db.close(), 5)
    assert await db.count() == 0
    await db.close()


async def test_a1_a_transaction_never_moves_to_another_connection(tmp_path):
    """Whatever closes the writer under it, the block does not go on in autocommit."""
    path = tmp_path / "x.db"
    db = AsyncDB(path, "acc", _Acc)
    await db.count()
    with pytest.raises(sa_exc.SQLAlchemyError):
        async with db.transaction() as conn:
            await db.save(_Acc(id="debit"), conn=conn, skip_errors=False)
            db_cli._get_engines(db.db_path)[0].dispose()
            with pytest.raises(sa_exc.ResourceClosedError):
                await conn.execute(
                    text("INSERT INTO acc (id, email, balance) VALUES ('credit', '', 0)")
                )
    assert _ids_in(path) == []
    assert await db.save(_Acc(id="after"), skip_errors=False)
    await db.close()


# ─── A4: a failed read must not leave the next ones on an old snapshot ───


_BAD_READS = {
    "exists, lone surrogate": lambda db: db.exists(email="\ud800"),
    "exists, int over 64 bits": lambda db: db.exists(balance=2**70),
    "count, int over 64 bits": lambda db: db.count(balance=2**70),
    "find __in limit, int over 64 bits": lambda db: db.find(balance__in=[2**70], limit=1),
    "get_by_id, lone surrogate": lambda db: db.get_by_id("\ud800"),
}


@pytest.mark.parametrize("bad", list(_BAD_READS), ids=list(_BAD_READS))
async def test_a4_a_failed_read_does_not_freeze_the_next_ones(tmp_path, bad):
    db = AsyncDB(tmp_path / "x.db", "acc", _Acc)
    await db.save(_Acc(id="a", email="a@x", balance=100), skip_errors=False)
    assert (await db.get_by_id("a")).balance == 100
    try:
        await _BAD_READS[bad](db)
    except Exception:
        pass
    for v in (200, 300):
        assert await db.update_fields("a", balance=v)
        assert (await db.get_by_id("a")).balance == v
        assert (await db.find(id="a"))[0].balance == v
        assert (await db.find_one(email="a@x")).balance == v
    await db.close()


# ─── A5: first use of a table inside another table's transaction ─────────


async def _tables_of_a_restarted_service(path):
    async with AsyncDB(path, "acc", _Acc) as o, AsyncDB(path, "wallets", _Wallet) as w:
        await o.save(_Acc(id="seed"), skip_errors=False)
        await w.save(_Wallet(id="w1", name="wallet"), skip_errors=False)
    # Nothing in this process has looked at the tables yet.
    db_cli._initialized_dbs.difference_update(
        [k for k in db_cli._initialized_dbs if k.startswith(str(path.resolve()))]
    )


async def test_a5_first_read_of_another_table_inside_a_transaction(tmp_path):
    path = tmp_path / "x.db"
    await _tables_of_a_restarted_service(path)
    orders, wallets = AsyncDB(path, "acc", _Acc), AsyncDB(path, "wallets", _Wallet)
    for i in range(3):
        async with orders.transaction() as conn:
            assert (await wallets.get_by_id("w1")).name == "wallet"
            await orders.save(_Acc(id=f"o{i}"), conn=conn, skip_errors=False)
    assert _ids_in(path) == ["o0", "o1", "o2", "seed"]
    await orders.close()
    await wallets.close()


async def test_a5_first_read_inside_a_transaction_does_not_deadlock(tmp_path):
    path = tmp_path / "x.db"
    await _tables_of_a_restarted_service(path)
    orders, wallets = AsyncDB(path, "acc", _Acc), AsyncDB(path, "wallets", _Wallet)
    await orders.count()

    async def in_a_transaction():
        async with orders.transaction() as conn:
            await asyncio.sleep(0.01)           # an HTTP call, another query...
            await wallets.get_by_id("w1")
            await orders.save(_Acc(id="o"), conn=conn, skip_errors=False)

    async def plain_read():
        await asyncio.sleep(0.005)
        return await wallets.get_by_id("w1")

    _, w = await asyncio.wait_for(asyncio.gather(in_a_transaction(), plain_read()), 5)
    assert w.name == "wallet"
    assert await asyncio.wait_for(orders.save(_Acc(id="later"), skip_errors=False), 5)
    await orders.close()
    await wallets.close()


async def test_a5_first_read_in_a_task_of_the_transaction(tmp_path):
    path = tmp_path / "x.db"
    await _tables_of_a_restarted_service(path)
    orders, wallets = AsyncDB(path, "acc", _Acc), AsyncDB(path, "wallets", _Wallet)
    await orders.count()
    async with orders.transaction() as conn:
        (w,) = await asyncio.wait_for(asyncio.gather(wallets.get_by_id("w1")), 5)
        await orders.save(_Acc(id="o"), conn=conn, skip_errors=False)
    assert w.name == "wallet"
    assert _ids_in(path) == ["o", "seed"]
    await orders.close()
    await wallets.close()


# ─── A6: a full disk never commits half of what was confirmed ────────────


def _fill_the_disk(db, room: int):
    """SQLITE_FULL after `room` more pages: PRAGMA max_page_count stands for the disk."""
    dbapi = db_cli._writer_dbapi(db_cli._get_engines(db.db_path)[0])
    pages = dbapi.execute("PRAGMA page_count").fetchone()[0]
    dbapi.execute(f"PRAGMA max_page_count={pages + room}")
    return lambda: dbapi.execute("PRAGMA max_page_count=1073741823")


async def test_a6_save_each_on_a_full_disk_keeps_nothing_it_did_not_say(tmp_path):
    path = tmp_path / "x.db"
    db = AsyncDB(path, "led", _Led)
    await db.save(_Led(id="0"), skip_errors=False)
    restore = _fill_the_disk(db, 60)
    items = [_Led(id=f"{k:05d}", note="x" * 200) for k in range(3000)]
    saved = error = None
    try:
        saved = await db.save_each(items)
    except sa_exc.SQLAlchemyError as e:
        error = e
    restore()
    kept = [i for i in _ids_in(path, "led") if i != "0"]
    assert saved is None or saved == len(kept)
    assert saved is None, "a full disk is not a bad item: save_each must fail"
    assert "full" in str(error), "and say why"
    assert kept == []
    await db.close()


_BIG = "x" * 100_000


async def _big_save_each(db, conn):
    return await db.save_each([_Acc(id="big", email=_BIG)], conn=conn)


async def _big_save_batch(db, conn):
    return await db.save_batch([_Acc(id="big", email=_BIG)], conn=conn)


async def _big_update_many(db, conn):
    return await db.update_many({"email": _BIG}, email="before", conn=conn)


async def _big_execute(db, conn):
    return await conn.execute(
        text("INSERT INTO acc (id, email, balance) VALUES ('big', :e, 0)"), {"e": _BIG}
    )


@pytest.mark.parametrize("big", [_big_save_each, _big_save_batch, _big_update_many, _big_execute],
                         ids=["save_each", "save_batch", "update_many", "execute"])
@pytest.mark.parametrize("then_raise", [False, True])
async def test_a6_a_full_disk_in_a_transaction_commits_all_or_nothing(tmp_path, big, then_raise):
    path = tmp_path / "x.db"
    db = AsyncDB(path, "acc", _Acc)
    await db.count()
    restore = _fill_the_disk(db, 4)
    error = None
    try:
        async with db.transaction() as conn:
            await db.save(_Acc(id="debit", email="before"), conn=conn, skip_errors=False)
            try:
                await big(db, conn)
            except sa_exc.SQLAlchemyError:
                pass                    # a caller that handles it and goes on
            await db.save(_Acc(id="credit", email="after"), conn=conn)
            if then_raise:
                raise ZeroDivisionError
    except Exception as e:
        error = e
    restore()
    ids = _ids_in(path)
    assert "big" not in ids
    if error is None:
        assert ids == ["credit", "debit"]
    else:
        assert ids == [], f"the block raised {error!r}, yet {ids} were committed"
    assert await db.save(_Acc(id="after"), skip_errors=False)
    await db.close()


# ─── A7: two event loops in two threads, one file ────────────────────────


@pytest.mark.parametrize("turns", [True, False], ids=["turns", "no turns"])
def test_a7_a_loop_waits_for_another_loops_transaction(tmp_path, monkeypatch, turns):
    """Also where processes do not queue for the file (not Linux): there the
    turn of the other loop does not hold this one back."""
    monkeypatch.setattr(db_cli, "_TURNS", db_cli._TURNS and turns)
    path = tmp_path / "x.db"

    async def setup():
        async with AsyncDB(path, "acc", _Acc) as db:
            await db.count()

    asyncio.run(setup())
    inside, results = threading.Event(), {}

    def holder():
        async def go():
            db = AsyncDB(path, "acc", _Acc)
            try:
                async with db.transaction() as conn:
                    await db.save(_Acc(id="a1"), conn=conn, skip_errors=False)
                    inside.set()
                    await asyncio.sleep(0.3)
                    raise ZeroDivisionError
            except ZeroDivisionError:
                results["holder"] = "rolled back"
        asyncio.run(go())

    def writer():
        async def go():
            db = AsyncDB(path, "acc", _Acc)
            try:
                return await db.save(_Acc(id="b1"), skip_errors=False)
            except Exception as e:
                return repr(e)
        inside.wait(5)
        results["writer"] = asyncio.run(go())

    threads = [threading.Thread(target=f) for f in (holder, writer)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert results == {"holder": "rolled back", "writer": True}
    assert _ids_in(path) == ["b1"]


def test_a7_two_loops_writing_together_lose_nothing(tmp_path):
    path = tmp_path / "x.db"
    n_rows = 5_000

    async def setup():
        async with AsyncDB(path, "acc", _Acc) as db:
            await db.count()

    asyncio.run(setup())
    stop = threading.Event()
    batches, acked = {}, []

    def batch_writer():
        async def go():
            db = AsyncDB(path, "acc", _Acc)
            for k in range(6):
                try:
                    await db.save_batch([_Acc(id=f"b{k}-{i}") for i in range(n_rows)])
                    batches[k] = "ok"
                except Exception as e:
                    batches[k] = repr(e)
                async with db.transaction() as conn:
                    await db.save(_Acc(id=f"t{k}-1"), conn=conn, skip_errors=False)
                    await asyncio.sleep(0.03)
                    await db.save(_Acc(id=f"t{k}-2"), conn=conn, skip_errors=False)
        try:
            asyncio.run(go())
        finally:
            stop.set()

    def saver():
        async def go():
            db = AsyncDB(path, "acc", _Acc)
            i = 0
            while not stop.is_set():
                if await db.save(_Acc(id=f"s{i}")):
                    acked.append(f"s{i}")
                i += 1
                await asyncio.sleep(0.002)
        asyncio.run(go())

    threads = [threading.Thread(target=f) for f in (batch_writer, saver)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    ids = set(_ids_in(path))
    assert [a for a in acked if a not in ids] == []
    for k, outcome in batches.items():
        assert outcome == "ok"
        assert sum(1 for i in ids if i.startswith(f"b{k}-")) == n_rows
        assert {f"t{k}-1", f"t{k}-2"} <= ids


# ─── B5: a COMMIT that SQLite refuses ────────────────────────────────────


async def test_b5_a_refused_commit_does_not_keep_the_file_locked(tmp_path):
    path = tmp_path / "x.db"
    acc, tr = AsyncDB(path, "accounts", _Account), AsyncDB(path, "trades", _Trade)
    await acc.save(_Account(id="a"), skip_errors=False)
    await tr.count()
    with pytest.raises(sa_exc.IntegrityError):
        async with tr.transaction() as conn:
            await conn.execute(text("PRAGMA defer_foreign_keys=ON"))
            await tr.save(_Trade(id="orphan", account="nobody"), conn=conn, skip_errors=False)
    assert await acc.save(_Account(id="later"), skip_errors=False)
    async with acc.transaction() as conn:
        await acc.save(_Account(id="in-tx"), conn=conn, skip_errors=False)
    assert _file_is_free(path)
    assert await tr.get_by_id("orphan") is None
    assert _ids_in(path, "accounts") == ["a", "in-tx", "later"]
    await acc.close()
    await tr.close()


# ─── B6: synchronous=FULL waits for the disk, whatever happens meanwhile ─


async def test_b6_an_error_mentioning_closed_does_not_replace_the_engines(tmp_path):
    db = AsyncDB(tmp_path / "x.db", "acc", _Acc, synchronous="FULL")
    await db.count()
    before = db_cli._engines_by_path[str(db.db_path)]
    for msg in ("no price", "market closed"):
        with pytest.raises(ValueError):
            async with db.transaction(read_only=True):
                raise ValueError(msg)
        with pytest.raises(ValueError):
            async with db.transaction():
                raise ValueError(msg)
    assert db_cli._engines_by_path[str(db.db_path)] is before
    await db.close()


async def test_b6_a_durable_commit_is_on_disk_whatever_happens_meanwhile(tmp_path, fsyncs):
    path = tmp_path / "x.db"
    db = AsyncDB(path, "acc", _Acc, synchronous="FULL")
    await db.save(_Acc(id="warm"), skip_errors=False)

    async def trade(i):
        n = len(fsyncs)
        async with db.transaction() as conn:
            await db.save(_Acc(id=f"t{i}"), conn=conn, skip_errors=False)
            await asyncio.sleep(0.02)
        return len(fsyncs) > n

    async def quote():
        await asyncio.sleep(0.01)
        try:
            async with db.transaction(read_only=True):
                raise ValueError("market closed")
        except ValueError:
            pass

    async def another_request():
        await asyncio.sleep(0.01)
        await _open_and_close(path)

    for i, meanwhile in enumerate((quote, another_request)):
        synced, _ = await asyncio.gather(trade(i), meanwhile())
        assert synced, f"returned before the fsync, while {meanwhile.__name__} ran"
    await db.close()


async def test_b6_the_commit_decides_on_its_own_writer(tmp_path, fsyncs):
    """Whatever happens to the file's engines meanwhile: here they are dropped
    from the cache, as stale-connection handling used to do under everybody."""
    db = AsyncDB(tmp_path / "x.db", "acc", _Acc, synchronous="FULL")
    await db.count()
    n = len(fsyncs)
    async with db.transaction() as conn:
        await db.save(_Acc(id="t"), conn=conn, skip_errors=False)
        engines = db_cli._engines_by_path.pop(str(db.db_path))
    assert len(fsyncs) > n
    db_cli._engines_by_path.setdefault(str(db.db_path), engines)    # for close()
    await db.close()


# ─── B8: asyncio.eager_task_factory ──────────────────────────────────────


async def test_b8_durable_writes_with_eager_tasks(tmp_path, fsyncs):
    loop = asyncio.get_running_loop()
    loop.set_task_factory(asyncio.eager_task_factory)
    try:
        db = AsyncDB(tmp_path / "x.db", "acc", _Acc, synchronous="FULL")
        await db.count()
        for i in range(5):
            n = len(fsyncs)
            async with db.transaction() as conn:
                await db.save(_Acc(id=f"t{i}"), conn=conn, skip_errors=False)
            assert len(fsyncs) > n
        for i in range(5):
            n = len(fsyncs)
            assert await asyncio.wait_for(db.save(_Acc(id=f"p{i}"), skip_errors=False), 5)
            assert len(fsyncs) > n
        assert len(await db.find()) == 10
        await db.close()
    finally:
        loop.set_task_factory(None)


# ─── B9: a write without conn= inside its own transaction() ──────────────


_NESTED = {
    "save": lambda db: db.save(_Acc(id="x")),
    "update_fields": lambda db: db.update_fields("mine", balance=1),
    "delete": lambda db: db.delete("mine"),
    "save_batch": lambda db: db.save_batch([_Acc(id="x")]),
    "save_each": lambda db: db.save_each([_Acc(id="x")]),
    "update_many": lambda db: db.update_many({"balance": 1}, id="mine"),
    "delete_many": lambda db: db.delete_many(id="mine"),
}


async def _nested_transaction(db):
    async with db.transaction():
        pass


@pytest.mark.parametrize("what", [*_NESTED, "transaction"])
async def test_b9_a_write_without_conn_in_its_own_transaction_fails_at_once(tmp_path, what):
    path = tmp_path / "x.db"
    db = AsyncDB(path, "acc", _Acc)
    await db.count()
    write = _NESTED.get(what, _nested_transaction)

    async def block():
        async with db.transaction() as conn:
            await db.save(_Acc(id="mine"), conn=conn, skip_errors=False)
            await write(db)

    with pytest.raises(RuntimeError, match="conn="):
        await asyncio.wait_for(block(), 5)
    assert _file_is_free(path)
    assert _ids_in(path) == []
    await db.close()


# ─── B10, B11: event loops that end, readers that wait ───────────────────


def test_b10_one_instance_many_asyncio_runs(tmp_path):
    db = AsyncDB(tmp_path / "x.db", "acc", _Acc)
    loops = []

    async def work(i):
        loops.append(weakref.ref(asyncio.get_running_loop()))
        await db.save_batch([_Acc(id=str(i))])
        assert (await db.get_by_id("0")) is not None

    started = time.monotonic()
    for i in range(12):
        asyncio.run(work(i))
    assert time.monotonic() - started < 10
    reader = db_cli._get_engines(db.db_path)[1]
    assert reader.pool.checkedout() == 0
    gc.collect()
    assert [r for r in loops if r() is not None] == []
    asyncio.run(db.close())


@pytest.mark.parametrize("kind", ["stream", "read_only"])
async def test_b11_many_readers_at_once_do_not_freeze_the_loop(tmp_path, kind):
    db = AsyncDB(tmp_path / "x.db", "acc", _Acc)
    await db.save_batch([_Acc(id=str(k)) for k in range(300)])
    await db.get_by_id("0")

    async def read_only():
        async with db.transaction(read_only=True) as c:
            await c.execute(text("SELECT count(*) FROM acc"))
            await asyncio.sleep(0.05)

    async def stream():
        n = 0
        async for _ in db.stream(batch_size=20):
            n += 1
            await asyncio.sleep(0)
        assert n == 300

    worst, stop = [0.0], False

    async def heartbeat():
        last = time.perf_counter()
        while not stop:
            await asyncio.sleep(0.001)
            now = time.perf_counter()
            worst[0], last = max(worst[0], now - last), now

    beat = asyncio.create_task(heartbeat())
    readers = [(stream if kind == "stream" else read_only)() for _ in range(12)]
    await asyncio.gather(*readers)
    stop = True
    await beat
    assert worst[0] < 1.0
    await db.close()



@dataclass
class _Named(IdModel):
    name: str = field(default="", metadata={"index": True})


@pytest.mark.parametrize("big", ["save_batch", "save_each", "update_many", "execute"])
async def test_a6_a_full_disk_says_so_with_an_sqlalchemy_error(tmp_path, big):
    """Found re-running the audit on 0.27.0: the savepoint of save_batch(conn=)
    turned the disk's error into a bare sqlite3 error about the savepoint."""
    path = tmp_path / "x.db"
    db = AsyncDB(path, "rows", _Named)
    await db.count()
    restore = _fill_the_disk(db, 4)
    huge = "x" * 100_000
    errors = []
    try:
        async with db.transaction() as conn:
            await db.save(_Named(id="debit", name="before"), conn=conn, skip_errors=False)
            try:
                if big == "save_batch":
                    await db.save_batch([_Named(id="big", name=huge)], conn=conn)
                elif big == "save_each":
                    await db.save_each([_Named(id="big", name=huge)], conn=conn)
                elif big == "update_many":
                    await db.update_many({"name": huge}, name="before", conn=conn)
                else:
                    await conn.execute(text("INSERT INTO rows VALUES ('big', :n)"), {"n": huge})
            except Exception as e:
                errors.append(e)
            await db.save(_Named(id="credit", name="after"), conn=conn)
    except Exception as e:
        errors.append(e)
    restore()
    assert errors and all(isinstance(e, sa_exc.SQLAlchemyError) for e in errors), errors
    assert "full" in str(errors[0])
    assert _ids_in(path, "rows") == []
    await db.close()
