"""`AsyncDB`: an existing table that is not as its dataclass says.
"""
import dataclasses
import sqlite3
from collections.abc import Iterator
from dataclasses import fields

import sqlalchemy.exc as sa_exc
from loguru import logger
from sqlalchemy import Boolean, CheckConstraint, Column, Index, UniqueConstraint, text
from sqlalchemy.engine import Connection, Dialect
from sqlalchemy.sql.elements import quoted_name

from .common import _normalise_sql_type, _quoted, _types_equivalent
from .connections import _dbapi_of
from .core import _Core
from .decimals import _DecimalDecorator
from .errors import _in_transaction
from .models import SchemaType
from .old_json import _from_old_json
from .tables import (
    _change_default,
    _checks_in,
    _clash_free_name,
    _or_null,
    _sql_literal,
    _sql_tokens,
)
from .threads import _own_thread_to_the_end
from .values import _EnumDecorator, _FromJSONText

# Constraints SQLite adds to an existing table only by rebuilding it:
# declared since, they were never enforced, and nothing said so, not
# even with strict_schema=True.
_REBUILD = (
    "SQLite changes it only by rebuilding the table, in a migration "
    "(create the new table, copy, drop, rename: esuls turns foreign "
    "keys off while migrations run)"
)


class _Drift(_Core[SchemaType]):
    """The CHECKs, indexes, defaults and columns a table has, against those declared."""

    def _unique_alone(self, name: str) -> bool:
        col = self._table.c[name]
        if col.unique or col.primary_key:
            return True
        return any(ix.unique and [c.name for c in ix.columns] == [name]
                   for ix in self._table.indexes)

    def _default_sql(self, col: Column, dialect: Dialect) -> str:
        """` DEFAULT <value>` for a column added to an existing table, or "".

        The rows already there get the dataclass's default, as SQLite does for
        a column added with one: without it they read None where the dataclass
        promised a value, and a filter on that value missed them. Only a
        constant default: a plain value, or an empty container from a factory;
        a `default_factory` like `utcnow` gives no single value for every row.
        """
        f = next((f for f in fields(self.schema_class) if f.name == col.name), None)
        if f is None or self._unique_alone(col.name):
            # A unique column keeps NULL in the rows already there: one default
            # for all of them made its UNIQUE index impossible.
            return ""
        if f.default is not dataclasses.MISSING:
            value = f.default
        elif f.default_factory in (list, dict, set, frozenset, tuple):
            value = f.default_factory()
        else:
            return ""
        if value is None:
            return ""
        processor = col.type.dialect_impl(dialect).bind_processor(dialect)
        literal = _sql_literal(processor(value) if processor else value)
        return f" DEFAULT {literal}" if literal else ""

    def _settle_json_defaults(self, conn: Connection, defaults: dict[str, str]) -> None:
        """A column esuls up to 0.28 added with its default has the JSON of it in
        the table, `DEFAULT '"EUR"'`: a process of an older version of the
        application, which does not know the column, still wrote it, and it was
        read with its quotes."""
        dbapi = _dbapi_of(conn)
        for col in self._table.columns:
            kind, old = col.info.get("esuls_was_json"), defaults.get(col.name.lower())
            if not kind or not old or old[0] != "'":        # a string, as esuls wrote it
                continue
            (value,) = dbapi.execute(f"SELECT {old}").fetchone()
            new = _from_old_json(kind, col.type, conn.dialect)(value)
            literal = _sql_literal(new)
            if new == value or not literal:
                continue
            if kind == "str" and self._default_sql(col, conn.dialect) != f" DEFAULT {literal}":
                continue                # quotes of its own, for all we know
            _change_default(dbapi, self.table_name, col.name, old, literal)

    async def _ensure_checks(self, conn: Connection) -> list[str]:
        """Add the CHECKs declared since the table was made: they were never
        enforced, and nothing said so. Returns what cannot be, for the drift."""
        declared = [c for c in self._table.constraints if isinstance(c, CheckConstraint)]
        if not declared:
            return []
        (ddl,) = conn.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ? COLLATE NOCASE",
            (self.table_name,)).one()
        live = _checks_in(ddl)
        issues = []
        for check in declared:
            sql = str(check.sqltext.compile(
                dialect=conn.dialect, compile_kwargs={"literal_binds": True}))
            tokens = _sql_tokens(sql)
            if tokens in live or _or_null(tokens) in live:
                continue
            ours = [_sql_tokens(str(c.sqltext)) for c in declared]
            others = [" ".join(t) for t in live
                      if t not in ours and t not in [_or_null(o) for o in ours]]
            also = f" The table has CHECK ({'), CHECK ('.join(others)}) too." if others else ""
            if sqlite3.sqlite_version_info < (3, 53):
                issues.append(
                    f"table {self.table_name}: CHECK ({sql}) declared but not in the table, so "
                    f"not enforced. SQLite before 3.53 adds it only by rebuilding the table, in "
                    f"a migration.{also}")
                continue
            named = f"CONSTRAINT {_quoted(str(check.name))} " if check.name else ""
            add = f"ALTER TABLE {_quoted(self.table_name)} ADD {named}CHECK "
            dbapi = _dbapi_of(conn)
            try:                        # it reads the whole table
                try:
                    await _own_thread_to_the_end(conn.exec_driver_sql, f"{add}({sql})")
                except sa_exc.DBAPIError:
                    if not _in_transaction(dbapi):
                        raise
                    # ADD CHECK refuses the rows for which it is NULL, that a
                    # CHECK made with the table accepts: `age >= 0` of no age.
                    await _own_thread_to_the_end(
                        conn.exec_driver_sql, f"{add}(({sql}) IS NOT FALSE)")
            except sa_exc.DBAPIError as e:
                if not _in_transaction(dbapi):
                    raise
                issues.append(
                    f"table {self.table_name}: CHECK ({sql}) declared but not enforced: "
                    f"{e.orig}. If rows of the table break it, correct them and restart.{also}")
            else:
                logger.info(f"{self.table_name}: added missing CHECK ({sql}).{also}")
        return issues

    async def _ensure_indexes(self, conn: Connection) -> list[str]:
        """Create every declared index the live table is missing.

        Needed because SQLAlchemy's `create_all(checkfirst=True)` emits NOTHING
        for a table it did not create — indexes included. So adding
        `metadata={"index": True}` (or `"unique": True`) to a dataclass whose
        table already exists used to add the column and silently never enforce
        the constraint. `CREATE [UNIQUE] INDEX IF NOT EXISTS` is the SQLite-
        native way to add one after the fact, and is idempotent.

        A UNIQUE index is pre-checked for existing duplicates: SQLite refuses to
        build it if any exist, and that error would abort schema init — i.e.
        boot — for every caller of a database that has been accumulating
        duplicates precisely BECAUSE the constraint was missing. Deduplicating
        is a decision for a human with the domain in mind, not for a startup
        path, so such an index is skipped and its column reported instead.

        Returns the columns left unenforced (empty when everything is in place).
        """
        # What the table has, by columns and uniqueness: the same index under
        # another name (one made before C9's names, by a migration, by hand)
        # is no reason for a second one.
        present: set[tuple[tuple[str, ...], bool]] = set()
        for row in conn.execute(text(f'PRAGMA index_list("{self.table_name}")')).fetchall():
            if row[4]:
                continue        # partial: it covers some of the rows
            indexed = conn.execute(text(f'PRAGMA index_info("{row[1]}")')).fetchall()
            present.add((tuple(r[2] for r in indexed), bool(row[2])))
        taken: dict[str, str] = {name: owner for name, owner in conn.execute(text(
            "SELECT name, tbl_name FROM sqlite_master WHERE type = 'index'"))}

        skipped: list[str] = []
        # The declared indexes, and the UNIQUE constraints
        # (`__unique_together__`, `__table_constraints__`): made only with a
        # new table, they were never added to an existing one.
        wanted: list[tuple[Index | None, list[str], bool]] = [
            (index, [c.name for c in index.columns], bool(index.unique))
            for index in self._table.indexes]
        for constraint in self._table.constraints:
            if isinstance(constraint, UniqueConstraint) and len(constraint.columns):
                wanted.append((None, [c.name for c in constraint.columns], True))
        for index, cols, unique in wanted:
            if (tuple(cols), unique) in present:
                continue
            name = str(index.name) if index is not None else (
                f"uq_{self.table_name}_" + "_".join(cols))
            if name in taken:
                # Another table's, or this table's on other columns (a column
                # renamed by a migration keeps its index and the index its
                # name): IF NOT EXISTS then made nothing, and said it had.
                base = (_clash_free_name(index, self.table_name) if index is not None
                        else f"uq{len(self.table_name)}_{self.table_name}_" + "_".join(cols))
                name, n = base, 1
                while name in taken:
                    n += 1
                    name = f"{base}_{n}"
                if index is not None:
                    index.name = quoted_name(name, None)
            taken[name] = self.table_name
            quoted = ", ".join(f'"{c}"' for c in cols)

            if unique:
                # NULLs are NOT duplicates: SQL treats them as distinct, so a
                # UNIQUE index permits any number of rows with a NULL in the
                # indexed column(s) — which is the whole reason a nullable
                # column can be unique at all. Excluding them matters in the
                # common case: an optional-but-unique column (a handle, a slug,
                # an external id) is mostly NULL early on, and counting those
                # NULLs as a conflict would refuse an index SQLite builds
                # happily. For a composite index the row is exempt if ANY of its
                # columns is NULL, matching SQLite's own rule.
                not_null = " AND ".join(f'"{c}" IS NOT NULL' for c in cols)
                dupes = await _own_thread_to_the_end(conn.execute, text(
                    f'SELECT COUNT(*) FROM (SELECT 1 FROM "{self.table_name}" '
                    f"WHERE {not_null} GROUP BY {quoted} HAVING COUNT(*) > 1)"
                ))
                if dupes.scalar():
                    skipped.extend(cols)
                    logger.error(
                        f"{self.table_name}: duplicate values in "
                        f"({', '.join(cols)}) — UNIQUE index {name!r} NOT "
                        "created. Deduplicate, then restart to enforce it."
                    )
                    continue

            unique_sql = "UNIQUE " if unique else ""
            # In a thread: it reads the whole table, 221 ms on the loop for
            # 300,000 rows.
            await _own_thread_to_the_end(conn.execute, text(
                f'CREATE {unique_sql}INDEX IF NOT EXISTS "{name}" '
                f'ON "{self.table_name}" ({quoted})'
            ))
            logger.info(
                f"{self.table_name}: created missing {unique_sql.lower()}index "
                f"{name!r} on ({', '.join(cols)})"
            )
        return skipped

    async def _check_schema_drift(
        self,
        conn: Connection,
        retrofit_names: set[str],
        issues: list[str] | None = None,
    ) -> None:
        """Diff live schema against dataclass and surface issues.

        Three flavours of drift, all reported via the same channel:
          1. Type mismatch — column exists in both, but the declared SQL
             type is not equivalent under SQLite affinity rules to what
             the dataclass would produce (`_types_equivalent` handles the
             common BOOLEAN↔INTEGER, DATETIME↔TEXT, VARCHAR↔TEXT pairs).
          2. Retrofit NOT NULL violation — a `required=True` column had
             to be added via ALTER, which cannot enforce NOT NULL on
             pre-existing rows.
          3. Orphan column — exists in the DB but no longer declared on
             the dataclass.

        Each is `logger.warning` by default; with `strict_schema=True`,
        the first issue is raised as `RuntimeError` to stop the world.
        """
        live = {row[1].lower(): row for row in conn.execute(
            text(f'PRAGMA table_info("{self.table_name}")')).fetchall()}
        issues = [
            *(issues or ()),
            *self._drift_of_types(conn, live, retrofit_names),
            *self._drift_of_primary_key(live),
            *self._drift_of_foreign_keys(conn),
            *self._drift_of_not_null(live, retrofit_names),
            *self._orphan_columns(live),
        ]
        for msg in issues:
            logger.warning(f"schema drift: {msg}")
        if issues and self.strict_schema:
            raise RuntimeError(
                f"strict_schema=True: {len(issues)} schema drift issue(s) "
                f"on {self.table_name}. See warnings above."
            )

    # Each gives the issues it finds. `live`: the table's columns as PRAGMA
    # table_info has them, by name in lower case.

    def _drift_of_types(
        self, conn: Connection, live: dict, retrofit_names: set[str],
    ) -> Iterator[str]:
        # The dataclass says what is `required`: a Column does not carry it.
        required = {f.name: f.metadata.get("required") for f in fields(self.schema_class)}
        for name, col in self._table.columns.items():
            declared_ddl = col.type.compile(dialect=conn.dialect)
            live_row = live.get(name.lower())
            if live_row is None:
                continue  # should not happen post-retrofit
            live_type = (live_row[2] or "")
            live_text = _normalise_sql_type(live_type) == "TEXT"
            if name in retrofit_names and required.get(name):
                yield (
                    f"column {self.table_name}.{name}: retrofitted via "
                    f"ALTER TABLE ADD COLUMN but declared required=True. "
                    f"SQLite cannot enforce NOT NULL on retrofitted columns; "
                    f"pre-existing rows will have NULL in this column."
                )
            if isinstance(col.type, (_FromJSONText, _EnumDecorator)) and live_text:
                # Made by esuls when it stored this annotation as JSON (up to
                # 0.23 for numbers, 0.28 for the rest), or as text. Compared by
                # number with a CAST, which no index serves; as text 10 < 9.
                col.type.live_text = True
                if isinstance(col.type, _EnumDecorator) and not col.type.numbers:
                    continue
                if isinstance(col.type, _FromJSONText) and isinstance(col.type._impl_type, Boolean):
                    continue        # true or false: no order to keep
                if not col.type.text_column:
                    col.type.text_column = True
                    logger.info(
                        f"column {self.table_name}.{name}: TEXT, made when esuls "
                        f"stored this annotation as JSON; compared as numbers by "
                        f"CAST, which no index serves. Rebuild the column as "
                        f"{declared_ddl} with a migration to use one."
                    )
                continue
            if col.info.get("esuls_was_json") and live_text:
                continue            # TEXT as esuls made it up to 0.28: holds the same
            if (
                isinstance(col.type, _DecimalDecorator) and live_type
                and _normalise_sql_type(live_type) != "TEXT"
                and not _types_equivalent(live_type, declared_ddl)
            ):
                yield (
                    f"column {self.table_name}.{name}: Decimal in a {live_type} "
                    f"column. SQLite stores a number there, not the text: past "
                    f"~15 significant digits Decimals come back changed "
                    f"(12345678901234567.89 reads 12345678901234568). Rebuild "
                    f"the column as TEXT with a migration to keep every digit."
                )
                continue
            if live_type and declared_ddl and not _types_equivalent(live_type, declared_ddl):
                yield (
                    f"column {self.table_name}.{name}: type drift "
                    f"(DB declared {live_type!r}, schema would declare {declared_ddl!r}). "
                    f"SQLite is dynamically typed so reads may still work, "
                    f"but writes can store values the schema can't decode."
                )

    def _drift_of_primary_key(self, live: dict) -> Iterator[str]:
        live_pk = [r[1].lower() for r in sorted(live.values(), key=lambda r: r[5]) if r[5]]
        declared_pk = [c.name.lower() for c in self._table.primary_key]
        if sorted(live_pk) != sorted(declared_pk):
            yield (
                f"table {self.table_name}: primary key ({', '.join(declared_pk)}) declared, "
                f"({', '.join(live_pk) or 'none'}) in the table: save() needs it. SQLite "
                f"changes it only by rebuilding the table, in a migration."
            )

    def _drift_of_foreign_keys(self, conn: Connection) -> Iterator[str]:
        live_fks = {
            (r[3], r[2], r[4], (r[6] or "NO ACTION").upper())
            for r in conn.execute(
                text(f'PRAGMA foreign_key_list("{self.table_name}")')).fetchall()
        }
        declared_fks = set()
        for col in self._table.columns:
            for fk in col.foreign_keys:
                target_table, _, target_col = fk.target_fullname.rpartition(".")
                declared_fks.add(
                    (col.name, target_table, target_col, (fk.ondelete or "NO ACTION").upper())
                )
        for col_name, target_table, target_col, on_delete in sorted(declared_fks - live_fks):
            yield (
                f"column {self.table_name}.{col_name}: foreign key to "
                f"{target_table}.{target_col} (ON DELETE {on_delete}) declared but "
                f"not in the table, so not enforced. {_REBUILD}."
            )
        for col_name, target_table, target_col, on_delete in sorted(live_fks - declared_fks):
            yield (
                f"column {self.table_name}.{col_name}: the table has a foreign key "
                f"to {target_table}.{target_col} (ON DELETE {on_delete}) the "
                f"dataclass does not declare. {_REBUILD}."
            )

    def _drift_of_not_null(self, live: dict, retrofit_names: set[str]) -> Iterator[str]:
        for name, col in self._table.columns.items():
            live_row = live.get(name.lower())
            if live_row is None or col.primary_key or name in retrofit_names:
                continue
            if live_row[3] and col.info.get("esuls_was_required"):
                logger.warning(
                    f"column {self.table_name}.{name}: declared by an alias that allows None; "
                    f"esuls up to 0.30.0 made it NOT NULL, so None is refused. {_REBUILD}."
                )
            elif bool(live_row[3]) != (not col.nullable):
                want = "NOT NULL" if not col.nullable else "nullable"
                yield (
                    f"column {self.table_name}.{name}: declared {want}, the table "
                    f"has it {'NOT NULL' if live_row[3] else 'nullable'}. {_REBUILD}."
                )

    def _orphan_columns(self, live: dict) -> Iterator[str]:
        known = {c.name.lower() for c in self._table.columns}
        for name in (row[1] for row in live.values()):
            if name.lower() not in known:
                yield (
                    f"column {self.table_name}.{name}: present in DB but not "
                    f"on {self.schema_class.__name__}. Either drop it via a "
                    f"migration or add the field to the dataclass."
                )
