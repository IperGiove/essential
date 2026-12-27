"""What verifying the doubts left by the audit of 0.27.0, and the audit of 0.30.0, found."""
import asyncio
import contextlib
import enum
import json
import sqlite3
import threading
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timezone
from decimal import Decimal as D
from typing import Annotated, Dict, List, NewType, Optional

import pytest
import sqlalchemy.exc as sa_exc

import esuls.db_cli as db_cli
from esuls.db_cli import AsyncDB, IdModel, TimestampedModel


@dataclass
class _Row(IdModel):
    name: str = field(default="", metadata={"index": True})
    n: int = 0


@pytest.fixture
async def db(tmp_path):
    d = AsyncDB(tmp_path / "a.db", "rows", _Row)
    await d.save(_Row(name="first"), skip_errors=False)
    yield d
    await d.close()


# ─── checkpoint() beside the writers (SQLite's WAL-reset bug) ─────────────

@pytest.fixture
def at_checkpoint(monkeypatch):
    """Calls `hook(connection)` right before a raw connection runs `before`."""
    class _Hooked(sqlite3.Connection):
        def execute(self, sql, *args):
            if sql.startswith(hooks["before"]):
                hooks["hook"](super())
            return super().execute(sql, *args)

    hooks = {"before": "PRAGMA wal_checkpoint", "hook": lambda conn: None}
    connect = sqlite3.connect
    monkeypatch.setattr(db_cli.sqlite3, "connect",
                        lambda *a, **kw: connect(*a, **{"factory": _Hooked, **kw}))
    return hooks


async def test_nobody_commits_while_checkpoint_runs(db, at_checkpoint):
    """A commit in the first instants of a PASSIVE checkpoint loses committed
    rows on SQLite up to 3.51.2 (124 of 200, stopping it there with gdb)."""
    path, seen = str(db.db_path), []

    def commit_now(_conn):
        other = sqlite3.connect(path, timeout=0, isolation_level=None, factory=sqlite3.Connection)
        try:
            other.execute("UPDATE rows SET n = n + 1")
            seen.append("committed")
        except sqlite3.OperationalError as e:
            seen.append(str(e))
        finally:
            other.close()

    at_checkpoint["hook"] = commit_now
    busy, log, done = await db.checkpoint("PASSIVE")
    assert seen == ["database is locked"]
    assert busy == 0 and log == done > 0
    at_checkpoint["hook"] = lambda conn: None
    assert await db.save(_Row(name="after"), skip_errors=False)     # let go


async def test_checkpoint_inside_a_transaction_of_its_own(db):
    async with asyncio.timeout(10):
        async with db.transaction() as conn:
            await db.save(_Row(name="in"), conn=conn, skip_errors=False)
            busy, log, done = await db.checkpoint("PASSIVE")
            assert (busy, log) == (0, done)
        assert await db.count() == 2


async def test_checkpoint_waits_for_the_one_in_the_background(tmp_path, monkeypatch):
    """Asked for meanwhile, it came back at once with busy=1, nothing done."""
    real, running = db_cli._checkpoint_file, threading.Event()

    def slow(path, writer=None):
        raw = sqlite3.connect(path, timeout=0.3, isolation_level=None)
        try:
            running.set()
            # Holds the checkpoint lock while it waits 0.3 s for the write
            # lock, which the writer beside it has.
            raw.execute("PRAGMA wal_checkpoint(FULL)").fetchone()
        finally:
            raw.close()
        return real(path, writer)

    monkeypatch.setattr(db_cli, "_checkpoint_file", slow)
    monkeypatch.setattr(db_cli, "_CHECKPOINT_FRAMES", 20)
    monkeypatch.setattr(db_cli, "_LOOK_EVERY", 1)
    db = AsyncDB(tmp_path / "a.db", "rows", _Row)
    await db.save_batch([_Row(name="x" * 500) for _ in range(500)])
    while not running.is_set():
        await asyncio.sleep(0.001)
    await asyncio.sleep(0.05)
    cp = db._file.here().checkpoint
    assert not cp.done()
    busy, log, done = await db.checkpoint("TRUNCATE")
    assert cp.done()
    assert (busy, log, done) == (0, 0, 0)
    assert (tmp_path / "a.db-wal").stat().st_size == 0
    await db.close()


async def test_a_cancelled_checkpoint_lets_the_lock_go(db):
    for delay in (0, 0.0001, 0.0005, 0.002, 0.005):
        task = asyncio.create_task(db.checkpoint("PASSIVE"))
        await asyncio.sleep(delay)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        assert await asyncio.wait_for(db.save(_Row(name="after"), skip_errors=False), 5)


async def test_close_checkpoints_only_under_the_write_lock(tmp_path, at_checkpoint):
    """PRAGMA optimize commits its statistics, and past 1000 pages SQLite then
    checkpoints by itself, without the write lock."""
    db = AsyncDB(tmp_path / "a.db", "rows", _Row)
    await db.save(_Row(name="x"), skip_errors=False)
    seen: list = []
    at_checkpoint["before"] = "PRAGMA optimize"
    at_checkpoint["hook"] = lambda conn: seen.append(
        conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0])
    await db.close()
    assert seen == [0]


@pytest.mark.parametrize("version, bug", [
    ((3, 40, 0), True), ((3, 44, 5), True), ((3, 44, 6), False), ((3, 45, 0), True),
    ((3, 50, 6), True), ((3, 50, 7), False), ((3, 51, 0), True), ((3, 51, 2), True),
    ((3, 51, 3), False), ((3, 53, 1), False), ((4, 0, 0), False),
])
def test_which_sqlite_has_the_wal_reset_bug(version, bug):
    assert db_cli._has_wal_reset_bug(version) is bug


def test_no_checkpoint_after_the_commit_where_it_could_lose_rows():
    bug = db_cli._has_wal_reset_bug(sqlite3.sqlite_version_info)
    assert (db_cli._CHECKPOINT_BACKSTOP == 0) is bug


# ─── what esuls up to 0.28 stored as JSON, rewritten once ────────────────

Tag = NewType("Tag", str)
Uid = NewType("Uid", uuid.UUID)
Money = NewType("Money", D)
type Price = Annotated[D, "EUR"]


def _sql(path, *statements):
    c = sqlite3.connect(path)
    try:
        for sql in statements:
            out = c.execute(sql)
        rows = out.fetchall()
        c.commit()
        return rows
    finally:
        c.close()


@dataclass
class _Page(IdModel):
    tag: Tag = Tag("")
    plain: str = ""


async def test_a_quoted_str_alias_keeps_its_quotes(tmp_path):
    """0.29.0 and 0.30.0 took a pair of quotes off at every start."""
    path = tmp_path / "a.db"
    for start in range(3):
        db = AsyncDB(path, "page", _Page)
        if not start:
            await db.save(_Page(id="a", tag=Tag('"33a6"'), plain='"33a6"'), skip_errors=False)
        page = await db.get_by_id("a")
        assert (page.tag, page.plain) == ('"33a6"', '"33a6"'), start
        await db.close()


async def test_a_second_class_on_the_table_does_not_take_the_quotes_off(tmp_path):
    @dataclass
    class _View(IdModel):
        tag: Tag = Tag("")

    db = AsyncDB(tmp_path / "a.db", "page", _Page)
    await db.save(_Page(id="a", tag=Tag('"x"')), skip_errors=False)
    view = AsyncDB(tmp_path / "a.db", "page", _View)
    assert (await view.get_by_id("a")).tag == '"x"'
    async with view.transaction() as conn:
        await view.save(_View(id="b", tag=Tag('"y"')), conn=conn, skip_errors=False)
    assert (await db.get_by_id("b")).tag == '"y"'
    await db.close()
    await view.close()


async def test_old_json_is_rewritten_once(tmp_path):
    path = tmp_path / "a.db"
    _sql(path, "CREATE TABLE page (id TEXT NOT NULL PRIMARY KEY, tag TEXT, plain TEXT)",
         """INSERT INTO page VALUES ('a', '"\\"33a6\\""', '"p"'), ('b', '"v"', 'q'), ('c', NULL, '')""")
    for _ in range(3):
        db = AsyncDB(path, "page", _Page)
        assert {r.id: (r.tag, r.plain) for r in await db.find()} == {
            "a": ('"33a6"', '"p"'), "b": ("v", "q"), "c": (None, "")}
        await db.close()


async def test_a_field_that_becomes_an_alias_keeps_its_few_quotes(tmp_path):
    """Mostly plain text: what is quoted is more likely the user's own."""
    @dataclass
    class _Before(IdModel):
        tag: str = ""
        plain: str = ""

    path = tmp_path / "a.db"
    db = AsyncDB(path, "page", _Before)
    for i, tag in enumerate(['"exact words"', "one", "two"]):
        await db.save(_Before(id=str(i), tag=tag), skip_errors=False)
    await db.close()
    db = AsyncDB(path, "page", _Page)
    assert [r.tag for r in await db.find(order_by="id")] == ['"exact words"', "one", "two"]
    await db.close()


@pytest.mark.parametrize("first", ["user", "order"])
async def test_keys_and_the_rows_that_refer_to_them_are_rewritten_together(tmp_path, first):
    """The file could no longer be opened: FOREIGN KEY constraint failed."""
    UserId = NewType("UserId", str)

    @dataclass
    class _User(IdModel):
        id: UserId = field(default=None, metadata={"primary_key": True})

    @dataclass
    class _Order(IdModel):
        user_id: UserId = field(default=None, metadata={"foreign_key": "user.id"})

    path = tmp_path / "a.db"
    _sql(path, 'CREATE TABLE user (id TEXT NOT NULL PRIMARY KEY)',
         'CREATE TABLE "order" (id TEXT NOT NULL PRIMARY KEY, user_id TEXT, '
         'FOREIGN KEY(user_id) REFERENCES user (id))',
         # No class of this process has it.
         "CREATE TABLE note (user_id TEXT REFERENCES user ON UPDATE SET NULL)",
         "CREATE TRIGGER ledger BEFORE UPDATE ON user BEGIN SELECT RAISE(ABORT, 'no'); END",
         """INSERT INTO user VALUES ('"u1"'), ('"u2"')""",
         """INSERT INTO "order" VALUES ('o1', '"u1"'), ('o2', '"u2"')""",
         """INSERT INTO note VALUES ('"u2"')""")
    users, orders = AsyncDB(path, "user", _User), AsyncDB(path, "order", _Order)
    await {"user": users, "order": orders}[first].count()
    assert _sql(path, 'SELECT o.id FROM "order" o JOIN user u ON u.id = o.user_id '
                      "ORDER BY 1") == [("o1",), ("o2",)]
    assert _sql(path, "SELECT * FROM note") == [("u2",)]
    assert (await orders.get_by_id("o1")).user_id == "u1"
    with pytest.raises(Exception, match="FOREIGN KEY"):         # on again
        await orders.save(_Order(id="o3", user_id=UserId("nobody")), skip_errors=False)
    await users.close()
    await orders.close()


async def test_what_the_type_cannot_read_comes_back_as_its_text(tmp_path):
    """One "" in a Decimal alias made every find() of the table raise."""
    @dataclass
    class _Row2(IdModel):
        v: Optional[Money] = None
        u: Optional[Uid] = None

    path = tmp_path / "a.db"
    _sql(path, "CREATE TABLE t (id TEXT NOT NULL PRIMARY KEY, v TEXT, u TEXT)",
         """INSERT INTO t VALUES ('a', '"9.50"', '""'), ('b', '"N/A"', NULL), ('c', '""', NULL)""")
    db = AsyncDB(path, "t", _Row2)
    assert [(r.v, r.u) for r in await db.find(order_by="id")] == [
        (D("9.50"), ""), ("N/A", None), ("", None)]
    assert _sql(path, "SELECT v FROM t ORDER BY id") == [("9.50",), ('"N/A"',), ('""',)]
    await db.close()


async def test_a_column_of_numbers_is_not_rewritten_until_it_is_text(tmp_path):
    """'"00184"' in an INTEGER column became 184."""
    path = tmp_path / "a.db"
    _sql(path, "CREATE TABLE page (id TEXT NOT NULL PRIMARY KEY, tag INTEGER, plain TEXT)",
         """INSERT INTO page VALUES ('a', '"00184"', '')""")
    db = AsyncDB(path, "page", _Page)
    await db.count()
    await db.close()
    assert _sql(path, "SELECT tag FROM page") == [('"00184"',)]
    _sql(path, "CREATE TABLE p2 (id TEXT NOT NULL PRIMARY KEY, tag TEXT, plain TEXT)",
         "INSERT INTO p2 SELECT * FROM page", "DROP TABLE page", "ALTER TABLE p2 RENAME TO page",
         "SELECT 1")
    db = AsyncDB(path, "page", _Page)
    assert (await db.get_by_id("a")).tag == "00184"
    await db.close()


async def test_the_background_check_goes_past_a_value_a_unique_index_holds(tmp_path):
    @dataclass
    class _Acc(IdModel):
        id: Uid = field(default=None, metadata={"primary_key": True})
        rowid: str = "same"                 # nor by a column that takes the rowid's name
        at: Optional[datetime] = None

    path, one, two = tmp_path / "a.db", uuid.UUID(int=1), uuid.UUID(int=2)
    db = AsyncDB(path, "acc", _Acc)
    await db.save(_Acc(id=Uid(one)), skip_errors=False)
    await db.close()
    _sql(path, *(f"""INSERT INTO acc (id, rowid, at) VALUES ('"{u}"', 'same', '{at}')"""
                 for u, at in [(one, "2026-01-01T10:00:00+01:00"), (two, "2026-01-02T10:00:00+01:00")]))
    db = AsyncDB(path, "acc", _Acc)
    await db.count()
    assert await db._datetimes_fixed == 3
    assert (await db.get_by_id(two)).at == datetime(2026, 1, 2, 9, tzinfo=timezone.utc)
    assert _sql(path, "SELECT count(DISTINCT at) FROM acc") == [(2,)]
    await db.close()


async def test_annotated_in_an_alias(tmp_path):
    """Still JSON: 9.50, 10 and 100 were all under 9.99."""
    @dataclass
    class _Item(IdModel):
        price: Price = D(0)

    path = tmp_path / "a.db"
    _sql(path, "CREATE TABLE item (id TEXT NOT NULL PRIMARY KEY, price TEXT)",
         """INSERT INTO item VALUES ('a', '"9.50"'), ('b', '"10"'), ('c', '"100"')""")
    db = AsyncDB(path, "item", _Item)
    assert (await db.get_by_id("a")).price == D("9.50")
    assert await db.aggregate(sum="price", max="price") == [
        {"sum_price": D("119.50"), "max_price": D(100)}]
    assert await db.delete_many(price__lt=D("9.99")) == 1
    await db.close()


# ─── schema ──────────────────────────────────────────────────────────────

@dataclass
class _Node:
    name: str = ""
    at: Optional[date] = None
    children: List["_Node"] = field(default_factory=list)


type Tree = dict[str, Tree]


async def test_types_that_refer_to_themselves(tmp_path):
    """RecursionError when the AsyncDB was constructed."""
    @dataclass
    class _Doc(IdModel):
        root: Optional[_Node] = None
        tree: Tree = field(default_factory=dict)

    db = AsyncDB(tmp_path / "a.db", "doc", _Doc)
    root = _Node("a", date(2026, 1, 1), [_Node("b", date(2026, 1, 2), [_Node("c")])])
    doc = _Doc(id="x", root=root, tree={"a": {"b": {}}})
    await db.save(doc, skip_errors=False)
    got = await db.get_by_id("x")
    assert (got.root, got.tree) == (root, {"a": {"b": {}}})
    assert _Doc.from_dict(json.loads(json.dumps(doc.to_dict()))) == doc
    await db.close()


@pytest.mark.parametrize("model", [IdModel, TimestampedModel])
async def test_a_table_of_only_its_key(tmp_path, model):
    @dataclass
    class _Seen(IdModel):
        if model is TimestampedModel:
            created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    db = AsyncDB(tmp_path / "a.db", "seen", _Seen)
    for _ in range(2):
        assert await db.save(_Seen(id="a"), skip_errors=False)
        assert await db.save_batch([_Seen(id="b"), _Seen(id="c")]) in (2, True, None)
    assert await db.count() == 3
    await db.close()


async def test_two_classes_of_one_name_are_both_checked(tmp_path):
    def _make(**extra):
        return dataclass(type("Order", (IdModel,), {
            "__annotations__": dict.fromkeys(extra, str), "__module__": __name__, **extra}))

    one = AsyncDB(tmp_path / "a.db", "orders", _make(a=""))
    two = AsyncDB(tmp_path / "a.db", "orders", _make(a="", b="new"))
    await one.count()
    assert await two.find() == []
    assert await two.save(two.schema_class(id="x"), skip_errors=False)
    await one.close()
    await two.close()


async def test_a_colon_in_a_default_and_in_a_check(tmp_path):
    @dataclass
    class _Conf(IdModel):
        v: str = "x"
        __table_constraints__ = ["CHECK (v != ':none')"]

    @dataclass
    class _Conf2(IdModel):
        v: str = "x"
        w: str = ":name a\\:b"
        z: bytes = b"\x00z"
        __table_constraints__ = ["CHECK (v != ':none')"]

    path = tmp_path / "a.db"
    db = AsyncDB(path, "conf", _Conf)
    await db.save(_Conf(id="a"), skip_errors=False)
    with pytest.raises(Exception, match="CHECK"):
        await db.save(_Conf(id="b", v=":none"), skip_errors=False)
    await db.close()
    db = AsyncDB(path, "conf", _Conf2)
    row = await db.get_by_id("a")
    assert (row.w, row.z) == (":name a\\:b", b"\x00z")
    await db.close()


async def test_strict_schema_reports_a_required_column_it_had_to_add(tmp_path):
    @dataclass
    class _V1(IdModel):
        a: str = ""

    @dataclass
    class _V2(IdModel):
        a: str = ""
        tag: Tag = field(default=Tag(""), metadata={"required": True})

    db = AsyncDB(tmp_path / "a.db", "t", _V1)
    await db.save(_V1(), skip_errors=False)
    await db.close()
    db = AsyncDB(tmp_path / "a.db", "t", _V2, strict_schema=True)
    with pytest.raises(RuntimeError, match="1 schema drift issue"):
        await db.count()
    await db.close()


async def test_a_migration_can_repair_a_key_that_refers_to_nothing_unique(tmp_path):
    path = tmp_path / "a.db"
    _sql(path, "CREATE TABLE p (code TEXT)", "CREATE TABLE c (p TEXT REFERENCES p(code))",
         "INSERT INTO c VALUES ('x')", "CREATE TABLE rows (id TEXT PRIMARY KEY, name TEXT, n INTEGER)",
         "SELECT 1")
    (tmp_path / "migrations").mkdir()
    (tmp_path / "migrations" / "001_fix.py").write_text(
        "from sqlalchemy import text\nversion = 1\ndescription = 'fix'\n"
        "async def upgrade(conn):\n"
        "    await conn.execute(text('CREATE UNIQUE INDEX p_code ON p (code)'))\n")
    db = AsyncDB(path, "rows", _Row)
    assert await db.count() == 0
    assert _sql(path, "PRAGMA user_version") == [(1,)]
    await db.close()


async def test_an_alias_that_allows_none(tmp_path):
    type Maybe = str | None

    @dataclass
    class _M(IdModel):
        v: Maybe = field(kw_only=True)

    db = AsyncDB(tmp_path / "a.db", "m", _M)
    assert await db.save(_M(id="a", v=None), skip_errors=False)
    assert (await db.get_by_id("a")).v is None
    await db.close()


# ─── values ──────────────────────────────────────────────────────────────

class _State(enum.Enum):
    UNKNOWN = 0
    OPEN = 5
    HELD = 7
    CLOSED = 10

    @classmethod
    def _missing_(cls, value):
        return cls.UNKNOWN


@dataclass
class _Val(IdModel):
    state: _State = _State.UNKNOWN
    score: float = 0.0
    price: D = D(0)
    qty: NewType("Qty", int) = 0
    key: Optional[uuid.UUID] = None
    by: Dict[int, str] = field(default_factory=dict)
    tags: List[str] = field(default_factory=list)


@pytest.fixture
async def vals(tmp_path):
    d = AsyncDB(tmp_path / "v.db", "vals", _Val)
    yield d
    await d.close()


async def test_an_enum_with_a_default_for_the_unknown(vals):
    """Every member read back as the default, and the next save wrote it."""
    for s in _State:
        await vals.save(_Val(id=s.name, state=s), skip_errors=False)
    assert {r.id: r.state for r in await vals.find()} == {s.name: s for s in _State}
    assert await vals.aggregate(min="state", max="state", state__neq=_State.UNKNOWN) == [
        {"min_state": _State.OPEN, "max_state": _State.CLOSED}]


async def test_a_long_list_of_floats(vals):
    """As text 0.1 + 0.2 is 0.3 up to SQLite 3.51: `delete_many(__not_in)`
    deleted rows it had to keep."""
    scores = [0.1 + 0.2 + i / 7 for i in range(1199)] + [float("inf")]
    await vals.save_batch([_Val(id=str(i), score=s) for i, s in enumerate(scores)])
    keep = scores[:1000] + [float("inf"), -float("inf")]
    assert await vals.count(score__in=keep) == 1001
    assert await vals.delete_many(score__not_in=keep) == 199


async def test_a_list_of_mixed_numbers(vals):
    await vals.save_batch([_Val(id=str(i), qty=q) for i, q in enumerate([1, 2, 2**53 + 1])])
    db = AsyncDB(vals.db_path, "plain", _Row)
    await db.save_batch([_Row(id=str(i), n=n) for i, n in enumerate([1, 2, 2**53 + 1])])
    for on, name in ((vals, "qty"), (db, "n")):
        for values, found in [([True, 2], 2), ([2.0, 2**53 + 1], 2), ([1, D(2)], 2), ([], 0)]:
            assert await on.count(**{f"{name}__in": values}) == found, (name, values)
            assert await on.count(**{f"{name}__not_in": values}) == 3 - found, (name, values)
    await db.close()


async def test_having_with_a_long_list(vals):
    await vals.save_batch([_Val(id=str(i), qty=i % 3) for i in range(9)])
    got = await vals.aggregate(group_by="qty", count=True, sum="score",
                               having={"count__in": list(range(1500))})
    assert sorted(r["count"] for r in got) == [3, 3, 3]
    assert await vals.aggregate(group_by="qty", count=True,
                                having={"count__not_in": list(range(1500))}) == []


async def test_order_by_given_as_an_iterator(vals):
    await vals.save_batch([_Val(id=str(i), qty=q) for i, q in enumerate([2, 9, 1, 5])])
    for order in (iter(["-qty"]), ["-qty"], (c for c in ["-qty"])):
        assert [r.qty for r in await vals.find(order_by=order)] == [9, 5, 2, 1]
    assert [r["qty"] for r in await vals.find_columns(["qty"], order_by=iter(["qty"]))] == [1, 2, 5, 9]


async def test_a_list_of_decimals_is_one_statement(vals):
    await vals.save_batch([_Val(id=str(i), price=D(i) / 4) for i in range(9)])
    assert await vals.count(price__in=[D("0.250"), D(1), D(7)]) == 2
    assert await vals.count(price__not_in=[D("0.250"), D(1)]) == 7
    cache = vals._reader._compiled_cache
    before = len(cache)
    for n in range(1, 30):
        await vals.count(price__in=[D(i) for i in range(n)])
    assert len(cache) - before <= 2


async def test_decimal_arithmetic_keeps_every_digit(vals):
    big = D("12345678901234567890123456789012345.67")
    await vals.save(_Val(id="a", price=big, qty=3), skip_errors=False)
    assert await vals.aggregate(avg="price") == [{"avg_price": big}]
    for expr, want in [(-vals.col("price"), D(f"-{big}")), (vals.col("qty") * D("0.1"), D("0.3")),
                       (vals.col("qty") * vals.col("price"),
                        D("37037036703703703670370370367037037.01"))]:
        await vals.save(_Val(id="a", price=big, qty=3), skip_errors=False)
        await vals.update_many({"price": expr}, id="a")
        assert (await vals.get_by_id("a")).price == want


async def test_rows_that_made_the_table_unreadable(vals):
    with pytest.raises(Exception, match="not a UUID"):
        await vals.save(_Val(id="a", key="nonsense"), skip_errors=False)
    await vals.save(_Val(id="b", by={1: "x", None: "y"}), skip_errors=False)
    assert (await vals.get_by_id("b")).by == {1: "x", "null": "y"}


async def test_like_past_half_a_surrogate_pair(vals):
    await vals.save(_Val(id="a", tags=["\udc80", "café"]), skip_errors=False)
    await vals.save(_Val(id="b", tags=["café"]), skip_errors=False)
    await vals.save(_Val(id="c", tags=["café", float("nan")]), skip_errors=False)
    assert sorted(r.id for r in await vals.find(tags__like="%café%")) == ["a", "b", "c"]


async def test_from_dict_of_a_to_dict(vals):
    @dataclass
    class _Inner:
        raw: bytes = b""
        n: int = field(default=0, init=False)

    @dataclass
    class _All(IdModel):
        flags: Dict[bool, int] = field(default_factory=dict)
        blobs: List[bytes] = field(default_factory=list)
        inner: Optional[_Inner] = None
        at: Dict[dtime, int] = field(default_factory=dict)
        made: int = field(default=0, init=False)

    inner = _Inner(b"\x00\xff")
    inner.n = 4
    x = _All(id="a", flags={True: 1, False: 2}, blobs=[b"\x01"], inner=inner, at={dtime(9): 1})
    x.made = 3
    assert _All.from_dict(x.to_dict()) == x
    assert _All.from_dict(json.loads(json.dumps(x.to_dict()))) == x
    db = AsyncDB(vals.db_path, "every", _All)
    await db.save(x, skip_errors=False)
    assert await db.get_by_id("a") == x
    await db.close()


async def test_a_bool_compares_in_every_method(tmp_path):
    @dataclass
    class _B(IdModel):
        on: bool = False

    db = AsyncDB(tmp_path / "a.db", "b", _B)
    await db.save_batch([_B(id="a", on=True), _B(id="b")])
    assert await db.aggregate(count=True, on__lt=True) == [{"count": 1}]
    assert await db.delete_many(on__lt=True) == 1
    await db.close()


async def test_what_an_existing_table_lacks(tmp_path):
    """A partial index passed for the declared one, a single-column UNIQUE in
    `__table_constraints__` was never added, a missing primary key not said."""
    @dataclass
    class _U(IdModel):
        a: str = field(default="", metadata={"unique": True})
        b: str = ""
        __table_constraints__ = ["UNIQUE (b)"]

    path = tmp_path / "a.db"
    _sql(path, "CREATE TABLE t (id TEXT NOT NULL PRIMARY KEY, a TEXT, b TEXT)",
         "CREATE UNIQUE INDEX some ON t (a) WHERE a > 'm'")
    db = AsyncDB(path, "t", _U)
    assert await db.save(_U(a="1", b="1"), skip_errors=False)
    for twice in "a", "b":
        with pytest.raises(sa_exc.IntegrityError, match=f"UNIQUE constraint failed: t.{twice}"):
            await db.save(_U(**{"a": "2", "b": "2", twice: "1"}))
    await db.close()
    _sql(path, "CREATE TABLE T2 (id TEXT, a TEXT)")
    db = AsyncDB(path, "t2", _U, strict_schema=True)
    with pytest.raises(RuntimeError, match="schema drift"):
        await db.count()
    await db.close()
