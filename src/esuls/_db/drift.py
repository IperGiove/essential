"""`AsyncDB`: an existing table that is not as its dataclass says.
"""
import dataclasses
import re
import sqlite3
from collections.abc import Iterator
from dataclasses import fields

import sqlalchemy.exc as sa_exc
from loguru import logger
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    Float,
    Index,
    Integer,
    PrimaryKeyConstraint,
    UniqueConstraint,
    text,
)
from sqlalchemy.engine import Connection, Dialect
from sqlalchemy.sql.elements import quoted_name

from .common import _normalise_sql_type, _quoted, _types_equivalent
from .connections import _dbapi_of
from .core import _Core
from .decimals import _DecimalDecorator
from .errors import _in_transaction
from .models import SchemaType
from .old_json import _from_old_json
from .tables import _checks_in, _clash_free_name, _index_owners, _sql_literal, _sql_tokens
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
        """` DEFAULT <value>` for a column added to an existing table, or "": without
        it the rows already there would read None where the dataclass has a value.
        Only a constant: a plain value, or an empty container from a factory."""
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

    def _json_defaults(
        self, conn: Connection, defaults: dict[str, str],
    ) -> list[tuple[Column, str, str]]:
        """A column esuls up to 0.28 added has its default as JSON in the table,
        `DEFAULT '"EUR"'`, which a process that does not know the column still
        writes: those columns, with the default and what it stands for."""
        dbapi, out = _dbapi_of(conn), []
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
            out.append((col, old, literal))
        return out

    async def _ensure_checks(self, conn: Connection) -> list[str]:
        """Add the CHECKs declared since the table was made. Returns those it cannot, and
        those of the table that are not declared."""
        declared = [c for c in self._table.constraints if isinstance(c, CheckConstraint)]
        (ddl,) = conn.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ? COLLATE NOCASE",
            (self.table_name,)).one()
        live = _checks_in(ddl)
        issues = []
        # Each as declared, and as it is added where it is NULL for some rows.
        ours = []
        for check in declared:
            sql = str(check.sqltext.compile(
                dialect=conn.dialect, compile_kwargs={"literal_binds": True}))
            ours.append((check, sql, f"({sql}) IS NOT FALSE"))
        written = {_sql_tokens(form) for _, *forms in ours for form in forms}
        for tokens, name in live.items():
            if tokens not in written:
                how = _REBUILD
                if name and sqlite3.sqlite_version_info >= (3, 53):
                    how = (f"ALTER TABLE {_quoted(self.table_name)} DROP CONSTRAINT "
                           f"{_quoted(name)} in a migration")
                issues.append(self._undeclared(
                    f"table {self.table_name}: CHECK ({' '.join(tokens)})", True, how))
        for check, sql, or_null in ours:
            if _sql_tokens(sql) in live or _sql_tokens(or_null) in live:
                continue
            if sqlite3.sqlite_version_info < (3, 53):
                issues.append(
                    f"table {self.table_name}: CHECK ({sql}) declared but not in the table, so "
                    f"not enforced. SQLite before 3.53 adds it only by rebuilding the table, in "
                    f"a migration.")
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
                    await _own_thread_to_the_end(conn.exec_driver_sql, f"{add}({or_null})")
            except sa_exc.DBAPIError as e:
                if not _in_transaction(dbapi):
                    raise
                issues.append(
                    f"table {self.table_name}: CHECK ({sql}) declared but not enforced: "
                    f"{e.orig}. If rows of the table break it, correct them and restart.")
            else:
                logger.info(f"{self.table_name}: added missing CHECK ({sql}).")
        return issues

    async def _ensure_indexes(self, conn: Connection) -> list[str]:
        """Create every declared index the live table is missing: `create_all` emits
        nothing for a table that exists.

        A UNIQUE index is not built over duplicates: SQLite's error would stop every
        program that opens the file, and which row to keep is not for esuls to
        decide. Returns the columns left without theirs, for the warning.
        """
        # What the table has, by columns and uniqueness: the same index under
        # another name (one made before C9's names, by a migration, by hand)
        # is no reason for a second one.
        present = {(cols, unique) for _, _, cols, unique in self._live_indexes(conn)}
        taken = _index_owners(conn)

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
            if (tuple(c.lower() for c in cols), unique) in present:
                continue
            name = str(index.name) if index is not None else (
                f"uq_{self.table_name}_" + "_".join(cols))
            if name.lower() in taken:
                # Another table's, or this table's on other columns (a column
                # renamed by a migration keeps its index and the index its
                # name): IF NOT EXISTS then made nothing, and said it had.
                base = (_clash_free_name(index, self.table_name) if index is not None
                        else f"uq{len(self.table_name)}_{self.table_name}_" + "_".join(cols))
                name, n = base, 1
                while name.lower() in taken:
                    n += 1
                    name = f"{base}_{n}"
                if index is not None:
                    index.name = quoted_name(name, None)
            taken[name.lower()] = self.table_name
            quoted = ", ".join(f'"{c}"' for c in cols)

            if unique:
                # NULLs are not duplicates: a UNIQUE index allows any number of rows
                # with a NULL in one of its columns.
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
            # In a thread: it reads the whole table.
            await _own_thread_to_the_end(conn.execute, text(
                f'CREATE {unique_sql}INDEX IF NOT EXISTS "{name}" '
                f'ON "{self.table_name}" ({quoted})'
            ))
            logger.info(
                f"{self.table_name}: created missing {unique_sql.lower()}index "
                f"{name!r} on ({', '.join(cols)})"
            )
        return skipped

    def _live_indexes(self, conn: Connection) -> Iterator[tuple[str, str, tuple[str, ...], bool]]:
        """The indexes of the table: name, origin ("c" of a CREATE INDEX, "u" of a UNIQUE of the
        table, "pk"), columns in lower case ("" for an expression), whether unique. Not the
        partial ones, which cover some of the rows."""
        columns: dict[tuple[str, str, int], list[str]] = {}
        for *index, column in conn.exec_driver_sql(
                'SELECT i.name, i.origin, i."unique", c.name FROM pragma_index_list(?) i, '
                "pragma_index_info(i.name) c WHERE NOT i.partial ORDER BY i.seq, c.seqno",
                (self.table_name,)).all():
            columns.setdefault(tuple(index), []).append((column or "").lower())
        for (name, origin, unique), cols in columns.items():
            yield name, origin, tuple(cols), bool(unique)

    async def _check_schema_drift(
        self,
        conn: Connection,
        retrofit_names: set[str],
        issues: list[str] | None = None,
    ) -> None:
        """Report where the live table differs from the dataclass, as a warning or,
        with `strict_schema=True`, a `RuntimeError`:

          1. a column of another type (`_types_equivalent`);
          2. a `required=True` column added later: ALTER cannot enforce NOT NULL on
             the rows already there;
          3. a column, an index, a UNIQUE or a CHECK no longer declared.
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
            *self._orphan_indexes(conn),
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

    def _read_numbers_from_text(self, live: dict[str, str]) -> None:
        """A `bool`, `int` or `float` whose column is TEXT in the file: made when the field
        was an alias, up to 0.28, or a `str`. SQLite keeps 0 there as '0', which is true to
        Python: `save()` of a False read back True. `live`: the types, by name."""
        for name, col in self._table.columns.items():
            if (type(col.type) in (Boolean, Integer, Float)
                    and _normalise_sql_type(live.get(name.lower(), "")) == "TEXT"):
                if isinstance(col.type, Boolean):
                    col.info["esuls_was_json"] = "bool"     # perhaps 'false'
                col.info["esuls_declared_plain"] = True
                col.type = _FromJSONText(type(col.type)(), declared=True)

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
                # Made when esuls stored this annotation as JSON or as text. Compared by
                # number with a CAST, which no index serves.
                col.type.live_text = True
                if col.info.get("esuls_declared_plain"):
                    yield (
                        f"column {self.table_name}.{name}: type drift (DB declared "
                        f"{live_type!r}, schema would declare {declared_ddl!r}). Read and "
                        f"compared as {declared_ddl}, without an index if by order. "
                        f"{_REBUILD}."
                    )
                    col.type.text_column = not isinstance(col.type._impl_type, Boolean)
                    continue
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
        # By their names in lower case, as SQLite compares them.
        live = {
            (r[3].lower(), r[2].lower(), (r[4] or "").lower(), (r[6] or "NO ACTION").upper()):
            (r[3], r[2], r[4], (r[6] or "NO ACTION").upper())
            for r in conn.execute(
                text(f'PRAGMA foreign_key_list("{self.table_name}")')).fetchall()
        }
        declared = {}
        for col in self._table.columns:
            for fk in col.foreign_keys:
                target_table, _, target_col = fk.target_fullname.rpartition(".")
                one = (col.name, target_table, target_col, (fk.ondelete or "NO ACTION").upper())
                declared[tuple(part.lower() for part in one[:3]) + one[3:]] = one
        for col_name, target_table, target_col, on_delete in (
                declared[key] for key in sorted(declared.keys() - live.keys())):
            yield (
                f"column {self.table_name}.{col_name}: foreign key to "
                f"{target_table}.{target_col} (ON DELETE {on_delete}) declared but "
                f"not in the table, so not enforced. {_REBUILD}."
            )
        for col_name, target_table, target_col, on_delete in (
                live[key] for key in sorted(live.keys() - declared.keys())):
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

    def _undeclared(self, what: str, enforced: bool, how: str) -> str:
        return (
            f"{what}: in the table{', so enforced' if enforced else ''}, but "
            f"{self.schema_class.__name__} does not declare it. Declare it, or drop it: {how}."
        )

    def _orphan_indexes(self, conn: Connection) -> Iterator[str]:
        """The UNIQUEs of the table, whoever made it, as its foreign keys: they are enforced, and
        the class can declare them. Of the indexes those that esuls has made: the others are the
        owner's, who may want one that a class cannot declare."""
        # A UNIQUE is the same whatever the order of its columns.
        declared = {(frozenset(c.name.lower() for c in index.columns), bool(index.unique))
                    for index in self._table.indexes}
        declared |= {(frozenset(c.name.lower() for c in one.columns), True)
                     for one in self._table.constraints
                     if isinstance(one, (UniqueConstraint, PrimaryKeyConstraint))}
        for name, origin, cols, unique in self._live_indexes(conn):
            if origin == "pk" or (frozenset(cols), unique) in declared:
                continue
            on = f"({', '.join(cols)})"
            if origin == "u":
                yield self._undeclared(f"table {self.table_name}: UNIQUE {on}", True, _REBUILD)
            elif "" not in cols and self._made_by_esuls(name, cols, unique):
                yield self._undeclared(
                    f"{'UNIQUE ' if unique else ''}index {name} on {self.table_name} {on}",
                    unique, f"DROP INDEX IF EXISTS {_quoted(name)} in a migration")

    def _made_by_esuls(self, name: str, cols: tuple[str, ...], unique: bool) -> bool:
        """By its name, unless a migration has it: `idx_users_age` is what anybody would write.
        A UNIQUE one also with the name of a column, or of a table, renamed since."""
        if unique:
            ours = r"idx\d*_\w+_unique(_\d+)?|uq\d*_\w+"
        elif len(cols) == 1:
            ours = rf"idx\d*_{self.table_name}_{re.escape(cols[0])}(_\d+)?"
        else:
            return False
        if not re.fullmatch(ours, name, re.IGNORECASE):
            return False
        named = re.compile(rf"(DROP\s+INDEX\s+(?:IF\s+EXISTS\s+)?\W*)?\b{re.escape(name)}\b",
                           re.IGNORECASE)
        return all(found[1] for file in self.migrations_dir.glob("*.py")
                   for found in named.finditer(file.read_text("utf-8", "replace")))
