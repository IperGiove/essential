"""The default of a column that esuls changes in the definition of the table. The rows that were
there before the column do not store it, and read it from the definition: they are written first,
or they changed with it, and the indexes did not."""
import contextlib
import enum
import sqlite3
import uuid
from dataclasses import field, make_dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import NewType

import pytest
from loguru import logger

import esuls.db_cli as db_cli
from esuls.db_cli import AsyncDB, IdModel


class Level(enum.Enum):
    LOW = "low"


# A type: its value, as it was written in the default, as it is now.
TYPES = {
    "bool": (bool, True, "true", 1),
    "False": (bool, False, "false", 0),
    "bool, an alias": (NewType("Flag", bool), True, "true", 1),
    "Decimal": (NewType("Money", Decimal), Decimal("9.50"), '"9.50"', "9.50"),
    "datetime": (NewType("Stamp", datetime), datetime(2026, 1, 1, 9, tzinfo=UTC),
                 '"2026-01-01T09:00:00+00:00"', "2026-01-01T09:00:00+00:00"),
    "date": (NewType("Day", date), date(2026, 1, 1), '"2026-01-01"', "2026-01-01"),
    "time": (NewType("Clock", time), time(9, 5), '"09:05:00"', "09:05:00"),
    "UUID": (NewType("Uid", uuid.UUID), uuid.UUID(int=1), f'"{uuid.UUID(int=1)}"', str(uuid.UUID(int=1))),
    "bytes": (NewType("Blob", bytes), b"\0\xff", '"b64:AP8="', b"\0\xff"),
    "Enum": (NewType("Kind", Level), Level.LOW, '"low"', "low"),
    # The quotes may be of the text itself: the rows keep them.
    "str": (NewType("Code", str), "EUR", '"EUR"', "EUR"),
}
# How each kind is treated: rewritten in SQL, by its type, left as it is.
KINDS = {name: TYPES[name] for name in ("bool", "Decimal", "str")}
each_kind = pytest.mark.parametrize("type_, value, old, now", KINDS.values(), ids=KINDS)


@pytest.fixture
def path(tmp_path):
    return tmp_path / "a.db"


@pytest.fixture
def said():
    """The warnings and the errors in the log, without those on the class."""
    lines = []
    handler = logger.add(lambda line: lines.append(line.record["message"]), level="WARNING",
                         filter=lambda record: "schema drift" not in record["message"])
    yield lines
    logger.remove(handler)


@pytest.fixture
def ran(monkeypatch):
    """The SQL that esuls runs on its writer."""
    ran, real = [], db_cli._register_decimal_sql

    def _traced(dbapi):
        real(dbapi)
        dbapi.set_trace_callback(ran.append)
    monkeypatch.setattr(db_cli, "_register_decimal_sql", _traced)
    return ran


def _run(path, *statements):
    """On a connection of its own; the rows of the last."""
    with contextlib.closing(sqlite3.connect(path, isolation_level=None)) as conn:
        for sql in statements:
            rows = conn.execute(sql).fetchall()
    return rows


def _added(path, old, *more, listed=False, rows=5):
    """A table with rows older than its column `v`, in a file whose list of the columns that may
    hold JSON has no `v`: it was added since, or a class that declares the type itself used it."""
    _run(path, "CREATE TABLE t (id TEXT NOT NULL PRIMARY KEY, k TEXT)",
         f"INSERT INTO t WITH RECURSIVE n(i) AS (SELECT 0 UNION ALL SELECT i + 1 FROM n WHERE i < {rows - 1}) "
         "SELECT i, i FROM n",
         f"ALTER TABLE t ADD COLUMN \"v\" TEXT DEFAULT '{old}'",
         "CREATE TABLE _esuls_old_json (tbl TEXT NOT NULL COLLATE NOCASE, col TEXT NOT NULL "
         "COLLATE NOCASE, PRIMARY KEY (tbl, col)) WITHOUT ROWID",
         *(["INSERT INTO _esuls_old_json VALUES ('t', 'v'), ('parent', 'v'), ('child', 'v')"] if listed else []), *more)


def _class(type_, value):
    return make_dataclass("Row", [("k", str, ""), ("v", type_ | None, value)], bases=(IdModel,))


def _is_sound(path):
    assert _run(path, "PRAGMA integrity_check") == [("ok",)]
    assert _run(path, "PRAGMA foreign_key_check") == []


def _default(path):
    return next(row[4] for row in _run(path, "PRAGMA table_info(t)") if row[1] == "v")


# ─── the rows are written first ──────────────────────────────────────────

USES = {
    "nothing": [],
    "an index": ["CREATE INDEX i ON t (v)"],
    "a UNIQUE of two": ["CREATE UNIQUE INDEX i ON t (k, v)"],
    "a partial index": ["CREATE INDEX i ON t (k) WHERE v = '{old}'", "CREATE INDEX j ON t (v) WHERE v <> ''"],
    "an index on an expression": ["CREATE INDEX i ON t (upper(v))"],
    "a generated column": ["ALTER TABLE t ADD COLUMN g TEXT GENERATED ALWAYS AS (v || '!') VIRTUAL",
                           "CREATE INDEX i ON t (g)"],
    "a trigger": ["CREATE TABLE changes (v)",
                  "CREATE TRIGGER i AFTER UPDATE ON t BEGIN INSERT INTO changes VALUES (new.v); END"],
    "a foreign key of it": ["CREATE TABLE parent (v TEXT PRIMARY KEY)", "INSERT INTO parent VALUES ('{old}')",
                            "PRAGMA writable_schema=ON",
                            "UPDATE sqlite_master SET sql = substr(sql, 1, length(sql) - 1) || "
                            "', FOREIGN KEY (v) REFERENCES parent (v))' WHERE name = 't'",
                            "PRAGMA writable_schema=RESET", "CREATE INDEX i ON t (v)"],
    "a foreign key to it": ["DELETE FROM t WHERE id BETWEEN '1' AND '9'", "CREATE UNIQUE INDEX i ON t (v)",
                            "CREATE TABLE child (v TEXT REFERENCES t (v) ON UPDATE SET NULL)",
                            "INSERT INTO child VALUES ('{old}')"],
}


@pytest.mark.parametrize("name, use, listed", [
    *((name, use, False) for use in USES for name in KINDS),
    *((name, "an index", False) for name in TYPES if name not in KINDS),
    *((name, "an index", True) for name in KINDS)])
async def test_a_row_older_than_the_column(path, name, use, listed):
    type_, value, old, now = TYPES[name]
    use = USES[use]
    _added(path, old, "INSERT INTO t (id, k, v) VALUES ('null', '', NULL)",
           *(sql.format(old=old) for sql in use), listed=listed)
    older = _run(path, "SELECT count(*) FROM t")[0][0] - 1
    # As it was read: of a `str`, on the list all the texts in quotes are old ones.
    was = old if type(value) is str and not listed else value
    Row = _class(type_, value)
    async with AsyncDB(path, "t", Row) as db:
        # At the first call, not once the check in the background has ended.
        assert await db.count(v=was) == older
        assert [r.v for r in await db.find(order_by="id")] == [was] * older + [None]
        _is_sound(path)
        assert _run(path, "SELECT DISTINCT v FROM t NOT INDEXED WHERE v IS NOT NULL") == [
            (old if was != value else str(now) if type(now) is int else now,)]
        if use is USES["a foreign key to it"]:
            assert _run(path, "SELECT v FROM child JOIN t USING (v)") != []
            return
        # What a class without the field writes. With the quotes if those of the parent stay.
        _run(path, "INSERT INTO t (id, k) VALUES ('new', 'new')")
        wrote = was if use is USES["a foreign key of it"] else value
        assert (await db.get_by_id("new")).v == wrote
        assert "new" in [r.id for r in await db.find(v=wrote)]
        assert await db.delete("0") is True
    if "CREATE TABLE changes (v)" in use:
        assert _run(path, "SELECT * FROM changes") == []
    _is_sound(path)


async def test_the_quotes_of_a_text_go_as_the_guide_says(path, said):
    """Not by themselves: they may be of the text. The column is not on the list, as when 0.29 or
    later found it declared `str`."""
    type_, value, old, _ = TYPES["str"]
    _added(path, old, "CREATE INDEX i ON t (v)")
    async with AsyncDB(path, "t", _class(type_, value)) as db:
        assert (await db.count(v=old), await db.count(v=value)) == (5, 0) and said == []
        _run(path, """UPDATE t SET v = 'EUR' WHERE v = '"EUR"'""")
        assert (await db.count(v=old), await db.count(v=value)) == (0, 5)
        assert [r.v for r in await db.find()] == [value] * 5
    _is_sound(path)


@each_kind
async def test_a_value_that_a_unique_holds_already(path, said, type_, value, old, now):
    """The row stays as it is, and so does what it reads: it had changed under the index, to
    the same as another."""
    other = f"X'{now.hex()}'" if type(now) is bytes else f"'{now}'"
    _added(path, old, "CREATE UNIQUE INDEX i ON t (k, v)", f"INSERT INTO t VALUES ('other', '0', {other})")
    async with AsyncDB(path, "t", _class(type_, value)) as db:
        assert await db.count() == 6
        if type_ is bool:               # one is left, not all
            assert await db.count(v=value) == 5
        await db._datetimes_fixed if db._datetimes_fixed else None
    _is_sound(path)
    assert _default(path) != f"'{old}'"
    assert _run(path, "SELECT v FROM t NOT INDEXED WHERE id = '0'") == [(old,)]
    assert _run(path, "SELECT count(*) FROM t NOT INDEXED WHERE v = '" + old + "'") == [
        (5 if type(value) is str else 1,)]


@pytest.mark.parametrize("clause", ["REPLACE", "IGNORE", "FAIL", "ROLLBACK"])
async def test_the_conflict_clause_of_a_table_takes_no_row(path, clause):
    """An UPDATE without an OR follows it: REPLACE deleted the other row, ROLLBACK undid the
    caller's block. In all that esuls rewrites: a default, old JSON, dates not in UTC."""
    values = {**KINDS, "datetime": (datetime, datetime(2026, 1, 1, 9, tzinfo=UTC),
                                    "2026-01-01T10:00:00+01:00", "2026-01-01T09:00:00+00:00")}
    rows, tables = {}, {}
    _run(path, "CREATE TABLE _esuls_old_json (tbl TEXT, col TEXT)")
    for name, (type_, value, old, now) in values.items():
        for n, constraint in enumerate([
                f"\"v\" TEXT DEFAULT '{old}', UNIQUE (k, v) ON CONFLICT {clause}",
                f"\"v\" TEXT DEFAULT '{old}', CHECK (v <> '{now}' OR k <> 'x') ON CONFLICT {clause}",
                f"\"v\" TEXT NOT NULL ON CONFLICT {clause} DEFAULT '{old}', UNIQUE (k, v) ON CONFLICT {clause}"]):
            table = f"{name}_{n}"
            rows[table] = [("a", "x", old), ("b", "y" if n == 1 else "x", str(now)), ("c", "z", old)]
            tables[table] = _class(type_, value)
            _run(path, f"CREATE TABLE {table} (id TEXT NOT NULL ON CONFLICT {clause} PRIMARY KEY "
                 f"ON CONFLICT {clause}, k TEXT NOT NULL ON CONFLICT {clause}, {constraint})",
                 *(f"INSERT INTO {table} VALUES {row}" for row in rows[table]))
    Other = _class(int, 0)
    async with contextlib.AsyncExitStack() as stack:
        other = await stack.enter_async_context(AsyncDB(path, "other", Other))
        dbs = [await stack.enter_async_context(AsyncDB(path, table, Row)) for table, Row in tables.items()]
        async with other.transaction() as conn:
            await other.save(Other("1"), conn=conn)
            for db in dbs:
                await db.count()
        for db in dbs:
            await db.count()
            if db._datetimes_fixed:
                await db._datetimes_fixed
        assert await other.count() == 1
    for table, before in rows.items():
        left = _run(path, f"SELECT id, k, v FROM {table} NOT INDEXED ORDER BY id")
        assert left[:2] == before[:2] and [row[:2] for row in left] == [row[:2] for row in before], table
    _is_sound(path)


async def test_the_sql_that_a_warning_suggests_takes_no_row(path, said):
    _run(path, 'CREATE TABLE t (id TEXT NOT NULL PRIMARY KEY, k TEXT, "v" TEXT, UNIQUE (v) ON CONFLICT REPLACE)',
         """INSERT INTO t VALUES ('a', '', '"x"'), ('b', '', 'x'), ('c', '', 'y'), ('d', '', 'z')""",
         "CREATE TABLE _esuls_old_json (tbl TEXT, col TEXT)", "INSERT INTO _esuls_old_json VALUES ('t', 'v')")
    async with AsyncDB(path, "t", _class(NewType("Code", str), "")) as db:
        assert await db.count() == 4
    sql = next(line for line in said if "If they are JSON: " in line).split("If they are JSON: ")[1]
    with pytest.raises(sqlite3.IntegrityError):
        _run(path, sql)
    assert _run(path, "SELECT count(*) FROM t") == [(4,)]


with_checks = pytest.mark.skipif(sqlite3.sqlite_version_info < (3, 53), reason="SQLite adds no CHECK to a table")


@with_checks
@pytest.mark.parametrize("check", [
    "v IN ('true', 'x') AND k IS NOT NULL", "k IS NULL OR v IN ('true', 'false')", "v = 'true' OR k <> '3'"])
async def test_a_check_that_refuses_the_new_default(path, said, check):
    """For a `bool`, on the rows there are: the CHECK of when it was a `str`. A class without the
    field writes the default, and could write no more."""
    _added(path, "true", "CREATE INDEX i ON t (v)", f"ALTER TABLE t ADD CONSTRAINT old CHECK ({check})")
    Row = _class(bool, True)
    async with AsyncDB(path, "t", Row) as db:
        assert await db.count() == 5
        await db._datetimes_fixed
        assert ("true",) in _run(path, "SELECT v FROM t NOT INDEXED")
        assert all(row.v is True for row in await db.find())
    assert _default(path) == "'true'"
    assert "DEFAULT 'true' left as it is: CHECK constraint failed: " in said[0] and "UNIQUE index" not in " ".join(said)
    _run(path, "INSERT INTO t (id, k) VALUES ('new', '3')")
    _is_sound(path)
    _run(path, "ALTER TABLE t DROP CONSTRAINT old")
    async with AsyncDB(path, "t", Row) as db:
        assert await db.count(v=True) == 6
    assert _default(path) == "1"
    _is_sound(path)


@with_checks
@pytest.mark.parametrize("name, rows", [("bool", 0), ("Decimal", 0), ("Decimal", 5), ("str", 5)])
async def test_a_check_is_not_looked_at_for_the_others(path, said, name, rows):
    type_, value, old, now = TYPES[name]
    _added(path, old, "CREATE INDEX i ON t (v)", f"ALTER TABLE t ADD CHECK (v IN ('{old}', 'x'))",
           *([] if rows else ["DELETE FROM t"]))
    async with AsyncDB(path, "t", _class(type_, value)) as db:
        assert len(await db.find()) == rows
        if db._datetimes_fixed:
            await db._datetimes_fixed
    assert _default(path) in ("1", "'9.50'", "'EUR'")
    assert "UNIQUE index" not in " ".join(said)
    assert _run(path, "SELECT DISTINCT v FROM t NOT INDEXED") == [(old,)] * bool(rows)
    _is_sound(path)


@with_checks
@pytest.mark.parametrize("check", [
    "v IN (0, 1, 'true')", "k IS NOT NULL AND v <> ''", "rowid > 0", "json_extract(coalesce(k, 'x{'), '$') < 9"])
async def test_a_check_that_takes_it(path, check):
    _added(path, "true", "CREATE INDEX i ON t (v)", f"ALTER TABLE t ADD CHECK ({check})")
    async with AsyncDB(path, "t", _class(bool, True)) as db:
        assert await db.count(v=True) == 5
    assert _default(path) == "1"
    _is_sound(path)


@pytest.mark.parametrize("name", ["bool", "Decimal", "str"])
async def test_rows_that_cannot_be_written(path, said, name):
    """For an index that uses a function of the caller's: the default stays, with the index."""
    type_, value, old, _ = TYPES[name]
    _added(path, old)

    def _index(*statements):
        with contextlib.closing(sqlite3.connect(path)) as conn:
            conn.create_function("mine", 1, lambda v: v, deterministic=True)
            rows = [conn.execute(sql).fetchall() for sql in statements]
            conn.commit()
        return rows[-1]
    _index("CREATE INDEX i ON t (mine(v))")
    async with AsyncDB(path, "t", _class(type_, value)) as db:
        assert await db.count() == 5
    assert _default(path) == f"'{old}'" and "unknown function: mine()" in said[0]
    assert _index("PRAGMA integrity_check") == [("ok",)]


async def test_a_use_that_is_refused_changes_nothing(path):
    _added(path, "true", "CREATE INDEX i ON t (v)")
    def _file():
        return (_run(path, "SELECT * FROM t"),
                _run(path, "SELECT sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_stat%'"))
    before = _file()
    async with AsyncDB(path, "t", _class(bool, True), strict_schema=True) as db:
        with pytest.raises(RuntimeError, match="strict_schema"):
            await db.count()
    assert _file() == before
    _is_sound(path)


async def test_the_first_use_in_a_block_that_is_undone(path):
    _added(path, "true", "CREATE INDEX i ON t (v)")
    Row = _class(bool, True)
    async with AsyncDB(path, "other", _class(int, 0)) as other, AsyncDB(path, "t", Row) as db:
        with pytest.raises(ZeroDivisionError):
            async with other.transaction():
                assert await db.count(v=True) == 5
                raise ZeroDivisionError
        assert _default(path) == "'true'"
        assert await db.count(v=True) == 5
    _is_sound(path)


async def test_a_default_that_esuls_did_not_write_so(path, ran):
    """Left as it is, and no row is written for it, at any start."""
    _run(path, "CREATE TABLE t (id TEXT NOT NULL PRIMARY KEY, k TEXT, v TEXT DEFAULT 'true')",
         "INSERT INTO t VALUES ('0', '', '1')", "CREATE TABLE _esuls_old_json (tbl TEXT, col TEXT)")
    async with AsyncDB(path, "t", _class(bool, True)) as db:
        assert await db.count(v=True) == 1
    assert _default(path) == "'true'"
    assert ran and not [sql for sql in ran if sql.startswith("UPDATE")]


async def test_the_next_start_writes_nothing(path, ran):
    _added(path, "true", "CREATE INDEX i ON t (v)", "INSERT INTO t VALUES ('n', '0', NULL)")
    writes = []
    for _ in range(3):
        ran.clear()
        async with AsyncDB(path, "t", _class(bool, True)) as db:
            assert await db.count(v=True) == 5
            await db._datetimes_fixed
        writes.append(sum(sql.startswith(("UPDATE", "SAVEPOINT", "REINDEX")) for sql in ran))
    assert writes[0] > 0 and writes[1:] == [0, 0]


# ─── a file that 0.32 to 0.36 have left with a wrong index ───────────────

def _hit(path, *more, old="true", new="1", unique=False, rows=5):
    """As they changed the default: nothing else."""
    _added(path, old, f"CREATE {'UNIQUE INDEX i ON t (k, v)' if unique else 'INDEX i ON t (v)'}", *more,
           "PRAGMA writable_schema=ON",
           f"""UPDATE sqlite_master SET sql = replace(sql, 'DEFAULT ''{old}''', 'DEFAULT {new}')
               WHERE name = 't'""", "PRAGMA writable_schema=RESET", rows=rows)
    assert _run(path, "PRAGMA integrity_check") != [("ok",)]


@pytest.mark.parametrize("rows", [5, 3000])
@pytest.mark.parametrize("later", [[], ["INSERT INTO t VALUES ('a', 'a', 'true'), ('b', 'b', 'false')"]],
                         ids=["", "and values still to convert"])
async def test_the_index_of_a_file_already_hit(path, said, rows, later):
    """`count(v=True)` was 0, a delete raised "database disk image is malformed". The values are right:
    only the index is made again, as the check of each start finds in it what no row has."""
    _hit(path, *later, rows=rows)
    async with AsyncDB(path, "t", _class(bool, True)) as db:
        await db.count()
        await db._datetimes_fixed
        assert await db.count(v=True) == rows + bool(later)
        assert await db.count(v=False) == bool(later)
        assert await db.delete("0") is True
    _is_sound(path)
    assert not said


async def test_a_file_already_hit_with_duplicates_under_a_unique(path, said):
    """Which row to keep is not for esuls to say."""
    _hit(path, "INSERT INTO t VALUES ('other', '0', '1')", unique=True)
    async with AsyncDB(path, "t", _class(bool, True)) as db:
        await db.count()
        assert await db._datetimes_fixed == 0
        assert [r.v for r in await db.find()] == [True] * 6
    assert len(said) == 1 and "UNIQUE constraint failed: t.k, t.v" in said[0] and "#from-0360" in said[0]
    # As the guide says.
    _run(path, "DROP INDEX i", "REINDEX", "DELETE FROM t WHERE id = 'other'")
    Row = _class(bool, True)
    Row.__unique_together__ = [("k", "v")]
    async with AsyncDB(path, "t", Row) as db:
        assert await db.count(v=True) == 5
    assert len(_run(path, "PRAGMA index_list(t)")) == 2
    _is_sound(path)


async def test_the_index_of_a_str_already_hit_is_for_its_owner(path):
    """Nothing looks at the texts of a `str` at each start."""
    _hit(path, old='"EUR"', new="''EUR''")
    async with AsyncDB(path, "t", _class(TYPES["str"][0], "EUR")) as db:
        await db.count()
    assert _run(path, "PRAGMA integrity_check") != [("ok",)]
    _run(path, "REINDEX")
    async with AsyncDB(path, "t", _class(TYPES["str"][0], "EUR")) as db:
        assert await db.count(v="EUR") == 5
    _is_sound(path)


async def test_values_that_an_index_has_right_are_converted_without_a_reindex(path, ran):
    _added(path, "true", "CREATE INDEX i ON t (v)")
    Row = _class(bool, True)
    async with AsyncDB(path, "t", Row) as db:
        await db.count()
    _run(path, "INSERT INTO t VALUES ('a', 'a', 'true')")
    async with AsyncDB(path, "t", Row) as db:
        await db.count()
        assert await db._datetimes_fixed == 1
        assert await db.count(v=True) == 6
    assert not [sql for sql in ran if sql.startswith("REINDEX")]
    _is_sound(path)
