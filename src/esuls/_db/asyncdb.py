"""`AsyncDB`, put together.
"""
import asyncio
import inspect
from dataclasses import fields, is_dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Generic, Optional, Type, Union

from loguru import logger
from sqlalchemy import bindparam, select
from sqlalchemy.engine import Engine

from .common import _validate_identifier
from .values import _EnumDecorator, _UTCDateTimeDecorator, _UUIDDecorator
from .decimals import _DecimalDecorator
from .tables import _class_number, _shared_table
from .connections import _SYNCHRONOUS_MODES, _Writer, _declare_synchronous
from .block import _READ_KEYWORDS
from .moves import _UNKNOWN_MOVES
from .writes import _FastRead, _FastStmt
from .files import _file_at
from .models import SchemaType
from .filters import _Filters
from .stored import _StoredValues
from .drift import _Drift
from .schema import _Schema
from .lifecycle import _Lifecycle
from .transactions import _Transactions
from .reading import _Reading
from .writing import _Writing


def _init_takes(cls) -> Optional[tuple]:
    """The names `cls(...)` takes positionally, in order, or None if it takes
    anything else. Rows are made positionally only when these are exactly the
    table's columns: an `InitVar` or an `__init__` of its own shifted every
    value after it (found re-running the audit on 0.27.0)."""
    try:
        params = list(inspect.signature(cls).parameters.values())
    except (TypeError, ValueError):
        return None
    if any(p.kind is not inspect.Parameter.POSITIONAL_OR_KEYWORD for p in params):
        return None
    return tuple(p.name for p in params)


class AsyncDB(
    _Filters, _StoredValues, _Drift, _Schema, _Lifecycle, _Transactions, _Reading, _Writing,
    Generic[SchemaType],
):
    """Async SQLite layer with dataclass schemas, built on SQLAlchemy Core.

    Locks and engines are scoped to the running event loop via the
    per-loop registry — the same AsyncDB instance can be used across
    multiple `asyncio.run()` calls without `bound to a different event
    loop` crashes.
    """

    # Operator suffixes recognised on filter kwargs (e.g. `count__gt=5`).
    # Anything else is treated as a column name (so a literal `__` in a
    # column name still works as long as the schema declares it).
    OPERATOR_MAP = frozenset({
        "gt", "lt", "gte", "lte", "neq", "like", "in", "eq",
        "is_null", "not_null", "not_in", "between",
    })

    def __init__(
        self,
        db_path: Union[str, Path],
        table_name: str,
        schema_class: Type[SchemaType],
        *,
        strict_schema: bool = False,
        synchronous: Optional[str] = None,
    ):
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
            synchronous = str(synchronous).upper()
            if synchronous not in _SYNCHRONOUS_MODES:
                raise ValueError(
                    f"synchronous={synchronous!r}: expected one of {_SYNCHRONOUS_MODES}"
                )

        if str(db_path) in ("", ":memory:") or str(db_path).startswith("file:"):
            # Every AsyncDB on a file shares its connections, and a :memory:
            # database is one per connection; ":memory:" was a file of that
            # name in the working directory.
            raise ValueError(
                f"db_path={str(db_path)!r}: AsyncDB needs a file path; for a "
                f"throwaway database use a file in a temporary directory"
            )
        self.db_path = Path(db_path).expanduser().resolve()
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
        # or the same with strict_schema, found the table "ready" and was
        # never checked against it (the audit of 0.30.0).
        self._last_moves = _UNKNOWN_MOVES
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
        self._engines: Optional[tuple[_Writer, Engine]] = None
        self._schema_ready = False
        # The background rewrite of dates stored in another zone, if started.
        self._datetimes_fixed: "Optional[asyncio.Task]" = None
        # Point-write statements compiled once per shape (see `_FastStmt`).
        self._fast_cache: Dict[tuple, _FastStmt] = {}
        self._keyword_columns = bool(self._valid_columns & {"max_retries", "conn"})
        shadowed = sorted(self._valid_columns & _READ_KEYWORDS)
        if shadowed:
            logger.warning(
                f"{schema_class.__name__}: column(s) {shadowed} have the name of a "
                f"parameter of find()/aggregate()/stream(), which takes the keyword: "
                f"filter them as {shadowed[0]}__eq=..."
            )
        # created_at / updated_at are set by esuls only when they are dates: a
        # schema with `updated_at: float` failed every save (the 0.23.1 audit,
        # C12).
        self._stamps_created, self._stamps_updated = (
            isinstance(getattr(self._table.c.get(n), "type", None), _UTCDateTimeDecorator)
            for n in ("created_at", "updated_at")
        )
        # Rows are built with the fields `__init__` takes; the others
        # (`field(init=False)`) set afterwards: passing them made every read
        # of the table fail.
        later = {f.name for f in fields(schema_class) if not f.init}
        if later:
            def _make(row, _cls=schema_class, _later=later):
                obj = _cls(**{k: v for k, v in row.items() if k not in _later})
                for k in _later:
                    if k in row:
                        object.__setattr__(obj, k, row[k])
                return obj
            self._make = _make
        else:
            self._make = lambda row, _cls=schema_class: _cls(**row)
        # A whole row, in the table's column order, as an object: positionally
        # when the dataclass takes its fields in that order, without a dict.
        names = tuple(c.name for c in self._table.columns)
        if not later and _init_takes(schema_class) == names:
            self._make_row = schema_class
        else:
            self._make_row = lambda *r, _k=names, _m=self._make: _m(dict(zip(_k, r)))
        # The compiled reads `find()` took, by the shape of its arguments.
        self._find_plans: Dict[tuple, Any] = {}
        self._by_id: Optional[_FastRead] = None
        self._pk_target: Optional[tuple] = None
        # (loop, connection, sqlite3 connection) of the loop's shared reader.
        self._hot_read: Optional[tuple] = None
        # Enum columns, and how a value written to them is checked.
        self._enum_columns: Dict[str, Callable[[Any], Any]] = {
            c.name: c.type.coerce for c in self._table.columns
            if isinstance(c.type, (_EnumDecorator, _UUIDDecorator))
        }
        # Columns a query can be BOUNDED by: the primary key and anything
        # declared `index` or `unique`. `_bounded()` reads this to decide
        # whether a read runs inline or goes to a thread.
        self._indexed_columns: set[str] = {c.name for c in self._table.primary_key}
        for _idx in self._table.indexes:
            self._indexed_columns.update(c.name for c in _idx.columns)
        self._indexed_columns.update(
            c.name for c in self._table.columns if c.unique or c.primary_key
        )
        # Not a Decimal one: it is compared by number, and its index by text
        # cannot serve that (see `_DEC_COLLATION`).
        self._indexed_columns.difference_update(
            c.name for c in self._table.columns if isinstance(c.type, _DecimalDecorator)
        )
        # Those where a value is in one row at most.
        pk = [c.name for c in self._table.primary_key]
        self._unique_columns: set[str] = set(pk) if len(pk) == 1 else set()
        self._unique_columns.update(c.name for c in self._table.columns if c.unique)
        self._unique_columns.update(
            ix.columns[0].name for ix in self._table.indexes
            if ix.unique and len(ix.columns) == 1
        )
        self._unique_columns &= self._indexed_columns
        # Those whose index gives the order: not the numbers of an Enum kept as
        # text, sorted by CAST.
        self._sorted_columns: set[str] = {
            c.name for c in self._table.columns if c.name in self._indexed_columns
            and not getattr(c.type, "text_column", False)
        }

    # ──────────────── engines + write lock ────────────────

    @property
    def _stmt_by_id(self):
        """`SELECT * FROM <table> WHERE id = :pk_value`, built once per instance.

        The bind name is deliberately not a column name, so it cannot collide
        with the schema whatever it declares.
        """
        stmt = self.__dict__.get("_stmt_by_id_cache")
        if stmt is None:
            stmt = select(self._table).where(self._pk_column() == bindparam("pk_value"))
            self.__dict__["_stmt_by_id_cache"] = stmt
        return stmt
