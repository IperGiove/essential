"""What the second audit, of 0.27.0, left open: fixed in 0.29.0.

A NewType or alias over anything but a number stored as JSON (V4), an Enum of
ints compared as text (V7), the smaller value cases (V10).
"""
import enum
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta, timezone
from decimal import Decimal as D
from typing import NewType, Optional, Tuple

import pytest

from esuls.db_cli import AsyncDB, IdModel


def _q(path, sql, *args):
    c = sqlite3.connect(path)
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()


# ─── V4: an alias is stored as what it stands for ────────────────────────

Money = NewType("Money", D)
Stamp = NewType("Stamp", datetime)
Day = NewType("Day", date)
Code = NewType("Code", str)
Uid = NewType("Uid", uuid.UUID)
Flag = NewType("Flag", bool)
Blob = NewType("Blob", bytes)
At = NewType("At", dtime)


class Level(enum.Enum):
    LOW = "low"
    HIGH = "high"


type Lv = Level

ROME = timezone(timedelta(hours=1))
BASE = datetime(2026, 12, 22, 10, 0, tzinfo=timezone.utc)


@dataclass
class _Tx(IdModel):
    amount: Money = Money(D(0))
    at: Optional[Stamp] = None
    day: Optional[Day] = None
    code: Code = field(default=Code(""), metadata={"unique": True})
    uid: Optional[Uid] = None
    flag: Flag = Flag(False)
    blob: Optional[Blob] = None
    opens: Optional[At] = None
    level: Optional[Lv] = None


def _old_table(path):
    """The table as esuls up to 0.28 made it, and four rows as it wrote them."""
    c = sqlite3.connect(path)
    c.executescript(
        "PRAGMA journal_mode=WAL;"
        "CREATE TABLE tx (id TEXT NOT NULL, amount TEXT, at TEXT, day TEXT, code TEXT, "
        "uid TEXT, flag TEXT, blob TEXT, opens TEXT, level TEXT, PRIMARY KEY (id));"
        "CREATE UNIQUE INDEX ix_tx_code ON tx (code);"
    )
    for i, amt in enumerate(["9.50", "50", "100.25", "-5"]):
        at = (BASE + timedelta(minutes=10 * i)).astimezone(ROME).isoformat()
        c.execute(
            "INSERT INTO tx VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (f"a{i}", f'"{amt}"', f'"{at}"', f'"2026-12-2{i}"', f'"ac{i}"',
             f'"{uuid.UUID(int=i + 1)}"', ["true", "false"][i % 2], '"b64:AP8="',
             f'"0{9 - i}:00:00"', f'"{["low", "high"][i % 2]}"'),
        )
    c.commit()
    c.close()


async def test_an_alias_is_stored_as_what_it_stands_for(tmp_path):
    """`Money = NewType("Money", Decimal)` was a JSON column: '"9.50"', compared
    and summed as text (9.50 > 10, a sum of 0), a datetime kept its offset."""
    db = AsyncDB(tmp_path / "x.db", "tx", _Tx)
    for i, amt in enumerate(["9.50", "50", "100.25", "-5"]):
        await db.save(_Tx(id=f"a{i}", amount=Money(D(amt)),
                          at=Stamp((BASE + timedelta(minutes=10 * i)).astimezone(ROME)),
                          day=Day(date(2026, 12, 20 + i)), code=Code(f"c{i}"),
                          uid=Uid(uuid.UUID(int=i + 1)), flag=Flag(i % 2 == 0),
                          blob=Blob(bytes([i])), opens=At(dtime(9, i)), level=Level.LOW),
                      skip_errors=False)
    raw = _q(db.db_path, "SELECT amount, at, day, code, uid, flag, typeof(blob), level "
                         "FROM tx WHERE id = 'a0'")[0]
    assert raw == ("9.50", "2026-12-22T10:00:00+00:00", "2026-12-20", "c0",
                   "00000000-0000-0000-0000-000000000001", 1, "blob", "low")
    assert sorted(r.id for r in await db.find(amount__gt=D(10))) == ["a1", "a2"]
    assert [r.id for r in await db.find(order_by="amount")] == ["a3", "a0", "a1", "a2"]
    assert await db.aggregate(sum=["amount"]) == [{"sum_amount": D("154.75")}]
    cut = BASE + timedelta(minutes=15)
    assert sorted(r.id for r in await db.find(at__gt=cut)) == ["a2", "a3"]
    r = await db.get_by_id("a1")
    assert (type(r.amount), type(r.at), type(r.day), type(r.uid), r.flag, r.blob) == (
        D, datetime, date, uuid.UUID, False, b"\x01")
    assert await db.delete_many(amount__lt=D(10)) == 2
    await db.close()


async def test_what_an_older_esuls_stored_as_json_is_rewritten_at_the_first_start(tmp_path):
    path = tmp_path / "x.db"
    _old_table(path)
    db = AsyncDB(path, "tx", _Tx)
    # The first read already compares in UTC: the dates are not left with
    # their offsets for the background check to find.
    cut = BASE + timedelta(minutes=15)
    assert sorted(r.id for r in await db.find(at__gt=cut)) == ["a2", "a3"]
    raw = _q(path, "SELECT amount, at, day, code, uid, flag, typeof(blob), opens, level "
                   "FROM tx WHERE id = 'a0'")[0]
    assert raw == ("9.50", "2026-12-22T10:00:00+00:00", "2026-12-20", "ac0",
                   "00000000-0000-0000-0000-000000000001", "1", "blob", "09:00:00", "low")
    r = await db.get_by_id("a0")
    assert (r.amount, r.day, r.code, r.flag, r.blob, r.opens, r.level) == (
        D("9.50"), date(2026, 12, 20), "ac0", True, b"\x00\xff", dtime(9), Level.LOW)
    assert sorted(r.id for r in await db.find(amount__gt=D(10))) == ["a1", "a2"]
    assert sorted(r.id for r in await db.find(flag=True)) == ["a0", "a2"]
    assert [r.id for r in await db.find(code="ac1")] == ["a1"]
    assert await db.aggregate(sum=["amount"]) == [{"sum_amount": D("154.75")}]
    await db.close()


async def test_rows_an_older_process_writes_afterwards_are_rewritten_too(tmp_path):
    """Read right at once, and rewritten by the background check at the next
    start; not a str alias's, which a JSON string cannot be told from."""
    db = AsyncDB(tmp_path / "x.db", "tx", _Tx)
    await db.save(_Tx(id="new", amount=Money(D(1)), code=Code("n")), skip_errors=False)
    late = (BASE.astimezone(ROME)).isoformat()
    c = sqlite3.connect(db.db_path)
    c.execute("INSERT INTO tx (id, amount, at, code, flag) VALUES "
              "('old', '\"20.5\"', ?, '\"o\"', 'true')", (f'"{late}"',))
    c.commit()
    c.close()
    r = await db.get_by_id("old")
    assert (r.amount, r.at, r.flag) == (D("20.5"), BASE, True)
    await db.close()

    db = AsyncDB(tmp_path / "x.db", "tx", _Tx)
    await db.count()
    assert await db._datetimes_fixed == 1
    assert _q(db.db_path, "SELECT amount, at, code, flag FROM tx WHERE id = 'old'")[0] == (
        "20.5", "2026-12-22T10:00:00+00:00", '"o"', 1)
    assert [r.id for r in await db.find(amount__gt=D(10))] == ["old"]
    await db.close()


async def test_a_str_alias_is_left_alone_when_its_values_are_its_own(tmp_path):
    """A quoted string is text too: a str column is rewritten only when its
    oldest and newest values are JSON, never because one is."""
    db = AsyncDB(tmp_path / "x.db", "tx", _Tx)
    await db.save(_Tx(id="a", code=Code('"quoted"')), skip_errors=False)
    await db.save(_Tx(id="b", code=Code("plain")), skip_errors=False)
    await db.close()
    db = AsyncDB(tmp_path / "x.db", "tx", _Tx)
    assert (await db.get_by_id("a")).code == '"quoted"'
    await db.close()


async def test_a_rewritten_value_a_unique_index_already_holds_stays_as_it_was(tmp_path):
    path = tmp_path / "x.db"
    _old_table(path)
    c = sqlite3.connect(path)
    # What '"ac1"' becomes, already there; the newest row still JSON.
    c.execute("INSERT INTO tx (rowid, id, code) VALUES (10, 'x', 'ac1')")
    c.execute("INSERT INTO tx (rowid, id, code) VALUES (20, 'y', '\"zz\"')")
    c.commit()
    c.close()
    db = AsyncDB(path, "tx", _Tx)
    assert {r.id: r.code for r in await db.find()} == {
        "a0": "ac0", "a1": '"ac1"', "a2": "ac2", "a3": "ac3", "x": "ac1", "y": "zz"}
    await db.close()


async def test_a_column_whose_newest_value_is_not_json_is_not_rewritten(tmp_path):
    path = tmp_path / "x.db"
    _old_table(path)
    c = sqlite3.connect(path)
    c.execute("INSERT INTO tx (id, code) VALUES ('a4', 'ac9')")
    c.commit()
    c.close()
    db = AsyncDB(path, "tx", _Tx)
    assert sorted(r.code for r in await db.find()) == ['"ac0"', '"ac1"', '"ac2"', '"ac3"', "ac9"]
    await db.close()


# ─── V7: an Enum of ints compares as numbers; so do old TEXT columns ────


class _Prio(enum.Enum):              # not an IntEnum: kept as text
    LOW = 2
    MID = 5
    HIGH = 10


@dataclass
class _Ticket(IdModel):
    prio: _Prio = _Prio.LOW
    cents: NewType("Cents", int) = 0


async def test_an_enum_of_ints_compares_as_numbers(tmp_path):
    db = AsyncDB(tmp_path / "x.db", "t", _Ticket)
    for p in _Prio:
        await db.save(_Ticket(id=p.name, prio=p), skip_errors=False)
    assert sorted(r.id for r in await db.find(prio__gte=_Prio.MID)) == ["HIGH", "MID"]
    assert [r.id for r in await db.find(order_by="prio")] == ["LOW", "MID", "HIGH"]
    assert [r.id for r in await db.find(order_by="-prio")] == ["HIGH", "MID", "LOW"]
    assert [r.id for r in await db.find(prio=_Prio.HIGH)] == ["HIGH"]
    assert sorted(r.id for r in await db.find(prio__in=[_Prio.LOW, _Prio.HIGH])) == ["HIGH", "LOW"]
    await db.close()


async def test_numbers_in_a_text_column_an_older_esuls_made_compare_as_numbers(tmp_path):
    """Up to 0.23 a NewType over int was a TEXT column: '10' < '9'."""
    path = tmp_path / "x.db"
    c = sqlite3.connect(path)
    c.executescript("PRAGMA journal_mode=WAL; CREATE TABLE t (id TEXT NOT NULL, "
                    "prio TEXT, cents TEXT, PRIMARY KEY (id));")
    c.executemany("INSERT INTO t VALUES (?, '2', ?)", [("a", "5"), ("b", "10"), ("c", "100"), ("d", "9")])
    c.commit()
    c.close()
    db = AsyncDB(path, "t", _Ticket)
    assert sorted(r.id for r in await db.find(cents__gt=9)) == ["b", "c"]
    assert [r.id for r in await db.find(order_by="cents")] == ["a", "d", "b", "c"]
    assert [r.id for r in await db.find(cents=10)] == ["b"]
    await db.close()


# ─── V10: tuples, nested dataclasses, times, having, expressions ─────────


@dataclass
class _Inner:
    x: int = 0
    tag: str = field(default="t", init=False)


@dataclass
class _Thing(IdModel):
    band: Tuple[D, D] = (D(0), D(0))
    when: Tuple[datetime, date] = (BASE, date(2026, 1, 1))
    inner: Optional[_Inner] = None
    opens: Optional[dtime] = None
    a__b: int = 0
    values: int = 0


async def test_tuples_and_nested_dataclasses_come_back_as_declared(tmp_path):
    db = AsyncDB(tmp_path / "x.db", "t", _Thing)
    inner = _Inner(3)
    inner.tag = "changed"
    await db.save(_Thing(id="a", band=(D("1.10"), D("2.50")), when=(BASE, date(2026, 2, 3)),
                         inner=inner), skip_errors=False)
    t = await db.get_by_id("a")
    assert t.band == [D("1.10"), D("2.50")]
    assert t.when == [BASE, date(2026, 2, 3)]
    assert t.inner == inner and t.inner.tag == "changed"
    await db.close()


async def test_times_with_an_offset_compare_in_utc(tmp_path):
    db = AsyncDB(tmp_path / "x.db", "t", _Thing)
    for i, t in enumerate([dtime(9, tzinfo=timezone(timedelta(hours=2))),
                           dtime(8, tzinfo=timezone.utc), dtime(7, 30)]):
        await db.save(_Thing(id=f"t{i}", opens=t), skip_errors=False)
    assert _q(db.db_path, "SELECT opens FROM t WHERE id = 't0'") == [("07:00:00+00:00",)]
    eight = dtime(8, tzinfo=timezone.utc)
    assert sorted(r.id for r in await db.find(opens__lt=eight)) == ["t0", "t2"]
    assert (await db.get_by_id("t0")).opens == dtime(7, tzinfo=timezone.utc)
    await db.close()


async def test_times_an_older_esuls_stored_with_an_offset_are_rewritten(tmp_path):
    db = AsyncDB(tmp_path / "x.db", "t", _Thing)
    await db.save(_Thing(id="a"), skip_errors=False)
    await db.close()
    c = sqlite3.connect(tmp_path / "x.db")
    c.execute("UPDATE t SET opens = '09:00:00+02:00'")
    c.commit()
    c.close()
    db = AsyncDB(tmp_path / "x.db", "t", _Thing)
    await db.count()
    assert await db._datetimes_fixed == 1
    assert _q(db.db_path, "SELECT opens FROM t") == [("07:00:00+00:00",)]
    await db.close()


async def test_having_on_an_alias_that_holds_two_underscores(tmp_path):
    db = AsyncDB(tmp_path / "x.db", "t", _Thing)
    for i in range(3):
        await db.save(_Thing(id=f"r{i}", a__b=i), skip_errors=False)
    assert await db.aggregate(sum=["a__b"], having={"sum_a__b__gt": 2}) == [{"sum_a__b": 3}]
    assert await db.aggregate(sum=["a__b"], having={"sum_a__b__gt": 3}) == []
    assert await db.aggregate(sum=["a__b"], having={"sum_a__b": 3}) == [{"sum_a__b": 3}]
    with pytest.raises(ValueError, match="unknown operator"):
        await db.aggregate(sum=["a__b"], having={"sum_a__b__nope": 1})
    await db.close()


async def test_update_fields_takes_expressions_and_a_column_named_values(tmp_path):
    db = AsyncDB(tmp_path / "x.db", "t", _Thing)
    await db.save(_Thing(id="a", a__b=1), skip_errors=False)
    assert await db.update_fields("a", a__b=db.col("a__b") + 1)
    async with db.transaction() as conn:
        assert await db.update_fields("a", conn=conn, a__b=db.col("a__b") * 10)
    assert (await db.get_by_id("a")).a__b == 20
    assert not await db.update_fields("nope", a__b=db.col("a__b") + 1)
    assert await db.update_many({"a__b": 7}, values=0) == 1      # the column `values`
    assert (await db.get_by_id("a")).a__b == 7
    await db.close()
