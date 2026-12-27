"""A dataclass as a table. Also what an existing table's definition says, read from
its SQL: CHECKs and defaults.
"""
import dataclasses
import enum
import itertools
import re
import sqlite3
import uuid
import weakref
from collections import Counter
from collections.abc import Iterator, Sequence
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

    The same class again gives the same Table (`_tables_of`), for as long as the file is known:
    what the check of the table finds is written there (`_read_numbers_from_text`), and is not
    looked for again (`_Opened.ready`). A different one on the same table, as when a dataclass has
    gained a column, takes its place in the MetaData: the newest declaration says what the
    caller wants, and the live table is brought to it. Even with the same columns: `index`
    and `unique` are in the Table's indexes.
    """
    with _db_state_guard:
        metadata, of_class = file.metadata, _tables_of(schema_class).setdefault(file, {})
        table = of_class.get(table_name)
        if table is None:
            existing = metadata.tables.get(table_name)
            if existing is not None:
                logger.debug(
                    f"table {table_name!r} on {file.path} re-declared by "
                    f"{schema_class.__name__}; the previous declaration is replaced"
                )
                metadata.remove(existing)
            table = of_class[table_name] = _table_from_schema(metadata, table_name, schema_class)
        else:
            _hold(metadata, table)
        return metadata, table


class _Tables(weakref.WeakKeyDictionary):
    """The Tables of a class, by file and by name. On the class: a Table refers to it when a
    field does (`_WithTheCallers`), and a file that had them would keep it for good."""

    def __init__(self, cls: type) -> None:
        super().__init__()
        # A class made with the names of another has got these too.
        self.of = weakref.ref(cls)

    def __reduce__(self) -> tuple[type[_Tables], tuple[type]]:
        return _Tables, (object,)       # of no class: `cloudpickle` of one for another process


def _tables_of(cls: Any) -> _Tables:
    tables = cls.__dict__.get("_esuls_tables")
    if tables is None or tables.of() is not cls:
        tables = cls._esuls_tables = _Tables(cls)
    return tables


def _hold(metadata: MetaData, table: Table) -> None:
    """Have the MetaData hold this Table, in place of another of the same name."""
    current = metadata.tables.get(table.name)
    if current is not table:
        if current is not None:
            metadata.remove(current)
        metadata._add_table(table.name, table.schema, table)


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
        # Stored as what it stands for. Up to 0.28 it was JSON text: old rows are
        # rewritten (`_settle_old_json`), and each type reads that text meanwhile
        # (`_unquoted`).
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
        # SQLAlchemy's DateTime(timezone=True) loses the offset on SQLite.
        return _UTCDateTimeDecorator()
    if ftype is date:
        return Date()
    if ftype is time:
        # Neither SQLite nor SQLAlchemy's Time() on it have one.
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

# A name may have in it a `$`, and any character past ASCII but U+FEFF.
_SQL_TOKEN = re.compile(
    r"--[^\n]*|/\*.*?\*/|('(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|`(?:[^`]|``)*`|\[[^\]]*\]"
    r"|[\w.$\x80-\ufefe\uff00-\U0010ffff]+|[<>=!|]+|\S)", re.DOTALL)


def _sql_words(sql: str) -> Iterator[tuple[str, str]]:
    """Each token of the SQL but the comments: to compare, without the case and the quotes of
    names, and as it is written."""
    for written in _SQL_TOKEN.findall(sql):         # "" for a comment
        token = written
        if token[:1] in ('"', "`", "[") and token[1:-1].lower() != "check":
            token = token[1:-1]
        if token:
            yield token if token[:1] == "'" else token.lower(), written


def _sql_tokens(sql: str) -> tuple[str, ...]:
    """SQL as its tokens, to compare: without comments, spaces, the case and the
    quotes of names, and the parentheses around it all."""
    return _bare([token for token, _ in _sql_words(sql)])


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


def _checks_in(ddl: str) -> dict[tuple[str, ...], str]:
    """The CHECKs of a CREATE TABLE, each with its name, or "": none too if another constraint
    has the same name, as DROP CONSTRAINT takes away the first."""
    tokens, written = zip(*_sql_words(ddl), strict=True)
    names = {i: _name_in(written[i]) for i in range(1, len(tokens))
             if written[i - 1].lower() == "constraint"}
    given = Counter(name.lower() for name in names.values())

    def _name(i: int) -> str:
        name = names.get(i, "")
        return name if given[name.lower()] == 1 else ""

    # The tokens as they are, to be compared: joined and read again, one like
    # `"in progress"` would be two.
    return {_bare(tokens[i + 1:_closes(tokens, i + 1) + 1]): _name(i - 1)
            for i in range(len(tokens) - 1) if tokens[i] == "check" and tokens[i + 1] == "("}


def _name_in(written: str) -> str:
    """A name without the quotes it is written with."""
    quote = written[0]
    if quote == "[":
        return written[1:-1]
    return written[1:-1].replace(quote * 2, quote) if quote in "\"'`" else written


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
    """A `__table_constraints__` entry as SQLAlchemy takes it: CHECK and UNIQUE may be
    written as SQL."""
    if not isinstance(c, str):
        return c
    if (m := _CHECK_TEXT.match(c)):
        # As written: SQLAlchemy would take a ':none' in it for a parameter.
        return CheckConstraint(m.group(1).replace(":", "\\:"))
    if (m := _UNIQUE_TEXT.match(c)):
        return UniqueConstraint(*(x.strip().strip('"') for x in m.group(1).split(",")))
    raise ValueError(
        f"{schema_class.__name__}.__table_constraints__: {c!r} is neither "
        f"'CHECK (...)' nor 'UNIQUE (...)': pass a SQLAlchemy constraint instead"
    )


def _table_from_schema(metadata: MetaData, table_name: str, schema_class: type) -> Table:
    """The SQLAlchemy `Table` of a dataclass.

    From the metadata of each field: `primary_key`, `unique`, `index`, `required`,
    `foreign_key`, `on_delete`. `unique` and `index` become `Index` objects, which can
    be added to a table that exists.

    `foreign_key` names a column of another table of the same file:

        parent_id: str = field(default=None, metadata={
            "index": True, "foreign_key": "parent.id", "on_delete": "CASCADE"})

    The order of declaration does not matter, but the AsyncDB of the other table must
    have been constructed before the first use of this one.

    From the class:
      - `__unique_together__`: tuples of columns, e.g. `[("user_id", "external_id")]`,
        each a UNIQUE and a target for `on_conflict`.
      - `__table_constraints__`: other constraints, as SQL.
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
    """The table of each index in the file, by the index's name in lower case: SQLite takes
    `idx_User_id` and `idx_user_id` for one name."""
    return {row.name: row.tbl_name for row in conn.execute(text(
        "SELECT lower(name) AS name, tbl_name FROM sqlite_master WHERE type = 'index'"))}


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
            owner = taken.setdefault(str(index.name).lower(), table.name)
            if owner.lower() != table.name.lower():
                index.name = quoted_name(_clash_free_name(index, table.name), None)
                taken[index.name.lower()] = table.name
