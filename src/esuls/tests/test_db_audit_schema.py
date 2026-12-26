"""Schema and migrations: what the audit of 0.23.1 found (0.25.0).

A migration that rebuilt a parent table deleted its CASCADE children, one that
committed ran again at every request, one without `await` never ran; new
columns read None, constraints added later were never enforced, a second
declaration of a table decided its shape. The letters are the audit's.
"""
import asyncio
import sqlite3
import textwrap
from dataclasses import dataclass, field
from decimal import Decimal as D
from typing import List

import pytest
import sqlalchemy.exc as sa_exc
from loguru import logger

import esuls.db_cli as db_cli
from esuls.db_cli import AsyncDB, IdModel, discover_migrations


@pytest.fixture
def warnings_logged():
    seen = []
    handler = logger.add(lambda m: seen.append(str(m)), level="WARNING")
    yield seen
    logger.remove(handler)


def _q(path, sql):
    c = sqlite3.connect(path)
    try:
        return c.execute(sql).fetchall()
    finally:
        c.close()


def _migration(d, n, body, name="m"):
    m = d / "migrations"
    m.mkdir(exist_ok=True)
    (m / f"{n:03d}_{name}.py").write_text(
        "from sqlalchemy import text\n"
        f"version = {n}\ndescription = {name!r}\n"
        "async def upgrade(conn):\n" + textwrap.indent(textwrap.dedent(body), "    ") + "\n"
    )


async def _boot(path, *dbs):
    for db in dbs:
        await db.count()
    for db in dbs:
        await db.close()


# ─── A8: rebuilding a parent table in a migration ────────────────────────


@dataclass
class _Account(IdModel):
    name: str = ""


@dataclass
class _Entry(IdModel):
    account_id: str = field(default=None, metadata={
        "index": True, "foreign_key": "account.id", "on_delete": "CASCADE"})
    amount: int = 0


def _ledger(path):
    return AsyncDB(path, "account", _Account), AsyncDB(path, "entry", _Entry)


async def test_a8_rebuilding_a_parent_keeps_its_children(tmp_path):
    path = tmp_path / "app.db"
    accounts, entries = _ledger(path)
    await accounts.save(_Account(id="a1", name="x"), skip_errors=False)
    await entries.save_batch([_Entry(id=f"e{i}", account_id="a1") for i in range(3)])
    await accounts.close()
    await entries.close()
    _migration(tmp_path, 1, '''
        await conn.execute(text("CREATE TABLE account_new (id TEXT PRIMARY KEY NOT NULL, name TEXT)"))
        await conn.execute(text("INSERT INTO account_new SELECT id, name FROM account"))
        await conn.execute(text("DROP TABLE account"))
        await conn.execute(text("ALTER TABLE account_new RENAME TO account"))
    ''', "rebuild_account")
    accounts, entries = _ledger(path)
    assert await accounts.count() == 1
    assert await entries.count() == 3
    assert _q(path, "PRAGMA user_version") == [(1,)]
    # Foreign keys are back on after the migrations.
    with pytest.raises(sa_exc.IntegrityError):
        await entries.save(_Entry(id="orphan", account_id="nobody"), skip_errors=False)
    await accounts.close()
    await entries.close()


async def test_a8_a_migration_that_breaks_a_reference_is_rolled_back(tmp_path):
    path = tmp_path / "app.db"
    accounts, entries = _ledger(path)
    await accounts.save(_Account(id="a1"), skip_errors=False)
    await entries.save(_Entry(id="e1", account_id="a1"), skip_errors=False)
    await accounts.close()
    await entries.close()
    _migration(tmp_path, 1, 'await conn.execute(text("DELETE FROM account"))', "lose_parent")
    accounts, entries = _ledger(path)
    with pytest.raises(RuntimeError, match="broken foreign key"):
        await accounts.count()
    assert _q(path, "SELECT count(*) FROM account") == [(1,)]
    assert _q(path, "PRAGMA user_version") == [(0,)]
    await accounts.close()
    await entries.close()


# ─── A9: a migration may not end esuls's transaction ────────────────────


@dataclass
class _Cents(IdModel):
    cents: int = 0


@pytest.mark.parametrize("ending", [
    "await conn.commit()",
    'await conn.execute(text("COMMIT"))',
    "conn.rollback()",
])
async def test_a9_a_migration_that_commits_is_refused_not_repeated(tmp_path, ending):
    path = tmp_path / "app.db"
    db = AsyncDB(path, "account", _Cents)
    await db.save(_Cents(id="1", cents=5), skip_errors=False)
    await db.close()
    _migration(tmp_path, 1, f'await conn.execute(text("UPDATE account SET cents = cents * 100"))\n{ending}',
               "to_cents")
    db = AsyncDB(path, "account", _Cents)
    for _ in range(3):
        with pytest.raises(RuntimeError, match="may not"):
            await db.get_by_id("1")
        assert _q(path, "SELECT cents FROM account") == [(5,)]
    assert _q(path, "PRAGMA user_version") == [(0,)]
    await db.close()


# ─── B13: a new field's default on the rows already there ────────────────


@dataclass
class _V1(IdModel):
    balance: D = D("0")


@dataclass
class _V2(IdModel):
    balance: D = D("0")
    held: D = D("0.50")
    enabled: bool = True
    tags: List[str] = field(default_factory=list)
    note: str = "it's new"
    limit_cents: int = 100
    later: str = None


async def test_b13_old_rows_get_the_new_fields_default(tmp_path):
    path = tmp_path / "app.db"
    v1 = AsyncDB(path, "account", _V1)
    await v1.save(_V1(id="1", balance=D("5")), skip_errors=False)
    await v1.close()
    v2 = AsyncDB(path, "account", _V2, strict_schema=True)
    got = await v2.get_by_id("1")
    assert (got.held, got.enabled, got.tags, got.note, got.limit_cents, got.later) == (
        D("0.50"), True, [], "it's new", 100, None)
    assert [r.id for r in await v2.find(enabled=True)] == ["1"]
    assert got.balance - got.held == D("4.50")
    await v2.close()


# ─── B14: constraints declared on an existing table ──────────────────────


@dataclass
class _Parent(IdModel):
    n: str = ""


@dataclass
class _ChildV1(IdModel):
    parent_id: str = None


@dataclass
class _ChildV2(IdModel):
    parent_id: str = field(default=None, metadata={
        "index": True, "foreign_key": "parent.id", "on_delete": "CASCADE"})


async def test_b14_a_foreign_key_the_table_lacks_is_reported(tmp_path, warnings_logged):
    path = tmp_path / "app.db"
    await _boot(path, AsyncDB(path, "parent", _Parent), AsyncDB(path, "child", _ChildV1))
    parent, child = AsyncDB(path, "parent", _Parent), AsyncDB(path, "child", _ChildV2)
    await child.count()
    assert any("foreign key to parent.id" in w and "not enforced" in w for w in warnings_logged)
    await parent.close()
    await child.close()
    strict = AsyncDB(path, "child", _ChildV2, strict_schema=True)
    strict._file.opened.ready.discard(strict._db_key)
    with pytest.raises(RuntimeError, match="strict_schema"):
        await strict.count()
    await strict.close()


async def test_b14_a_not_null_the_table_lacks_is_reported(tmp_path, warnings_logged):
    @dataclass
    class _Loose(IdModel):
        code: str = ""

    @dataclass
    class _Required(IdModel):
        code: str = field(kw_only=True, metadata={"required": True})

    path = tmp_path / "app.db"
    await _boot(path, AsyncDB(path, "t", _Loose))
    strict = AsyncDB(path, "t", _Required, strict_schema=True)
    with pytest.raises(RuntimeError, match="strict_schema"):
        await strict.count()
    assert any("declared NOT NULL" in w for w in warnings_logged)
    await strict.close()


# ─── B15: two declarations of one table ──────────────────────────────────


@dataclass
class _Payment(IdModel):
    ref: str = field(default=None, metadata={"unique": True})
    cents: int = 0


@dataclass
class _PaymentRow(IdModel):          # a report's read model of the same table
    ref: str = None
    cents: int = 0


@pytest.mark.parametrize("model_first", [True, False])
async def test_b15_the_unique_index_exists_whatever_is_declared_last(tmp_path, model_first):
    path = tmp_path / "app.db"
    if model_first:
        pay, rows = AsyncDB(path, "payment", _Payment), AsyncDB(path, "payment", _PaymentRow)
    else:
        rows, pay = AsyncDB(path, "payment", _PaymentRow), AsyncDB(path, "payment", _Payment)
    for first in (rows, pay) if not model_first else (pay, rows):
        await first.count()
    await pay.save(_Payment(id="1", ref="R"), skip_errors=False)
    with pytest.raises(sa_exc.IntegrityError):
        await pay.save(_Payment(id="2", ref="R"), skip_errors=False)
    assert await rows.count() == 1
    await pay.close()
    await rows.close()


# ─── B17, C8: migrations run first ───────────────────────────────────────


@dataclass
class _TxV1(IdModel):
    amount: int = 0


@dataclass
class _TxV2(IdModel):
    amount_cents: int = 0


@dataclass
class _TxV3(IdModel):
    amount: int = 0
    email: str = None


@pytest.mark.parametrize("model, body", [
    (_TxV2, 'await conn.execute(text("ALTER TABLE tx RENAME COLUMN amount TO amount_cents"))'),
    (_TxV3, 'await conn.execute(text("ALTER TABLE tx ADD COLUMN email TEXT"))'),
], ids=["rename", "add"])
async def test_b17_a_migration_on_a_column_the_dataclass_has(tmp_path, model, body):
    path = tmp_path / "app.db"
    v1 = AsyncDB(path, "tx", _TxV1)
    await v1.save(_TxV1(id="a", amount=500), skip_errors=False)
    await v1.close()
    _migration(tmp_path, 1, body)
    for _ in range(2):
        db = AsyncDB(path, "tx", model)
        (row,) = await db.fetch_all()
        assert row.id == "a" and 500 in (getattr(row, "amount", None), getattr(row, "amount_cents", None))
        await db.close()
    assert _q(path, "PRAGMA user_version") == [(1,)]


async def test_c8_a_rebuilt_table_gets_its_indexes_back(tmp_path):
    path = tmp_path / "app.db"
    db = AsyncDB(path, "payment", _Payment)
    await db.save(_Payment(id="1", ref="R"), skip_errors=False)
    await db.close()
    _migration(tmp_path, 1, '''
        await conn.execute(text("CREATE TABLE payment_new (id TEXT PRIMARY KEY NOT NULL, ref TEXT, cents INTEGER)"))
        await conn.execute(text("INSERT INTO payment_new SELECT id, ref, cents FROM payment"))
        await conn.execute(text("DROP TABLE payment"))
        await conn.execute(text("ALTER TABLE payment_new RENAME TO payment"))
    ''', "rebuild")
    db = AsyncDB(path, "payment", _Payment)
    with pytest.raises(sa_exc.IntegrityError):
        await db.save(_Payment(id="2", ref="R"), skip_errors=False)
    assert await db.save(_Payment(id="3", ref="R", cents=7), on_conflict="ref", skip_errors=False)
    assert (await db.get_by_id("1")).cents == 7
    await db.close()


# ─── B18: migrations that were skipped without a word ────────────────────


@dataclass
class _Balance(IdModel):
    balance: int = 0


async def test_b18_a_migration_without_await_runs(tmp_path):
    path = tmp_path / "app.db"
    db = AsyncDB(path, "users", _Balance)
    await db.save(_Balance(id="a", balance=1000), skip_errors=False)
    await db.close()
    _migration(tmp_path, 1, 'conn.execute(text("UPDATE users SET balance = balance * 100"))\n'
                            'rows = conn.execute(text("SELECT count(*) FROM users")).scalar()\n'
                            'assert rows == 1', "cents")
    db = AsyncDB(path, "users", _Balance)
    assert (await db.get_by_id("a")).balance == 100000
    await db.close()


async def test_b18_file_names(tmp_path):
    _migration(tmp_path, 1, "pass", "one")
    _migration(tmp_path, 2, "pass", "units-to-cents")       # a hyphen: a migration too
    assert [m["source"] for m in discover_migrations(tmp_path / "migrations")] == [
        "001_one.py", "002_units-to-cents.py"]
    (tmp_path / "migrations" / "3-more.py").write_text("version = 3\n")
    with pytest.raises(ValueError, match="3-more.py"):
        discover_migrations(tmp_path / "migrations")
    (tmp_path / "migrations" / "helpers.py").unlink(missing_ok=True)


# ─── B19: migrations and connections from elsewhere ──────────────────────


@dataclass
class _T(IdModel):
    v: int = 0


async def test_b19_a_connection_of_another_file_is_refused(tmp_path):
    (tmp_path / "x").mkdir()
    (tmp_path / "y").mkdir()
    orders = AsyncDB(tmp_path / "x" / "a.db", "orders", _T)
    ledger = AsyncDB(tmp_path / "y" / "b.db", "ledger", _T)
    with pytest.raises(ValueError, match="two files"):
        async with orders.transaction() as conn:
            await orders.save(_T(id="1"), conn=conn)
            await ledger.save(_T(id="1", v=100), conn=conn)
    assert await orders.count() == 0
    assert _q(tmp_path / "x" / "a.db", "SELECT name FROM sqlite_master WHERE name = 'ledger'") == []
    await orders.close()
    await ledger.close()


async def test_b19_a_migration_never_runs_inside_a_callers_transaction(tmp_path):
    path = tmp_path / "a.db"

    @dataclass
    class _B(IdModel):
        euros: int = 0

    a, b = AsyncDB(path, "a", _T), AsyncDB(path, "b", _B)
    await a.save(_T(id="1"), skip_errors=False)
    await b.save(_B(id="1", euros=7), skip_errors=False)
    await a.close()
    await b.close()
    a, b = AsyncDB(path, "a", _T), AsyncDB(path, "b", _B)
    await a.count()
    # Deployed while the process runs: it fails, and must not run in a request.
    _migration(tmp_path, 1, 'await conn.execute(text("UPDATE b SET euros = euros * 100"))\n'
                            'await conn.execute(text("UPDATE b SET note = 1"))', "cents")
    async with a.transaction() as conn:
        await a.save(_T(id="r"), conn=conn)
        await b.save(_B(id="r", euros=1), conn=conn)
    assert _q(path, "SELECT id, euros FROM b ORDER BY id") == [("1", 7), ("r", 1)]
    assert _q(path, "PRAGMA user_version") == [(0,)]
    await a.close()
    await b.close()


# ─── C9: index names are per database ────────────────────────────────────


@dataclass
class _User(IdModel):
    group_code: str = field(default=None, metadata={"unique": True})


@dataclass
class _GroupV1(IdModel):
    code: str = None


@dataclass
class _GroupV2(IdModel):
    code: str = field(default=None, metadata={"unique": True})


@pytest.mark.parametrize("existing", [True, False], ids=["added later", "new file"])
async def test_c9_two_tables_whose_index_names_would_clash(tmp_path, existing):
    path = tmp_path / "a.db"
    if existing:
        await _boot(path, AsyncDB(path, "user", _User), AsyncDB(path, "user_group", _GroupV1))
    users, groups = AsyncDB(path, "user", _User), AsyncDB(path, "user_group", _GroupV2)
    await users.save(_User(id="1", group_code="x"), skip_errors=False)
    await groups.save(_GroupV2(id="1", code="dup"), skip_errors=False)
    with pytest.raises(sa_exc.IntegrityError):
        await groups.save(_GroupV2(id="2", code="dup"), skip_errors=False)
    with pytest.raises(sa_exc.IntegrityError):
        await users.save(_User(id="2", group_code="x"), skip_errors=False)
    await users.close()
    await groups.close()


async def test_c9_an_equivalent_index_under_another_name_is_enough(tmp_path):
    """Made by a migration or by hand: no second index for the same columns."""
    @dataclass
    class _Plain(IdModel):
        email: str = None

    @dataclass
    class _Unique(IdModel):
        email: str = field(default=None, metadata={"unique": True})

    path = tmp_path / "a.db"
    await _boot(path, AsyncDB(path, "t", _Plain))
    _q(path, "SELECT 1")
    c = sqlite3.connect(path)
    c.execute("CREATE UNIQUE INDEX email_by_hand ON t(email)")
    c.commit()
    c.close()
    await _boot(path, AsyncDB(path, "t", _Unique))
    assert _q(path, "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = 't' "
                    "AND sql IS NOT NULL") == [("email_by_hand",)]
