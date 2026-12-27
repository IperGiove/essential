"""Values the audit of 0.23.1 found stored, compared or computed wrongly (0.24.0).

Decimal compared as text, dates compared with their offset, ids rewritten by
an upsert, enums that could not be read back, annotations that fell to JSON.
The letters are the audit's.
"""
import asyncio
import enum
import uuid
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta, timezone
from decimal import Decimal as D
from typing import Dict, List, Literal, NewType, Optional, Union
from zoneinfo import ZoneInfo

import pytest
import sqlalchemy.exc as sa_exc
from loguru import logger

import esuls.db_cli as db_cli
from esuls.db_cli import AsyncDB, BaseModel, IdModel, IntIdModel


@pytest.fixture
def warnings_logged():
    seen = []
    handler = logger.add(lambda m: seen.append(str(m)), level="WARNING")
    yield seen
    logger.remove(handler)


def _raw(path, sql, *args):
    c = sqlite3.connect(path)
    try:
        out = c.execute(sql, args).fetchall()
        c.commit()
        return out
    finally:
        c.close()


# ─── A2: Decimal compared and computed as a number ───────────────────────


@dataclass
class _Amount(IdModel):
    acct: str = field(default="", metadata={"index": True})
    amount: D = field(default=D("0"), metadata={"index": True})


_VALUES = ["9.50", "10", "100.25", "-5", "-20", "1E+3", "0.10", "2"]


@pytest.fixture
async def amounts(tmp_path):
    db = AsyncDB(tmp_path / "d.db", "t", _Amount)
    await db.save_batch([_Amount(id=v, acct="x" if i % 2 else "y", amount=D(v))
                         for i, v in enumerate(_VALUES)])
    yield db
    await db.close()


def _amounts(rows):
    return [str(r.amount) for r in rows]


async def test_a2_decimal_filters_compare_numbers(amounts):
    assert sorted(_amounts(await amounts.find(amount__gt=D("50")))) == ["100.25", "1E+3"]
    assert sorted(_amounts(await amounts.find(amount__gte=10, limit=50))) == ["10", "100.25", "1E+3"]
    assert sorted(_amounts(await amounts.find(amount__between=(D(1), D(20))))) == ["10", "2", "9.50"]
    assert sorted(_amounts(await amounts.find(amount__lt=0))) == ["-20", "-5"]
    assert _amounts(await amounts.find(amount=D("9.5"))) == ["9.50"]
    assert sorted(_amounts(await amounts.find(amount__in=[D("9.5"), 2]))) == ["2", "9.50"]
    assert await amounts.count(amount__neq=D("10.000")) == 7


async def test_a2_decimal_order_by_is_numeric(amounts):
    expected = ["1E+3", "100.25", "10", "9.50", "2", "0.10", "-5", "-20"]
    assert _amounts(await amounts.find(order_by="-amount")) == expected
    assert _amounts(await amounts.find(order_by="amount", limit=3)) == ["-20", "-5", "0.10"]
    streamed = [str(r.amount) async for r in amounts.stream(order_by="-amount")]
    assert streamed == expected


async def test_a2_decimal_filter_is_not_taken_for_an_index_lookup(amounts):
    """Its index sorts text: a filter on it scans, so it does not run on the loop."""
    assert not amounts._bounded({"amount": D(1)}, None, rows=False)
    assert amounts._bounded({"acct": "x"}, None, rows=False)


async def test_a2_delete_many_deletes_what_it_says(amounts):
    assert await amounts.delete_many(amount__lt=D("5")) == 4
    assert sorted(_amounts(await amounts.find())) == ["10", "100.25", "1E+3", "9.50"]


async def test_a2_decimal_aggregates_are_exact(amounts):
    (row,) = await amounts.aggregate(sum="amount", avg="amount", min="amount", max="amount",
                                     count_distinct="amount")
    assert row["sum_amount"] == D("1096.85")
    assert row["avg_amount"] == D("1096.85") / 8
    assert (row["min_amount"], row["max_amount"]) == (D("-20"), D("1000"))
    assert row["count_distinct_amount"] == 8
    groups = await amounts.aggregate(group_by="acct", sum="amount",
                                     having={"sum_amount__gt": D(50)}, order_by="-sum_amount")
    assert [(g["acct"], g["sum_amount"]) for g in groups] == [("x", D("1007")), ("y", D("89.85"))]
    await amounts.save(_Amount(id="again", amount=D("9.5")))
    same = await amounts.aggregate(group_by="amount", count=True, having={"count__gt": 1})
    assert [(g["amount"], g["count"]) for g in same] == [(D("9.5"), 2)]


async def test_a2_three_tenths_sum_to_three_tenths(tmp_path):
    db = AsyncDB(tmp_path / "s.db", "t", _Amount)
    await db.save_batch([_Amount(amount=D("0.1")) for _ in range(3)])
    (row,) = await db.aggregate(sum="amount", avg="amount")
    assert (row["sum_amount"], row["avg_amount"]) == (D("0.3"), D("0.1"))
    await db.close()


@pytest.mark.parametrize("start, expr, expected", [
    ("100.00", lambda b: b + D("10"), D("110.00")),
    ("100", lambda b: b + 5, D("105")),
    ("0.50", lambda b: b + D("0.25"), D("0.75")),
    ("0.30", lambda b: b - D("0.10"), D("0.20")),
    ("12345678901234567.89", lambda b: b - 1, D("12345678901234566.89")),
    ("1.5", lambda b: b * 3, D("4.5")),
    ("10", lambda b: b / 4, D("2.5")),
    ("0.10", lambda b: D("0.3") - b, D("0.20")),
    ("12345678901234567.89", lambda b: -b, D("-12345678901234567.89")),
])
async def test_a2_decimal_arithmetic_in_sql_is_exact(tmp_path, start, expr, expected):
    db = AsyncDB(tmp_path / "a.db", "t", _Amount)
    await db.save(_Amount(id="a", amount=D(start)), skip_errors=False)
    assert await db.update_many({"amount": expr(db.col("amount"))}, id="a") == 1
    assert (await db.get_by_id("a")).amount == expected
    await db.close()


async def test_a2_a_guarded_decrement(tmp_path):
    db = AsyncDB(tmp_path / "g.db", "t", _Amount)
    await db.save(_Amount(id="a", amount=D("100")), skip_errors=False)
    debit = {"amount": db.col("amount") - D("30")}
    assert await db.update_many(debit, id="a", amount__gte=D("30")) == 1
    assert await db.update_many(debit, id="a", amount__gte=D("80")) == 0
    assert (await db.get_by_id("a")).amount == D("70")
    await db.close()


# ─── A3: dates in another zone ───────────────────────────────────────────


@dataclass
class _Event(BaseModel):
    n: int = 0


async def test_a3_filters_in_another_zone(tmp_path):
    db = AsyncDB(tmp_path / "e.db", "t", _Event)
    await db.save(_Event(id="fresh"), skip_errors=False)
    for zone in ("Europe/Rome", "America/New_York", "Asia/Tokyo"):
        now = datetime.now(ZoneInfo(zone))
        assert await db.count(created_at__gte=now - timedelta(minutes=30)) == 1
        assert await db.count(created_at__lt=now - timedelta(minutes=30)) == 0
        assert await db.count(created_at__gt=now + timedelta(minutes=1)) == 0
    assert await db.delete_many(
        created_at__lt=datetime.now(ZoneInfo("Europe/Rome")) - timedelta(minutes=30)) == 0
    await db.close()


async def test_a3_written_in_utc_read_in_utc(tmp_path):
    path = tmp_path / "e.db"
    db = AsyncDB(path, "t", _Event)
    rome = datetime(2026, 12, 22, 10, 30, tzinfo=ZoneInfo("Europe/Rome"))
    await db.save(_Event(id="a", created_at=rome), skip_errors=False)
    assert _raw(path, "SELECT created_at FROM t") == [("2026-12-22T09:30:00+00:00",)]
    got = (await db.get_by_id("a")).created_at
    assert got == rome and got.tzinfo == timezone.utc
    await db.close()


async def test_a3_rows_stored_in_another_zone_are_rewritten(tmp_path):
    path = tmp_path / "e.db"
    db = AsyncDB(path, "t", _Event)
    for i in range(3):
        await db.save(_Event(id=f"r{i}"), skip_errors=False)
    await db.close()
    _raw(path, "UPDATE t SET created_at = '2020-06-01T10:30:00+01:00', "
               "updated_at = '2020-06-01 08:00:00' WHERE id = 'r1'")
    db = AsyncDB(path, "t", _Event)
    await db.count()
    assert await db._datetimes_fixed == 2         # both columns of r1
    assert _raw(path, "SELECT created_at, updated_at FROM t WHERE id = 'r1'") == [
        ("2020-06-01T09:30:00+00:00", "2020-06-01T08:00:00+00:00")]
    cut = datetime(2020, 6, 1, 9, 45, tzinfo=timezone.utc)
    assert [r.id for r in await db.find(created_at__lt=cut)] == ["r1"]
    assert [r.id for r in await db.find(created_at__lt=cut - timedelta(minutes=30))] == []
    await db.close()
    db = AsyncDB(path, "t", _Event)
    await db.count()
    assert await db._datetimes_fixed == 0          # nothing left to do
    await db.close()


# ─── B1: an upsert on another key keeps the row's id ─────────────────────


@dataclass
class _User(BaseModel):
    email: str = field(default="", metadata={"unique": True})
    name: str = ""


@dataclass
class _IntUser(IntIdModel):
    email: str = field(default="", metadata={"unique": True})
    name: str = ""


async def test_b1_upsert_on_email_keeps_id_and_created_at(tmp_path):
    db = AsyncDB(tmp_path / "u.db", "users", _User)
    first = _User(email="a@x", name="v1")
    await db.save(first, on_conflict="email", skip_errors=False)
    await db.save(_User(email="a@x", name="v2"), on_conflict="email", skip_errors=False)
    (row,) = await db.find()
    assert (row.id, row.created_at, row.name) == (first.id, first.created_at, "v2")
    await db.save_batch([_User(email="a@x", name="v3")], on_conflict="email")
    assert (await db.get_by_id(first.id)).name == "v3"
    await db.close()


async def test_b1_integer_ids_stay_put(tmp_path):
    db = AsyncDB(tmp_path / "u.db", "users", _IntUser)
    for n in range(3):
        await db.save(_IntUser(email="a@x", name=f"v{n}"), on_conflict="email", skip_errors=False)
    await db.save(_IntUser(email="b@x"), on_conflict="email", skip_errors=False)
    await db.save_batch([_IntUser(email="a@x", name="batch"), _IntUser(email="b@x", name="batch")],
                        on_conflict="email")
    assert [(r.id, r.email, r.name) for r in await db.find(order_by="id")] == [
        (1, "a@x", "batch"), (2, "b@x", "batch")]
    await db.close()


# ─── B2: save_batch with new and existing integer ids ────────────────────


@dataclass
class _Row(IntIdModel):
    name: str = ""
    amount: int = 0


@pytest.mark.parametrize("new_first", [True, False])
async def test_b2_batch_of_new_and_existing_integer_ids(tmp_path, new_first):
    db = AsyncDB(tmp_path / "b.db", "t", _Row)
    await db.save_batch([_Row(name="old", amount=1), _Row(name="old2", amount=2)])
    edited = await db.get_by_id(1)
    edited.amount = 999
    batch = [_Row(name="new", amount=5), edited] if new_first else [edited, _Row(name="new", amount=5)]
    assert await db.save_batch(batch) == 2
    assert [(r.id, r.name, r.amount) for r in await db.find(order_by="id")] == [
        (1, "old", 999), (2, "old2", 2), (3, "new", 5)]
    async with db.transaction() as conn:
        await db.save_batch([_Row(name="newer"), _Row(id=2, name="old2-edited")], conn=conn)
    assert [(r.id, r.name) for r in await db.find(order_by="id")] == [
        (1, "old"), (2, "old2-edited"), (3, "new"), (4, "newer")]
    await db.close()


# ─── B3: enums whose values are ints, values outside the enum ────────────


class _Level(enum.Enum):
    LOW = 1
    HIGH = 2


class _Perm(enum.Flag):
    R = 1
    W = 2


class _Side(enum.Enum):
    BUY = "b"
    SELL = "s"


class _Ratio(enum.Enum):
    HALF = 0.5
    WHOLE = 1.0


@dataclass
class _Enums(IdModel):
    level: _Level = _Level.LOW
    perm: _Perm = _Perm.R
    side: _Side = _Side.BUY
    ratio: _Ratio = _Ratio.WHOLE


async def test_b3_enums_with_int_values_read_back(tmp_path):
    path = tmp_path / "e.db"
    db = AsyncDB(path, "t", _Enums)
    await db.save(_Enums(id="1", level=_Level.HIGH, perm=_Perm.R | _Perm.W,
                         ratio=_Ratio.HALF), skip_errors=False)
    got = await db.get_by_id("1")
    assert (got.level, got.perm, got.side, got.ratio) == (
        _Level.HIGH, _Perm.R | _Perm.W, _Side.BUY, _Ratio.HALF)
    assert [r.level for r in await db.find(level=_Level.HIGH)] == [_Level.HIGH]
    assert (await db.fetch_all())[0].perm == _Perm.R | _Perm.W
    await db.close()


async def test_b3_a_value_outside_the_enum_is_refused(tmp_path):
    db = AsyncDB(tmp_path / "e.db", "t", _Enums)
    await db.save(_Enums(id="ok"), skip_errors=False)
    with pytest.raises(ValueError):
        await db.save(_Enums(id="bad", side="bogus"))
    with pytest.raises(ValueError):
        await db.update_fields("ok", side="bogus")
    with pytest.raises(ValueError):
        await db.update_many({"level": 7}, id="ok")
    assert await db.update_fields("ok", side="s")         # a value it has
    assert [r.side for r in await db.fetch_all()] == [_Side.SELL]
    await db.close()


# ─── B4: save(conn=) inside a transaction does not swallow the error ─────


@dataclass
class _Company(IdModel):
    name: str = ""


@dataclass
class _Vat(IdModel):
    vat: str = field(default="", metadata={"unique": True})


async def test_b4_both_writes_or_neither(tmp_path):
    path = tmp_path / "c.db"
    company, cache = AsyncDB(path, "company", _Company), AsyncDB(path, "cache", _Vat)
    await cache.save(_Vat(vat="IT1"), skip_errors=False)
    with pytest.raises(sa_exc.IntegrityError):
        async with company.transaction() as conn:
            await company.save(_Company(name="ACME"), conn=conn)
            await cache.save(_Vat(vat="IT1"), conn=conn)             # a duplicate
    assert await company.count() == 0
    # Asked for, the old behaviour: skip the failed write, keep the rest.
    async with company.transaction() as conn:
        await company.save(_Company(name="ACME"), conn=conn)
        assert await cache.save(_Vat(vat="IT1"), conn=conn, skip_errors=True) is False
    assert await company.count() == 1
    with pytest.raises(sa_exc.IntegrityError):                       # outside: the same
        await cache.save(_Vat(vat="IT1"))
    assert await cache.save(_Vat(vat="IT1"), skip_errors=True) is False
    await company.close()
    await cache.close()


# ─── B16: a Decimal in a NUMERIC column made by older code ───────────────


@dataclass
class _Legacy(IdModel):
    amount: D = D(0)


async def test_b16_decimal_in_a_numeric_column(tmp_path, warnings_logged):
    path = tmp_path / "n.db"
    _raw(path, "CREATE TABLE t (id TEXT PRIMARY KEY, amount NUMERIC)")
    db = AsyncDB(path, "t", _Legacy)
    for x in ("0.10", "19.99", "1234567.891"):
        await db.save(_Legacy(id=x, amount=D(x)), skip_errors=False)
        assert (await db.get_by_id(x)).amount == D(x)
    assert any("Decimal in a NUMERIC column" in w for w in warnings_logged)
    await db.close()


# ─── C1: columns named like a parameter ──────────────────────────────────


@dataclass
class _Job(IdModel):
    status: str = field(default="", metadata={"index": True})
    max_retries: int = 0
    conn: str = ""


async def test_c1_write_keywords_that_are_columns(tmp_path):
    db = AsyncDB(tmp_path / "j.db", "jobs", _Job)
    await db.save_batch([_Job(id="a", status="failed", max_retries=3, conn="x"),
                         _Job(id="b", status="failed", max_retries=10, conn="y"),
                         _Job(id="c", status="ok", max_retries=3, conn="x")])
    assert await db.update_fields("c", max_retries=4, conn="z")
    assert ((await db.get_by_id("c")).max_retries, (await db.get_by_id("c")).conn) == (4, "z")
    assert await db.delete_many(status="failed", max_retries=3) == 1
    assert await db.update_many({"status": "retry"}, conn="y") == 1
    assert sorted((r.id, r.status) for r in await db.find()) == [("b", "retry"), ("c", "ok")]
    async with db.transaction() as tx:                  # a real connection is one
        assert await db.delete_many(id="c", conn=tx) == 1
    assert [r.id for r in await db.find()] == ["b"]
    await db.close()


async def test_c1_read_keywords_that_are_columns_are_named(warnings_logged):
    @dataclass
    class _Paged(IdModel):
        limit: int = 0
    AsyncDB("/tmp/never-opened.db", "p", _Paged)
    assert any("limit__eq" in w for w in warnings_logged)


# ─── C6: annotations that fell to JSON ───────────────────────────────────

_Cents = NewType("_Cents", int)
type _Num = int


class _Lv(enum.IntEnum):
    A = 1
    B = 2


@dataclass
class _Point:
    x: int = 0
    when: Optional[date] = None


@dataclass
class _Typed(IdModel):
    cents: _Cents = _Cents(0)
    alias: _Num = 0
    num: Union[int, float] = 0
    side: Literal["buy", "sell"] = "buy"
    rank: Literal[5, 10, 50] = 5
    active: bool = False
    lv: _Lv = _Lv.A
    tags: List[str] = field(default_factory=list)
    pt: Optional[_Point] = None
    pts: List[_Point] = field(default_factory=list)
    prices: List[D] = field(default_factory=list)
    by_day: Dict[date, int] = field(default_factory=dict)
    flags: Dict[bool, int] = field(default_factory=dict)
    by_lv: Dict[_Lv, int] = field(default_factory=dict)


async def test_c6_annotations_compare_as_their_type(tmp_path):
    db = AsyncDB(tmp_path / "t.db", "t", _Typed)
    for i in (2, 9, 10, 100):
        await db.save(_Typed(id=str(i), cents=_Cents(i), alias=i, num=i + 0.5 if i == 9 else i,
                             side="sell" if i > 9 else "buy", rank=(5, 10, 50)[i % 3], active=True,
                             lv=_Lv.B, tags=["python"]), skip_errors=False)
    ids = lambda rows: [r.id for r in rows]
    assert ids(await db.find(cents__gt=9, order_by="cents")) == ["10", "100"]
    assert ids(await db.find(order_by="cents")) == ["2", "9", "10", "100"]
    assert ids(await db.find(alias__gt=9, order_by="alias")) == ["10", "100"]
    assert ids(await db.find(num__gt=9, order_by="num")) == ["9", "10", "100"]
    assert (await db.get_by_id("9")).num == 9.5
    assert ids(await db.find(side__like="se%", order_by="cents")) == ["10", "100"]
    assert ids(await db.find(side="sell", order_by="cents")) == ["10", "100"]
    assert ids(await db.find(rank__gte=10, order_by="cents")) == ["2", "10", "100"]
    assert len(await db.find(tags__like="%python%")) == 4
    (agg,) = await db.aggregate(sum=["cents", "num", "active", "lv"], count=True)
    assert agg == {"count": 4, "sum_cents": 121, "sum_num": 121.5, "sum_active": 4, "sum_lv": 8}
    await db.close()


async def test_c6_json_reads_back_its_annotation(tmp_path):
    db = AsyncDB(tmp_path / "t.db", "t", _Typed)
    item = _Typed(id="a", pt=_Point(2, date(2026, 1, 1)), pts=[_Point(3)],
                  prices=[D("1.10")], by_day={date(2026, 1, 1): 5},
                  flags={True: 1, False: 0}, by_lv={_Lv.A: 1})
    await db.save(item, skip_errors=False)
    got = await db.get_by_id("a")
    assert got.pt == _Point(2, date(2026, 1, 1))
    assert got.pts == [_Point(3)]
    assert got.prices == [D("1.10")]
    assert (got.by_day, got.flags, got.by_lv) == (item.by_day, item.flags, item.by_lv)
    await db.close()


async def test_c6_a_table_made_by_an_older_esuls_reads_its_json_text(tmp_path, warnings_logged):
    path = tmp_path / "old.db"
    _raw(path, "CREATE TABLE t (id TEXT PRIMARY KEY, cents TEXT, alias TEXT, num TEXT)")
    _raw(path, "INSERT INTO t VALUES ('a', '9', '10', '1.5')")
    _raw(path, "INSERT INTO t VALUES ('b', '10', '9', '10.5')")

    @dataclass
    class _Old(IdModel):
        cents: _Cents = _Cents(0)
        alias: _Num = 0
        num: Union[int, float] = 0

    db = AsyncDB(path, "t", _Old, strict_schema=True)        # not a reason to stop
    got = await db.get_by_id("a")
    assert (got.cents, got.alias, got.num) == (9, 10, 1.5)
    # Compared as numbers, by CAST (0.29.0): as text '10' < '9'.
    assert [r.id for r in await db.find(cents__gt=9)] == ["b"]
    assert [r.id for r in await db.find(order_by="cents")] == ["a", "b"]
    assert [r.id for r in await db.find(num__lt=2)] == ["a"]
    assert not warnings_logged
    await db.close()


async def test_c6_two_declarations_of_a_table_keep_their_readers(tmp_path):
    """SQLAlchemy caches a compiled SELECT per engine by its SQL and its types'
    cache keys: two declarations of one table on one file must not share the
    reader of a JSON column."""
    @dataclass
    class _Prices(IdModel):
        data: List[D] = field(default_factory=list)

    @dataclass
    class _Words(IdModel):
        data: List[str] = field(default_factory=list)

    path = tmp_path / "p.db"
    prices = AsyncDB(path, "t", _Prices)
    await prices.save(_Prices(id="a", data=[D("1.10")]), skip_errors=False)
    assert (await prices.fetch_all())[0].data == [D("1.10")]
    words = AsyncDB(path, "t", _Words)
    assert (await words.fetch_all())[0].data == ["1.10"]
    assert (await prices.fetch_all())[0].data == [D("1.10")]
    await prices.close()
    await words.close()



@dataclass
class _Inner:
    when: Optional[date] = None
    amount: D = D("0")


@dataclass
class _Wire(BaseModel):
    at: Optional[datetime] = None
    day: Optional[date] = None
    clock: Optional["dtime"] = None
    amount: D = D("0")
    ref: Optional[uuid.UUID] = None
    level: _Level = _Level.LOW
    raw: Optional[bytes] = None
    names: Dict[int, str] = field(default_factory=dict)
    prices: List[D] = field(default_factory=list)
    inner: Optional[_Inner] = None


def test_to_dict_from_dict_survive_json():
    """Found re-running the audit on 0.27.0: from_dict gave back strings."""
    import json
    x = _Wire(at=datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc), day=date(2026, 1, 2),
              clock=dtime(13, 45, 0, 500000), amount=D("12.30"), ref=uuid.UUID(int=7),
              level=_Level.HIGH, raw=b"\x00\xff", names={1: "a", 2: "b"},
              prices=[D("1.10")], inner=_Inner(date(2026, 1, 1), D("9.99")))
    assert _Wire.from_dict(json.loads(json.dumps(x.to_dict()))) == x
    assert _Wire.from_dict(x.to_dict()) == x
