"""A dataclass as a table. Also what an existing table's definition says, read from
its SQL: CHECKs and defaults.
"""
import dataclasses
import enum
import itertools
import re
import sqlite3
import uuid
from collections.abc import Sequence
from dataclasses import fields, is_dataclass
from datetime import date, datetime, time
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal, get_args, get_origin, get_type_hints

from loguru import logger
from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    Date,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    Numeric,
    Table,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.engine import Connection
from sqlalchemy.sql.elements import quoted_name
from sqlalchemy.types import TypeEngine

from .common import _get_union_origin, _resolve_alias, _unwrap_optional, _validate_identifier
from .decimals import _DecimalDecorator
from .json_values import _coercion_for_key_type, _json_reader, _JSONDecorator
from .state import _db_state_guard
from .values import (
    _BytesFromJSON,
    _DateText,
    _EnumDecorator,
    _FromJSONText,
    _TimeDecorator,
    _UTCDateTimeDecorator,
    _UUIDDecorator,
)

if TYPE_CHECKING:
    from .files import _File


_NUMBERS = frozenset({int, float})


def _literal_type(tp: Any) -> type | None:
    """The type of a `Literal`'s values when they share one: str or int."""
    values = get_args(tp)
    kinds = {type(v) for v in values}
    if kinds == {str}:
        return str
    if kinds == {int}:
        return int
    return None


def _shared_table(file: _File, table_name: str, schema_class: type) -> tuple[MetaData, Table]:
    """The MetaData of the file and this schema's Table inside it.

    Re-declaring a table is normal and has two shapes, both supported:

      * the SAME schema class again — a module imported twice, a fixture
        rebuilt. The Table already there is returned, so the two AsyncDB
        instances share one object instead of fighting over the name. The test
        is identity, not shape: see the note at the rebuild below.
      * a DIFFERENT schema on the same table — which is what schema DRIFT
        looks like from inside one process: a dataclass that gained a column
        since the table was created. The new declaration REPLACES the old one
        in the MetaData, because it is the one describing what the caller now
        wants; the retrofit path (`ALTER TABLE ADD COLUMN` + the drift check)
        is what reconciles it with the live database.

    Replacing rather than refusing keeps the second case working, and it is
    also the honest default: before the MetaData was shared, each AsyncDB
    silently had its own view of the table anyway, so "the newest declaration
    describes the table" is what the library already did — only now the other
    tables on this file can see it, which is the whole point.
    """
    with _db_state_guard:
        metadata = file.metadata
        existing = metadata.tables.get(table_name)
        if existing is not None:
            if file.owners.get(table_name) is schema_class:
                return metadata, existing
            # A DIFFERENT class: rebuild, always. Comparing the two by column
            # names would look like a safe shortcut and is not — v1 and v2 of a
            # schema routinely have identical columns and differ only in the
            # field metadata (`index`, `unique`), which lives in the Table's
            # indexes rather than its columns. Reusing v1's Table there means
            # the declared index is never created and the constraint reads as
            # enforced while duplicates keep being accepted.
            logger.debug(
                f"table {table_name!r} on {file.path} re-declared by "
                f"{schema_class.__name__}; the previous declaration is replaced"
            )
            metadata.remove(existing)

        table = _table_from_schema(metadata, table_name, schema_class)
        file.owners[table_name] = schema_class
        return metadata, table


def _was_json_until_0_28(ftype: Any, sa_type: TypeEngine[Any]) -> str | None:
    """How the rows an older esuls wrote for this column differ, if they do: a
    NewType or alias over anything but a number, a list or a dict was JSON
    text up to 0.28 (`_settle_old_json`). "str" text that may be a
    JSON string too; "bool" 'true' and 'false'; "bytes" '"b64:..."'; "json"
    any other quoted text, which no value of the type is."""
    if ftype is None or _resolve_alias(ftype) is ftype:
        return None
    if isinstance(sa_type, _FromJSONText):
        return "bool" if isinstance(sa_type._impl_type, Boolean) else None
    if isinstance(sa_type, _JSONDecorator):
        return None
    if isinstance(sa_type, _BytesFromJSON):
        return "bytes"
    if type(sa_type) is Text:
        return "str"
    return "json"


def _python_to_sa_type(ftype: Any) -> TypeEngine[Any]:
    """Map a Python type (already unwrapped from Optional) to a SQLA type."""
    if ftype is not None and _resolve_alias(ftype) is not ftype:
        inner = _resolve_alias(ftype)
        mapped = _python_to_sa_type(_unwrap_optional(inner))
        # Stored as what it stands for. Up to 0.28 everything but numbers was
        # JSON: `Money = NewType("Money", Decimal)` held '"9.50"', compared and
        # summed as text, a datetime kept its offset. Old rows are rewritten
        # (`_settle_old_json`), and read back meanwhile: each type also takes
        # the JSON text (`_unquoted`).
        if type(mapped) in (Integer, Float, Boolean):
            return _FromJSONText(type(mapped)())
        if type(mapped) is Date:
            return _DateText()
        if type(mapped) is LargeBinary:
            return _BytesFromJSON()
        if isinstance(mapped, _JSONDecorator):
            return _JSONDecorator(reader=_json_reader(inner))
        return mapped
    if get_origin(ftype) is Literal:
        if _literal_type(ftype) is int:
            return _FromJSONText(Integer())
        return _JSONDecorator()         # as it always was: equality and LIKE work
    if _get_union_origin(ftype) is not None:
        members = {a for a in get_args(ftype) if a is not type(None)}
        if members and members <= _NUMBERS:
            return _FromJSONText(Numeric())
    if ftype is bytes:
        return LargeBinary()
    if ftype is datetime:
        # Custom decorator (not SQLA's DateTime(timezone=True)) because
        # SQLA's SQLite path strips the offset on read. The decorator
        # stores ISO-with-offset and reads back tz-aware UTC datetimes,
        # closing the naive-local timestamp footgun.
        return _UTCDateTimeDecorator()
    if ftype is date:
        return Date()
    if ftype is time:
        # No native SQLite time type and SQLA's Time() doesn't round-trip
        # on SQLite; store ISO 8601 text (see _TimeDecorator). Without this
        # branch `time` falls through to the JSON fallback, which can't read
        # an ISO time string back ("12:03:00" is not valid JSON).
        return _TimeDecorator()
    if ftype is float:
        return Float()
    if ftype is Decimal:
        return _DecimalDecorator()
    if ftype is uuid.UUID:
        return _UUIDDecorator()
    if ftype is bool:
        # bool MUST be checked before int (bool is a subclass of int).
        return Boolean()
    if isinstance(ftype, type) and issubclass(ftype, enum.Enum):
        impl_cls = Integer if issubclass(ftype, int) else Text
        return _EnumDecorator(ftype, impl_cls=impl_cls)
    if isinstance(ftype, type) and issubclass(ftype, int):
        return Integer()
    if isinstance(ftype, type) and issubclass(ftype, str):
        return Text()
    origin = getattr(ftype, "__origin__", None) if ftype is not None else None
    if origin is dict:
        # Dict[K, V] — read K and wire up key-coercion on the decoder so
        # the runtime keys match the annotation instead of always being
        # str (JSON's only key flavour).
        args: tuple[Any, ...] = getattr(ftype, "__args__", ())
        key_type = args[0] if len(args) >= 1 else None
        return _JSONDecorator(
            key_coercion=_coercion_for_key_type(key_type), reader=_json_reader(ftype),
        )
    if origin in (list, set, frozenset, tuple):
        return _JSONDecorator(reader=_json_reader(ftype))
    if ftype in (list, dict, set, frozenset, tuple):
        return _JSONDecorator()
    if isinstance(ftype, type) and is_dataclass(ftype):
        return _JSONDecorator(reader=_json_reader(ftype))
    # Last-resort: serialise via JSON. Surfaced at DEBUG so the caller can
    # see they're hitting the fallback (e.g. for `Any`-typed columns).
    logger.debug(f"Falling back to JSONDecorator for type {ftype!r}")
    return _JSONDecorator(reader=_json_reader(ftype))


_CHECK_TEXT = re.compile(r"^\s*CHECK\s*\((.*)\)\s*$", re.IGNORECASE | re.DOTALL)

_UNIQUE_TEXT = re.compile(r"^\s*UNIQUE\s*\((.*)\)\s*$", re.IGNORECASE | re.DOTALL)

_SQL_TOKEN = re.compile(
    r"--[^\n]*|/\*.*?\*/|('(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|`[^`]*`|\[[^\]]*\]"
    r"|[\w.]+|[<>=!|]+|\S)", re.DOTALL)


def _sql_tokens(sql: str) -> tuple[str, ...]:
    """SQL as its tokens, to compare: without comments, spaces, the case and the
    quotes of names, and the parentheses around it all."""
    out = []
    for token in _SQL_TOKEN.findall(sql):           # "" for a comment
        if token[:1] in ('"', "`", "[") and token[1:-1].lower() != "check":
            token = token[1:-1]
        if token:
            out.append(token if token[:1] == "'" else token.lower())
    return _bare(out)


def _bare(tokens: Sequence[str]) -> tuple[str, ...]:
    while tokens[:1] in (["("], ("(",)) and _closes(tokens, 0) == len(tokens) - 1:
        tokens = tokens[1:-1]
    return tuple(tokens)


def _closes(tokens: Sequence[str], at: int) -> int:
    """Where the parenthesis open at `at` closes."""
    depth = 0
    for i in range(at, len(tokens)):
        depth += (tokens[i] == "(") - (tokens[i] == ")")
        if not depth:
            return i
    return len(tokens)


def _or_null(tokens: Sequence[str]) -> tuple[str, ...]:
    """A CHECK as `_ensure_checks` adds it to a table where it is NULL for some rows."""
    return ("(", *tokens, ")", "is", "not", "false")


def _checks_in(ddl: str) -> list[tuple[str, ...]]:
    """The CHECKs of a CREATE TABLE."""
    tokens = _sql_tokens(ddl)
    # The tokens as they are: joined and read again, `"in progress"` was two, and
    # the CHECK was added once more at every start (0.32.0).
    return [_bare(tokens[i + 1:_closes(tokens, i + 1) + 1])
            for i in range(len(tokens) - 1) if tokens[i] == "check" and tokens[i + 1] == "("]


def _sql_literal(stored: Any) -> str:
    """A stored value as SQL, or "" if there is no constant for it."""
    if isinstance(stored, memoryview):
        stored = bytes(stored)
    if isinstance(stored, bool):
        return str(int(stored))
    if isinstance(stored, int) or (isinstance(stored, float) and stored == stored
                                   and abs(stored) != float("inf")):
        return repr(stored)
    if isinstance(stored, str):
        return "'" + stored.replace("'", "''") + "'"
    if isinstance(stored, bytes):
        return f"X'{stored.hex()}'"
    return ""


def _change_default(dbapi: sqlite3.Connection, table: str, column: str, old: str, new: str) -> None:
    """Change the DEFAULT of a column added by esuls, in the table's definition:
    SQLite has no ALTER for it, and documents this way for what does not touch
    the rows (https://sqlite.org/lang_altertable.html#otheralter). In a savepoint,
    undone unless the table is then the same but for that default."""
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
    except sqlite3.Error as e:
        dbapi.execute("ROLLBACK TO esuls_default")
        logger.warning(f"{table}.{column}: DEFAULT {old} left as it is: {e}")
    finally:
        dbapi.execute("PRAGMA writable_schema=RESET")
        dbapi.execute("RELEASE esuls_default")


def _constraint(c: Any, schema_class: type) -> CheckConstraint | UniqueConstraint:
    """A `__table_constraints__` entry as SQLAlchemy takes it.

    The README and the docstrings wrote them as SQL ("CHECK (age >= 0)"), which
    SQLAlchemy refuses: the documented form could not be constructed. CHECK and
    UNIQUE are taken as text.
    """
    if not isinstance(c, str):
        return c
    if (m := _CHECK_TEXT.match(c)):
        # As written: ':none' in it was taken for a parameter, and the table
        # made with NULL in its place.
        return CheckConstraint(m.group(1).replace(":", "\\:"))
    if (m := _UNIQUE_TEXT.match(c)):
        return UniqueConstraint(*(x.strip().strip('"') for x in m.group(1).split(",")))
    raise ValueError(
        f"{schema_class.__name__}.__table_constraints__: {c!r} is neither "
        f"'CHECK (...)' nor 'UNIQUE (...)': pass a SQLAlchemy constraint instead"
    )


def _table_from_schema(metadata: MetaData, table_name: str, schema_class: type) -> Table:
    """Build a SQLA `Table` from a dataclass schema.

    Honours field metadata: `primary_key`, `unique`, `index`, `required`,
    `foreign_key` (+ optional `on_delete`). `unique` and `index` become
    separate `Index` objects (not inline) so schema-drift `ALTER TABLE ADD
    COLUMN` + a fresh `CREATE INDEX IF NOT EXISTS` keep working uniformly.

    `foreign_key` takes `"<table>.<column>"` and resolves against the OTHER
    tables declared on the same database file, which the shared MetaData
    (`_shared_table`) is what makes possible:

        parent_id: str = field(default=None, metadata={
            "index": True, "foreign_key": "parent.id", "on_delete": "CASCADE"})

    Declaration order does not matter (SQLAlchemy resolves the reference when
    the DDL is emitted, not here), but the referenced model's AsyncDB must
    have been CONSTRUCTED — normally: its module imported — before the first
    use of this one, and must point at the same file. `PRAGMA foreign_keys=ON`
    is already set on every connection, so the constraint is enforced by
    SQLite: an orphan INSERT raises IntegrityError and `ON DELETE CASCADE`
    happens in the database, not in the application.

    Two optional class-level attributes are honoured:
      - `__unique_together__`: list of column-name tuples, e.g.
        `[("user_id", "external_id")]`. Each tuple becomes a
        `UniqueConstraint` and is registered as a valid
        composite conflict target on the AsyncDB instance.
      - `__table_constraints__`: list of raw SQL constraint strings
        (CHECK, etc.). Use `__unique_together__` for composite uniques
        — it's structurally introspectable, the raw-SQL form is not.
    """
    type_hints = get_type_hints(schema_class, include_extras=False)
    columns: list[Column] = []
    indexes: list[Index] = []

    for f in fields(schema_class):
        col_name = _validate_identifier(f.name)
        declared = type_hints.get(f.name)
        ftype = _unwrap_optional(declared)
        sa_type = _python_to_sa_type(ftype)
        was_json = _was_json_until_0_28(ftype, sa_type)

        has_default = (
            f.default is not dataclasses.MISSING
            or f.default_factory is not dataclasses.MISSING
        )
        is_optional = _get_union_origin(declared) is not None
        # `type MaybeStr = str | None`: None was refused.
        alias_optional = not is_optional and (
            type(None) in get_args(_resolve_alias(declared))
            and _get_union_origin(_resolve_alias(declared)) is not None)
        is_optional = is_optional or alias_optional
        # A column is nullable if the declared type is Optional, OR the
        # dataclass field has a default (so callers can omit it), OR the
        # metadata explicitly opts out of NOT NULL.
        nullable = (not f.metadata.get("required", True)) or has_default or is_optional

        col_args: list = [col_name, sa_type]
        if (fk := f.metadata.get("foreign_key")):
            on_delete = f.metadata.get("on_delete")
            col_args.append(
                ForeignKey(fk, ondelete=on_delete) if on_delete else ForeignKey(fk)
            )
        col = Column(
            *col_args,
            primary_key=bool(f.metadata.get("primary_key")),
            nullable=nullable and not f.metadata.get("primary_key"),
        )
        if was_json:
            col.info["esuls_was_json"] = was_json
        if alias_optional and not has_default:
            col.info["esuls_was_required"] = True
        columns.append(col)

        if f.metadata.get("unique"):
            indexes.append(Index(f"idx_{table_name}_{col_name}_unique", col, unique=True))
        if f.metadata.get("index"):
            indexes.append(Index(f"idx_{table_name}_{col_name}", col))

    # Composite UNIQUE constraints from __unique_together__.
    valid_col_names = {c.name for c in columns}
    unique_together = getattr(schema_class, "__unique_together__", ()) or ()
    composite_constraints: list[UniqueConstraint] = []
    for cols in unique_together:
        if not isinstance(cols, (tuple, list)) or len(cols) < 2:
            raise ValueError(
                f"{schema_class.__name__}.__unique_together__: each entry must be "
                f"a tuple/list of at least 2 column names; got {cols!r}"
            )
        for c in cols:
            if c not in valid_col_names:
                raise ValueError(
                    f"{schema_class.__name__}.__unique_together__: unknown column "
                    f"{c!r}; must be a declared dataclass field"
                )
        validated = tuple(_validate_identifier(c) for c in cols)
        composite_constraints.append(
            UniqueConstraint(
                *validated,
                name=f"uq_{table_name}_" + "_".join(validated),
            )
        )

    table_constraints = [
        _constraint(c, schema_class)
        for c in getattr(schema_class, "__table_constraints__", ()) or ()
    ]
    return Table(
        table_name, metadata,
        *columns,
        *indexes,
        *composite_constraints,
        *table_constraints,
    )


_class_numbers = itertools.count(1)


def _class_number(cls: Any) -> int:
    """A number of the class's own, never given again (as id() is)."""
    if (n := cls.__dict__.get("_esuls_number")) is None:
        n = cls._esuls_number = next(_class_numbers)
    return n


def _index_owners(conn: Connection) -> dict[str, str]:
    """The table of each index in the file, by the index's name."""
    return {name: table for name, table in conn.execute(text(
        "SELECT name, tbl_name FROM sqlite_master WHERE type = 'index'"))}


def _clash_free_name(index: Index, table: str) -> str:
    """An index name no other table's can be: SQLite's index names are per
    database, and `idx_user_group_code` is both user.group_code and
    user_group.code. The table name's length makes the split unambiguous."""
    cols = "_".join(c.name for c in index.columns)
    return f"idx{len(table)}_{table}_{cols}" + ("_unique" if index.unique else "")


def _unclash_index_names(conn: Connection, metadata: MetaData) -> None:
    """Rename, before they are created, the declared indexes whose name another
    table already has, in the file or among the declarations."""
    taken = _index_owners(conn)
    for table in sorted(metadata.tables.values(), key=lambda t: t.name):
        for index in table.indexes:
            owner = taken.setdefault(str(index.name), table.name)
            if owner != table.name:
                index.name = quoted_name(_clash_free_name(index, table.name), None)
                taken[index.name] = table.name
