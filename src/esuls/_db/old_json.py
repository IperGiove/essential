"""Values written as JSON text by esuls up to 0.28, and dates not in UTC: how they
are recognised and converted.
"""
import asyncio
import base64
import collections
import concurrent.futures
import contextlib
import re
import sqlite3
import threading
import urllib.parse
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING, Any

import sqlalchemy.exc as sa_exc
from loguru import logger
from sqlalchemy import Column, Table
from sqlalchemy.engine import Connection, Dialect

from .common import _B64_PREFIX
from .connections import _dbapi_of
from .tables import _checks_written
from .threads import _own_thread_to_the_end
from .values import _unquoted

if TYPE_CHECKING:
    from .files import _Opened


# What the last `close()` waits for them before it stops them.
_DATES_GRACE = 0.02


class _Look:
    """Which of some queries find a row, and for those the answer to another: read in a
    thread, on a connection of its own.

    So it outlives the loop that asked, in a program with one `asyncio.run()` per
    operation, and `close()` can end it: SQLite interrupts a query.
    """

    def __init__(self, path: str, queries: list[tuple[Any, str, str]]) -> None:
        self.path, self.queries = path, queries
        self.found: concurrent.futures.Future = concurrent.futures.Future()
        self.stopped = False
        self.dbapi: sqlite3.Connection | None = None
        self.thread = threading.Thread(target=self._run, name="esuls-look")
        self.thread.start()

    def _run(self) -> None:
        self.found.set_running_or_notify_cancel()
        try:
            self.found.set_result(self._find())
        except BaseException as e:
            self.found.set_exception(e)

    def _find(self) -> list:
        uri = "file:" + urllib.parse.quote(self.path) + "?mode=rw"
        dbapi = self.dbapi = sqlite3.connect(
            uri, uri=True, timeout=30.0, isolation_level=None, check_same_thread=False)
        try:
            dbapi.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
            out = []
            for what, sql, more in self.queries:
                if self.stopped:
                    break
                if dbapi.execute(sql).fetchone() is not None:
                    out.append((what, dbapi.execute(more).fetchone()[0]))
            return out
        finally:
            dbapi.close()

    def stop(self) -> None:
        """End it, and wait until its connection is closed. In a thread."""
        self.stopped = True
        while self.thread.is_alive():
            if self.dbapi is not None:
                with contextlib.suppress(sqlite3.Error):    # closed already
                    self.dbapi.interrupt()
            self.thread.join(0.01)


async def _end_date_checks(opened: _Opened) -> None:
    """Before the last `close()`: nothing of them may use the file after it.
    They get a moment first: in a program that opens, writes and closes they
    would never finish."""
    here = asyncio.get_running_loop()
    tasks = []
    for table in list(opened.dates_tasks):
        ref = opened.dates_tasks.pop(table, None)
        task = None if ref is None else ref()
        if task is not None and not task.done():
            tasks.append(task)
    mine = {t for t in tasks if t.get_loop() is here}
    if mine:
        _, mine = await asyncio.wait(mine, timeout=_DATES_GRACE)
    for task in tasks:
        if task.get_loop() is not here:
            # Not waited for: its loop may never run again, and one that is
            # closed refused, with the file left open.
            with contextlib.suppress(RuntimeError):
                task.get_loop().call_soon_threadsafe(task.cancel)
    for task in mine:
        task.cancel()
    for table in list(opened.dates_looks):
        look = opened.dates_looks.pop(table, None)
        if look is not None:
            look.stopped = True
            if look.thread.is_alive():
                await _own_thread_to_the_end(look.stop)
    if mine:
        await asyncio.wait(mine)


def _old_json_where(c: str, kind: str) -> str:
    """SQL: the rows of column `c` an older esuls wrote as JSON (`_was_json_until_0_28`)."""
    q = f'"{c}"'
    if kind == "bool":
        return f"{q} IN ('true', 'false')"
    if kind == "bytes":
        return f"typeof({q}) = 'text' AND {q} GLOB '\"b64:*'"
    # Valid JSON that begins with a quote is a string. Not by `json_type`: it
    # raises on what is not JSON, and AND does not keep its order.
    return f"typeof({q}) = 'text' AND {q} GLOB '\"*' AND json_valid({q})"


def _from_old_json(kind: str, sa_type: Any, dialect: Dialect) -> Callable[[Any], Any]:
    """A function for SQL: a value an older esuls wrote as JSON, as the column
    stores it now; anything else, and what the type cannot read, as it is."""
    def _native(value: Any) -> Any:
        if kind == "bool":
            return {"true": 1, "false": 0}.get(value, value)
        plain = _unquoted(value)
        if plain is value:
            return value
        try:
            if kind == "str":
                plain.encode()          # half a surrogate pair: not text to SQLite
                return plain
            if kind == "bytes":
                if not plain.startswith(_B64_PREFIX):
                    return value
                return base64.b64decode(plain[len(_B64_PREFIX):])
            read = sa_type.process_result_value(plain, dialect)
            return value if type(read) is str else sa_type.process_bind_param(read, dialect)
        except (ValueError, ArithmeticError, TypeError, AttributeError):
            return value
    return _native


# Which columns may still hold what esuls up to 0.28 wrote as JSON, in a table of the
# file itself: every column there was when the table was made, less those looked at
# since. The values of a str column cannot tell: '"abc"' is JSON, and text too. A column
# that is not in it is never rewritten.
#
# Made only in files where some class has such an alias.
_OLD_JSON = "_esuls_old_json"


def _has_old_json_list(conn: Connection) -> bool:
    return conn.exec_driver_sql(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (_OLD_JSON,)
    ).first() is not None


def _list_old_json(conn: Connection) -> None:
    """Make `_OLD_JSON`, with every column there is now."""
    conn.exec_driver_sql(
        f'CREATE TABLE "{_OLD_JSON}" (tbl TEXT NOT NULL COLLATE NOCASE, '
        f'col TEXT NOT NULL COLLATE NOCASE, PRIMARY KEY (tbl, col)) WITHOUT ROWID')
    conn.exec_driver_sql(
        f'INSERT INTO "{_OLD_JSON}" SELECT m.name, c.name '
        f"FROM sqlite_master m, pragma_table_info(m.name) c "
        f"WHERE m.type = 'table' AND m.name NOT LIKE 'sqlite\\_%' ESCAPE '\\' "
        f"AND m.sql NOT LIKE 'CREATE VIRTUAL%' AND m.name <> ?", (_OLD_JSON,))


def _aliases_of(table: Table) -> dict[str, tuple[str, Any]]:
    """The columns an older esuls stored as JSON: name -> (kind, type)."""
    return {c.name: (c.info["esuls_was_json"], c.type)
            for c in table.columns if c.info.get("esuls_was_json")}


def _keeps_text(declared: str) -> bool:
    """Whether a column declared so stores text as it is (SQLite's affinities)."""
    t = declared.upper()
    return "INT" not in t and (
        not t or any(k in t for k in ("CHAR", "CLOB", "TEXT", "BLOB")))


@contextlib.contextmanager
def _keys_and_triggers_off(dbapi: sqlite3.Connection) -> Iterator[None]:
    """For rewriting a value as itself, in a transaction. A key and the rows
    that refer to it change one after the other, which SQLite refused at every
    start, or answered with ON UPDATE SET NULL; and a trigger would count it as
    a change of the user's."""
    flags = (sqlite3.SQLITE_DBCONFIG_ENABLE_FKEY, sqlite3.SQLITE_DBCONFIG_ENABLE_TRIGGER)
    were = [dbapi.getconfig(flag) for flag in flags]
    try:
        for flag in flags:
            dbapi.setconfig(flag, False)
        yield
    finally:
        for flag, on in zip(flags, were):
            dbapi.setconfig(flag, on)


def _linked_columns(conn: Connection) -> dict[tuple[str, str], set[tuple[str, str]]]:
    """Each column in a foreign key -> those it refers to or is referred to by."""
    links: dict = collections.defaultdict(set)
    for table, col, parent, to in conn.exec_driver_sql(
        'SELECT m.name, f."from", f."table", coalesce(f."to", (SELECT c.name FROM '
        'pragma_table_info(f."table") c WHERE c.pk = f.seq + 1)) '
        "FROM sqlite_master m, pragma_foreign_key_list(m.name) f "
        "WHERE m.type = 'table' AND m.sql NOT LIKE 'CREATE VIRTUAL%'"
    ).fetchall():
        if to is not None:
            a, b = (table.lower(), col.lower()), (parent.lower(), to.lower())
            links[a].add(b)
            links[b].add(a)
    return links


def _convert_old_json(conn: Connection, wanted: dict[tuple[str, str], tuple[str, Any]],
                      pending: set | None = None) -> int:
    """Rewrite as native what an older esuls wrote as JSON in the columns `wanted`,
    (table, column) -> (kind, type), and in those tied to them by foreign keys:
    together, or the references break. `pending`: the columns that may hold JSON at
    all (`_OLD_JSON`); those settled here are taken out of it. A value the type
    cannot read, or a UNIQUE index already holds, stays. Returns how many were
    rewritten."""
    dbapi = _dbapi_of(conn)
    live = {(t.lower(), c.lower()): (t, c, ddl or "") for t, c, ddl in conn.exec_driver_sql(
        "SELECT m.name, c.name, c.type FROM sqlite_master m, pragma_table_info(m.name) c "
        "WHERE m.type = 'table' AND m.sql NOT LIKE 'CREATE VIRTUAL%'").fetchall()}
    links = _linked_columns(conn)
    total, seen = 0, set()
    for first, (kind, sa_type) in wanted.items():
        group, todo = [], [first]
        while todo:
            key = todo.pop()
            if key in seen or (pending is not None and key not in pending):
                continue
            if key not in live:
                if pending is not None:     # dropped since: the next one is new
                    pending.discard(key)
                continue
            seen.add(key)
            group.append(live[key])
            todo.extend(links.get(key, ()))
        if not group:
            continue
        keys = {(t.lower(), c.lower()) for t, c, _ in group}
        counts = [conn.exec_driver_sql(
            f'SELECT count("{c}"), count(CASE WHEN {_old_json_where(c, kind)} THEN 1 END) '
            f'FROM "{t}"').one() for t, c, _ in group]
        values, quoted = sum(n for n, _ in counts), sum(q for _, q in counts)
        if not quoted:
            if pending is not None:
                pending -= keys
            continue
        names = ", ".join(f"{t}.{c}" for t, c, _ in group)
        bad = [f"{t}.{c} ({ddl})" for t, c, ddl in group if not _keeps_text(ddl)]
        if bad and kind not in ("bool", "bytes"):
            logger.error(
                f"{names}: {quoted} values esuls up to 0.28 stored as JSON left as they "
                f"are: {', '.join(bad)} stores numbers, and would change them (00184 to "
                f"184, digits past ~15 lost). Rebuild the column as TEXT with a migration."
            )
            continue                    # still pending: converted once it is TEXT
        if pending is not None:
            pending -= keys
        if kind == "str" and quoted * 2 < values:
            # Text of its own that looks like JSON, if this field became an
            # alias only now, or 0.29.0 or 0.30.0 made the table. Left quoted
            # it can still be put right; a quote taken off cannot.
            logger.warning(
                f"{names}: {quoted} of {values} values are quoted text, or JSON that "
                f"esuls up to 0.28 wrote; left as they are. If they are JSON: "
                + "; ".join(f'UPDATE OR ABORT "{t}" SET "{c}" = json_extract("{c}", \'$\') WHERE '
                            f"{_old_json_where(c, kind)}" for t, c, _ in group)
            )
            continue
        native = _from_old_json(kind, sa_type, conn.dialect)
        left = 0

        def _counted(value: Any, native: Callable[[Any], Any] = native) -> Any:
            nonlocal left
            new = native(value)
            left += new is value
            return new

        dbapi.create_function("esuls_native", 1, _counted)
        done = same = 0
        for (t, c, _), (_, before) in zip(group, counts):
            if before:
                n = conn.exec_driver_sql(
                    f'UPDATE OR IGNORE "{t}" SET "{c}" = esuls_native("{c}") '
                    f"WHERE {_old_json_where(c, kind)}").rowcount
                done, same = done + n, same + before - n
        total += done - left
        if done > left:
            logger.info(f"{names}: {done - left} values stored as JSON by esuls up to 0.28 "
                        f"rewritten as what they stand for")
        if left or same:
            logger.warning(
                f"{names}: {left + same} values stored as JSON by esuls up to 0.28 stay so: "
                f"{left} the type cannot read, {same} a UNIQUE or a CHECK of the table refuses"
            )
    return total


def _check_that_refuses(dbapi: sqlite3.Connection, table: str, ddl: str, column: str,
                        old: str, new: str) -> str:
    """The CHECK of the table that takes `old` in `column` and not `new`, the other columns
    being NULL, or "": of when the field had another type. It would refuse each new row."""
    names = [r[1] for r in dbapi.execute(f'PRAGMA table_xinfo("{table}")')]

    def _takes(check: str, value: str) -> bool:
        if value[0] != "X":             # with the affinity of the column, for `v IN (0, 1)`
            value = f"CAST({value} AS TEXT)"
        row = ", ".join(f'{value if name.lower() == column.lower() else "NULL"} AS "{name}"'
                        for name in names)
        return dbapi.execute(
            f'SELECT {check} IS NOT FALSE FROM (SELECT {row}) AS "{table}"').fetchone()[0]
    return next((check for check in _checks_written(ddl)
                 if _takes(check, old) and not _takes(check, new)), "")


def _change_default(conn: Connection, table: str, col: Column, old: str, new: str) -> None:
    """Change the DEFAULT of a column added by esuls, in the table's definition:
    SQLite has no ALTER for it, and documents this way for what does not touch
    the rows (https://sqlite.org/lang_altertable.html#otheralter). It does: those
    older than the column do not store it, and read it from there. So they are
    written first, or their value changed, and no index with it. In a savepoint,
    undone unless the table is then the same but for that default."""
    dbapi, column, kind = _dbapi_of(conn), col.name, col.info["esuls_was_json"]

    def _columns() -> list[tuple[Any, ...]]:
        return [tuple(r) for r in dbapi.execute(f'PRAGMA table_info("{table}")')]
    name, ddl = dbapi.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'table' AND name = ? COLLATE NOCASE",
        (table,)).fetchone()
    found = re.findall(rf'"{re.escape(column)}" \w+ DEFAULT {re.escape(old)}(?=\s*[,)])', ddl,
                       re.IGNORECASE)
    if len(found) != 1:
        return                          # not as esuls writes it
    wanted = [(*r[:4], new, *r[5:]) if r[1].lower() == column.lower() else r for r in _columns()]
    dbapi.execute("SAVEPOINT esuls_default")
    try:
        if check := _check_that_refuses(dbapi, table, ddl, column, old, new):
            raise sqlite3.IntegrityError(f"CHECK {check} refuses {new}")
        # Each with its OR: without, the ON CONFLICT of a constraint decides, and REPLACE
        # deletes the row that has the value already.
        with _keys_and_triggers_off(dbapi):
            if kind == "bool":          # in SQL alone, nearly all of them
                dbapi.execute(
                    f'UPDATE OR IGNORE "{table}" SET "{column}" = {new} WHERE "{column}" = {old}')
            if kind != "str":           # whose quotes may be its own
                _convert_old_json(conn, {(table.lower(), column.lower()): (kind, col.type)})
            # What is left, as it is.
            left = dbapi.execute(f'UPDATE OR ABORT "{table}" SET "{column}" = "{column}" '
                                 f'WHERE "{column}" = {old}').rowcount
        if left and kind == "str" and any(
                r[3].lower() == column.lower()
                for r in dbapi.execute(f'PRAGMA foreign_key_list("{table}")')):
            raise sqlite3.IntegrityError("its rows refer to a table that has the quotes too")
        (version,) = dbapi.execute("PRAGMA schema_version").fetchone()
        dbapi.execute("PRAGMA writable_schema=ON")
        dbapi.execute(
            "UPDATE sqlite_master SET sql = ? WHERE type = 'table' AND name = ?",
            (ddl.replace(found[0], found[0][:len(found[0]) - len(old)] + new), name))
        dbapi.execute(f"PRAGMA schema_version = {version + 1}")
        dbapi.execute("PRAGMA writable_schema=RESET")
        if _columns() != wanted:
            raise sqlite3.DatabaseError("the table came out different")
        logger.info(f"{table}.{column}: DEFAULT {old}, the JSON esuls up to 0.28 wrote, "
                    f"is now {new}")
    except (sqlite3.Error, sa_exc.DBAPIError) as e:
        dbapi.execute("ROLLBACK TO esuls_default")
        logger.warning(f"{table}.{column}: DEFAULT {old} left as it is: {e}")
    finally:
        dbapi.execute("PRAGMA writable_schema=RESET")
        dbapi.execute("RELEASE esuls_default")


def _settle_old_json(conn: Connection, table: Table, others: list[Table]) -> None:
    """At the first use of an existing `table`: what esuls up to 0.28 wrote as JSON in
    it becomes native, once for good (`_OLD_JSON`). In every table declared on the file
    at the same time, for the queries that join two on such a column."""
    aliases = _aliases_of(table)
    if not _has_old_json_list(conn):
        if not aliases:
            return
        _list_old_json(conn)
    pending = {(t.lower(), c.lower()) for t, c in conn.exec_driver_sql(
        f'SELECT tbl, col FROM "{_OLD_JSON}"').fetchall()}
    mine = {(table.name.lower(), c.name.lower()) for c in table.columns} & pending
    if not mine:
        return
    wanted: dict = {}
    if aliases:
        for t in [table, *(t for t in others if t is not table)]:
            for c, how in _aliases_of(t).items():
                key = (t.name.lower(), c.lower())
                if key in pending:
                    wanted.setdefault(key, how)
    before = set(pending)
    pending -= mine - set(wanted)       # declared as no alias: never was JSON
    if wanted:
        with _keys_and_triggers_off(_dbapi_of(conn)):
            _convert_old_json(conn, wanted, pending)
    if (settled := before - pending):
        conn.exec_driver_sql(f'DELETE FROM "{_OLD_JSON}" WHERE tbl = ? AND col = ?', list(settled))
