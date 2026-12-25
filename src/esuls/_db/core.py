"""`AsyncDB`: the constructor, and the state every part of it works on.
"""
import asyncio
import inspect
from collections.abc import Callable, Mapping
from dataclasses import fields, is_dataclass
from pathlib import Path
from typing import Any, Generic

from loguru import logger
from sqlalchemy import Column, Select, Table, bindparam, select
from sqlalchemy.engine import Engine

from .block import _READ_KEYWORDS
from .common import _validate_identifier
from .connections import _SYNCHRONOUS_MODES, _declare_synchronous, _Writer
from .decimals import _DecimalDecorator
from .files import _file_at
from .models import SchemaType
from .moves import _UNKNOWN_MOVES
from .tables import _class_number, _shared_table
from .values import _EnumDecorator, _UTCDateTimeDecorator, _UUIDDecorator
from .writes import _FastRead, _FastStmt


def _init_takes(cls: type) -> tuple[str, ...] | None:
    """The names `cls(...)` takes positionally, in order, or None if it takes
    anything else. Rows are made positionally only when these are exactly the
    table's columns: an `InitVar` or an `__init__` of its own shifted every
    value after it."""
    try:
        params = list(inspect.signature(cls).parameters.values())
    except (TypeError, ValueError):
        return None
    if any(p.kind is not inspect.Parameter.POSITIONAL_OR_KEYWORD for p in params):
        return None
    return tuple(p.name for p in params)


def _row_makers(
    cls: type, names: tuple[str, ...],
) -> tuple[Callable[[Mapping[str, Any]], Any], Callable[..., Any]]:
    """`make(mapping)` and `make_row(*values)`, the values in the order of `names`."""
    # The fields `__init__` takes, then the others (`field(init=False)`): passing
    # them made every read of the table fail.
    later = {f.name for f in fields(cls) if not f.init}

    if later:
        def make(row: Mapping[str, Any]) -> Any:
            obj = cls(**{k: v for k, v in row.items() if k not in later})
            for k in later:
                if k in row:
                    object.__setattr__(obj, k, row[k])
            return obj
    else:
        def make(row: Mapping[str, Any]) -> Any:
            return cls(**row)
        if _init_takes(cls) == names:
            return make, cls            # the values as they are: no dict in between
    return make, lambda *values: make(dict(zip(names, values)))


def _columns_with_index(table: Table) -> tuple[set[str], set[str]]:
    """The columns a query can be bounded by, the primary key and those declared
    `index` or `unique`; and among them, those where a value is in one row at
    most."""
    # Not a Decimal one: it is compared by number, and its index by text cannot
    # serve that (see `_DEC_COLLATION`).
    served = {c.name for c in table.columns if not isinstance(c.type, _DecimalDecorator)}
    pk = {c.name for c in table.primary_key}
    unique = {c.name for c in table.columns if c.unique} | {
        ix.columns[0].name for ix in table.indexes if ix.unique and len(ix.columns) == 1}
    indexed = pk | unique | {c.name for ix in table.indexes for c in ix.columns}
    if len(pk) == 1:
        unique |= pk
    return indexed & served, unique & served


def _database_path(db_path: str | Path) -> Path:
    if str(db_path) in ("", ":memory:") or str(db_path).startswith("file:"):
        # Every AsyncDB on a file shares its connections, and a :memory:
        # database is one per connection; ":memory:" was a file of that
        # name in the working directory.
        raise ValueError(
            f"db_path={str(db_path)!r}: AsyncDB needs a file path; for a "
            f"throwaway database use a file in a temporary directory"
        )
    return Path(db_path).expanduser().resolve()


def _synchronous_mode(value: str) -> str:
    mode = str(value).upper()
    if mode not in _SYNCHRONOUS_MODES:
        raise ValueError(f"synchronous={mode!r}: expected one of {_SYNCHRONOUS_MODES}")
    return mode


class _Core(Generic[SchemaType]):
    """A table of a file: what is known of it before the file is opened."""

    # Operator suffixes recognised on filter kwargs (e.g. `count__gt=5`).
    # Anything else is treated as a column name (so a literal `__` in a
    # column name still works as long as the schema declares it).
    OPERATOR_MAP = frozenset({
        "gt", "lt", "gte", "lte", "neq", "like", "in", "eq",
        "is_null", "not_null", "not_in", "between",
    })

    def __init__(
        self,
        db_path: str | Path,
        table_name: str,
        schema_class: type[SchemaType],
        *,
        strict_schema: bool = False,
        synchronous: str | None = None,
    ) -> None:
        """
        `strict_schema=True` promotes schema-drift warnings (type mismatch
        between dataclass and DB, NOT NULL violated by retrofit, orphan
        columns in the DB) into `RuntimeError`. Default is to log a
        warning and proceed — useful for dev/iteration but a footgun in
        prod, hence the opt-in strict mode.

        `synchronous` sets SQLite's `PRAGMA synchronous` for the FILE:
        `"NORMAL"` (the default) or `"FULL"`. Both keep the database
        consistent; they differ on a power cut or an OS crash, where NORMAL
        can lose the last transactions it had already reported committed
        and FULL cannot: a write returns only once it is on disk. On a WAL
        file (the default) the commits do not fsync one by one: each caller
        waits for an fsync of the WAL, run in a thread after the write lock
        is released and shared by every commit that finished before it, so
        the disk's cost is paid per group, not per write — measured with 64
        concurrent tasks, durable transactions went from ~220/s to ~2,100/s.
        For the length of that fsync a reader may already see a commit that
        is not on disk yet. Every AsyncDB on the same file shares its
        connections, so
        their declarations must agree and must precede the file's first use;
        `None` takes whatever the file was declared with.
        """
        if not is_dataclass(schema_class):
            raise TypeError(f"Schema must be a dataclass, got {schema_class}")
        if synchronous is not None:
            synchronous = _synchronous_mode(synchronous)
        self.db_path = _database_path(db_path)
        self._path_str = str(self.db_path)
        self._file = _file_at(self._path_str)
        if synchronous is not None:
            _declare_synchronous(self._file, synchronous)
        self.schema_class = schema_class
        self.table_name = _validate_identifier(table_name)
        self.strict_schema = strict_schema
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

        # Migrations convention: `./migrations/` next to the db file.
        # Probed on every `_init_or_migrate_schema`; an absent or empty
        # directory is silently a no-op (so callers without migrations
        # pay no cost). Per-instance attribute so users can override it
        # for testing without monkeypatching constants.
        self.migrations_dir: Path = self.db_path.parent / "migrations"

        # Validate field identifiers up front so a bad schema fails at
        # construction time rather than on first save.
        for f in fields(schema_class):
            _validate_identifier(f.name)

        # Whitelist used by `_validate_column` to gate every column-name
        # interpolated into SQL (filter keys, order_by, update_fields kwargs).
        self._valid_columns: frozenset[str] = frozenset(
            f.name for f in fields(schema_class)
        )
        # Columns individually eligible as upsert conflict targets.
        self._conflict_targets: set[str] = {
            f.name for f in fields(schema_class)
            if f.metadata.get("primary_key") or f.metadata.get("unique")
        }
        # Composite conflict targets declared via `__unique_together__`.
        # Stored as frozensets so the caller can pass the columns in any
        # order: `on_conflict=("a", "b")` matches `[("b", "a")]`.
        unique_together = getattr(schema_class, "__unique_together__", ()) or ()
        self._composite_conflict_targets: set[frozenset[str]] = {
            frozenset(cols) for cols in unique_together
        }
        # Of the class, not of its name: a second `Order` from another module,
        # or the same with strict_schema, found the table "ready" and was never
        # checked against it.
        self._db_key = (self.table_name, _class_number(schema_class), strict_schema)

        # Build the SQLA Table synchronously — pure-Python, no I/O. The
        # MetaData is shared with every other AsyncDB on this file so that a
        # `foreign_key` can find the table it points at (see `_shared_table`).
        self._metadata, self._table = _shared_table(
            self._file, self.table_name, schema_class
        )
        # Engines + schema flag cached on the instance: every call used to walk
        # a WeakKeyDictionary keyed on the running loop and a dict keyed on the
        # path just to reach them, and at 4 microseconds of actual query that
        # bookkeeping is not a rounding error.
        self._engines: tuple[_Writer, Engine] | None = None
        self._schema_ready = False
        # The background rewrite of dates stored in another zone, if started.
        self._datetimes_fixed: asyncio.Task | None = None
        self._last_moves = _UNKNOWN_MOVES
        # Point-write statements compiled once per shape (see `_FastStmt`).
        self._fast_cache: dict[tuple, _FastStmt] = {}
        self._keyword_columns = bool(self._valid_columns & {"max_retries", "conn"})
        shadowed = sorted(self._valid_columns & _READ_KEYWORDS)
        if shadowed:
            logger.warning(
                f"{schema_class.__name__}: column(s) {shadowed} have the name of a "
                f"parameter of find()/aggregate()/stream(), which takes the keyword: "
                f"filter them as {shadowed[0]}__eq=..."
            )
        # created_at / updated_at are set by esuls only when they are dates: a
        # schema with `updated_at: float` failed every save.
        self._stamps_created, self._stamps_updated = (
            isinstance(getattr(self._table.c.get(n), "type", None), _UTCDateTimeDecorator)
            for n in ("created_at", "updated_at")
        )
        # A row as an object: from a mapping, and from its values in the order of
        # the table's columns.
        self._make, self._make_row = _row_makers(
            schema_class, tuple(c.name for c in self._table.columns))
        # The compiled reads `find()` took, by the shape of its arguments.
        self._find_plans: dict[tuple, Any] = {}
        self._by_id: _FastRead | None = None
        self._pk_target: tuple[str, ...] | None = None
        # (loop, connection, sqlite3 connection) of the loop's shared reader.
        self._hot_read: tuple | None = None
        # Enum columns, and how a value written to them is checked.
        self._enum_columns: dict[str, Callable[[Any], Any]] = {
            c.name: c.type.coerce for c in self._table.columns
            if isinstance(c.type, (_EnumDecorator, _UUIDDecorator))
        }
        # What `_bounded()` reads to decide whether a read runs inline or goes to
        # a thread.
        self._indexed_columns, self._unique_columns = _columns_with_index(self._table)

    @property
    def _stmt_by_id(self) -> Select[Any]:
        """`SELECT * FROM <table> WHERE id = :pk_value`, built once per instance.

        The bind name is deliberately not a column name, so it cannot collide
        with the schema whatever it declares.
        """
        stmt = self.__dict__.get("_stmt_by_id_cache")
        if stmt is None:
            stmt = select(self._table).where(self._pk_column() == bindparam("pk_value"))
            self.__dict__["_stmt_by_id_cache"] = stmt
        return stmt

    def _pk_column(self) -> Column:
        """The primary key, whatever its name: one declared `primary_key` and not
        named `id` made every save fail on `ON CONFLICT (id)`."""
        pk = list(self._table.primary_key.columns)
        if len(pk) != 1:
            raise ValueError(
                f"{self.schema_class.__name__}: by-key operations need a single "
                f"primary key column; this table has {[c.name for c in pk]}"
            )
        return pk[0]

    def _forget_engines(self) -> None:
        """A connection was found closed: look the file's engines up again.

        The instance's own cache only. The engines are shared by the file's
        other instances, possibly in the middle of a write.
        """
        self._file.here().drop_read_conn()
        self._engines = None
        self._schema_ready = False
