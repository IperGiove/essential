"""`AsyncDB`: `get_by_id`, `find`, `count`, `aggregate`, `stream` and the others.
"""
import asyncio
import sqlite3
import weakref
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from time import monotonic
from typing import Any

import sqlalchemy.exc as sa_exc
from sqlalchemy import Integer, Select, and_, bindparam, func, literal, literal_column, select
from sqlalchemy import cast as sa_cast
from sqlalchemy.engine import Connection, Dialect, Engine
from sqlalchemy.sql.elements import ClauseElement, ColumnElement
from sqlalchemy.types import NullType

from .connections import _dbapi_of
from .decimals import _decimal_ordered, _DecimalDecorator
from .filters import _Filters
from .models import SchemaType
from .threads import _INLINE_LIMIT, _YIELD_EVERY, _in_thread_to_the_end, _yielded
from .transactions import _Transactions
from .values import _EnumDecorator, _FromJSONText
from .writes import _FAST_FILTER_OPS, _FAST_READS, _NOT_NOW, _FastRead

type _OrderBy = str | Sequence[str] | None
# What `find()` was asked, once checked: the filters (column, operator, flag of a
# null test, values), the ordering (column, descending), LIMIT and OFFSET.
type _FindSpec = tuple[
    list[tuple[str, str, bool | None, tuple[Any, ...]]], tuple[tuple[str, bool], ...],
    int | None, int | None,
]
# The compiled read, whether it runs inline, and where each parameter comes from:
# (its name, the filter, which of the filter's two values).
type _FindPlan = tuple[_FastRead, bool, tuple[tuple[str, str, int | None], ...]]


def _first(value: Any, *_: Any) -> Any:
    return value


def _value_shape(value: Any) -> Any:
    """What of a filter value decides how `find()` compiles it: its type, and
    for a bool (a null test's flag) or a pair (`between`) the value's own."""
    kind = type(value)
    if kind is bool:
        return value
    if (kind is tuple or kind is list) and len(value) == 2:
        return kind, type(value[0]), type(value[1])
    return kind             # a long one's types were 48 MB of keys


def _ordering(order_by: str | Iterable[str] | None) -> _OrderBy:
    """`order_by`, once for all the places that go through it: an iterator was
    empty at the second, the rows came unsorted, and so did those of every
    later call of the same shape."""
    if order_by is None or isinstance(order_by, (str, list, tuple)):
        return order_by
    return list(order_by)


def _as_list(names: str | Iterable[str] | None) -> list[str]:
    if names is None:
        return []
    return [names] if isinstance(names, str) else list(names)


class _Reading(_Filters[SchemaType], _Transactions[SchemaType]):
    """The reads of an `AsyncDB`."""

    def _bounded(self, filters: dict[str, Any], limit: int | None, order_by: _OrderBy = None,
                 offset: int | None = None, *, rows: bool = True) -> bool:
        """Is this read guaranteed to touch a bounded slice of the table?

        The whole point of executing inline is that a point read is 4
        microseconds — a thread hop costs ten times that. But the same code path
        also serves `find()` over a million rows, and THAT must not sit on the
        event loop. So the split is by what the query can touch, not by which
        method was called: a LIMIT, or a filter on the primary key / an indexed
        / a unique column, means SQLite walks an index and stops. Anything else
        may scan, and a scan goes to a thread.

        Deliberately conservative: an unindexed filter is treated as a scan even
        when it happens to match two rows, because the schema is what we can
        check and the data is not.
        """
        # A range on an index may read the whole table, as `find(n__gte=0)`
        # did, on the loop: every task of the process stood still meanwhile. An
        # equality reads the rows that have that value: one on a unique column,
        # any number on another index, where `find(name="a")` made 100,000
        # objects in 212 ms on the loop, and an `in` of 40,000 ids as many.
        # Rows that are only counted (`rows=False`) cost little each. A LIMIT
        # bounds the work only when SQLite can stop early: no filter it has to
        # test row by row (`exists(kind="zzz")` read the table to find
        # nothing), no ORDER BY on a column without an index (it sorts
        # everything first), and not a limit of 100,000, or an OFFSET that
        # reads 390,000 rows to skip them.
        small = (type(limit) is int and type(offset) in (int, type(None))
                 and 0 <= limit and limit + (offset or 0) <= _INLINE_LIMIT)
        on_index = bool(filters)
        for key, value in filters.items():
            name, op = self._split_key(key)
            if name not in self._indexed_columns or op not in ("eq", "in"):
                on_index = False
                continue
            if op == "in" and (not isinstance(value, (list, tuple, set, frozenset))
                               or len(value) > _INLINE_LIMIT):
                on_index = False
                continue
            if name in self._unique_columns:
                return True
        # SQLite uses one index: a second filter, indexed or not, is tested row
        # by row, and so is a second ORDER BY column sorted (300,000 rows held
        # the loop 50-95 ms, 2 million 290-490).
        if on_index and len(filters) == 1 and (not rows or small and not order_by):
            return True
        if not small or filters:
            return False
        orders = [order_by] if isinstance(order_by, str) else list(order_by or ())
        return not orders or (len(orders) == 1 and self._index_sorts(str(orders[0])))

    def _index_sorts(self, order: str) -> bool:
        """Whether an index gives this order. Not that of numbers kept as text,
        sorted by CAST (known once the table is ready)."""
        name = order.removeprefix("-")
        return name in self._indexed_columns and not getattr(
            self._table.c[name].type, "text_column", False)

    async def _read[T](self, fn: Callable[[Connection], T], *, bounded: bool) -> T:
        """Execute a read: inline when bounded, in a worker thread otherwise."""
        _, reader = await self._ensure_engines()
        if not self._schema_ready:
            tx = self._pending_tx()
            if tx is not None:
                return fn(tx)

        def _run() -> T:
            with reader.connect() as conn:
                return fn(conn)

        if not bounded:
            return await asyncio.to_thread(_run)

        # Bounded reads share ONE connection per (db file, event loop) instead of
        # checking one out per query: the pool checkout, the Connection object and
        # the checkout/checkin events cost more than the query itself. Measured on
        # a point read, 0.076 ms per checkout against 0.044 shared — 1.7x.
        #
        # Safe for exactly the reason the sync layer exists: a bounded read has no
        # `await` inside, so the loop cannot interleave a second query onto this
        # connection, and the connection never leaves the loop's thread (the
        # thread path above keeps taking its own from the pool).
        conn = self._loop_read_conn(reader)
        try:
            result = fn(conn)
        except BaseException:
            # Any failure retires the shared connection rather than leaving a
            # broken one cached for every later read — or one still in the read
            # transaction the failed query began: every later read, on either
            # path, saw that snapshot and nothing written since. An int past 64
            # bits or a lone surrogate in a filter was enough, and neither is a
            # database error.
            self._file.here().drop_read_conn()
            raise
        # END THE READ TRANSACTION — not optional, and not obvious. SQLAlchemy
        # opens one on first execute and holds it until told otherwise, so a
        # connection living for the life of the process would keep serving the
        # snapshot it first saw (a row written a second ago invisible forever) and
        # SQLite could never checkpoint the WAL past that open read.
        # `isolation_level="AUTOCOMMIT"` does NOT prevent it here: the `begin`
        # listener this module installs — so migrations get transactional DDL —
        # fires anyway and emits a real BEGIN. Measured: with the rollback the
        # shared connection is still 1.7x a checkout, so the snapshot was the
        # expensive part, not the rollback.
        conn.rollback()
        return result

    def _loop_read_conn(self, reader: Engine) -> Connection:
        """The per-loop shared read connection, opened on first use.

        Opened with AUTOCOMMIT as a belt-and-braces measure; what actually keeps
        it honest is the `rollback()` after every read in `_read` — see the note
        there, because the option alone does NOT stop this module's own `begin`
        listener from opening a transaction.
        """
        here = self._file.here()
        conn = here.read_conn
        if conn is not None and conn.engine is not reader:
            # Closed in another loop, and opened again: this one read the old
            # file for good.
            here.drop_read_conn()
            conn = None
        if conn is None or conn.closed:
            conn = reader.connect().execution_options(isolation_level="AUTOCOMMIT")
            here.read_conn = conn
        return conn

    def _fast_read(self, key: tuple[Any, ...], build: Callable[[], Select[Any]],
                   dialect: Dialect) -> _FastRead:
        """The compiled SELECT for `key`, compiling it on first use."""
        query = self._fast_cache.get(key)
        if query is None:
            query = _FastRead(build(), dialect)
            if len(self._fast_cache) >= 256:     # shapes are few; never unbounded
                self._fast_cache.clear()
            self._fast_cache[key] = query
        return query

    def _shared_read_dbapi(self, reader: Engine) -> sqlite3.Connection:
        """The sqlite3 connection of this loop's shared reader, without the
        per-loop registry and SQLAlchemy's properties at every read."""
        loop = asyncio.get_running_loop()
        hot = self._hot_read
        if (hot is not None and hot[0]() is loop and not hot[1].closed
                and hot[1].engine is reader):
            return hot[2]
        conn = self._loop_read_conn(reader)
        dbapi = _dbapi_of(conn)
        # The loop by a weak reference: an ended loop must go (B10).
        self._hot_read = (weakref.ref(loop), conn, dbapi)
        return dbapi

    def _fast_read_rows(
        self, reader: Engine, query: _FastRead, values: dict[str, Any],
        conn: Connection | None = None, make: Callable[..., Any] | None = None,
    ) -> list[Any]:
        """Run a compiled read: on `conn`, from a thread, or on this loop's
        shared read connection.

        Inline, like every bounded read (`_read`): no await inside, so nothing
        can interleave on the connection. A failure retires the connection,
        as `_read` does.
        """
        if conn is None and not self._schema_ready:
            conn = self._pending_tx()
        if conn is not None:
            dbapi = _dbapi_of(conn)
            return query.rows(dbapi, values) if make is None else query.objects(dbapi, values, make)
        dbapi = self._shared_read_dbapi(reader)
        try:
            return query.rows(dbapi, values) if make is None else query.objects(dbapi, values, make)
        except sa_exc.SQLAlchemyError:
            self._file.here().drop_read_conn()
            raise

    def _find_spec(
        self, filters: dict[str, Any], order_by: _OrderBy, limit: int | None, offset: int | None,
    ) -> _FindSpec | None:
        """`find()`'s arguments in the shape the compiled path takes, or None.

        None sends the call down SQLAlchemy's path, which also owns every
        error message: anything unusual — an unknown column or operator, `in`
        (its SQL changes with the list's length), a None (`= NULL` is not
        `IS NULL`), a column or expression as the value, a non-int LIMIT —
        simply isn't taken here.
        """
        if not _FAST_READS:
            return None
        if any(type(x) is not int for x in (limit, offset) if x is not None):
            return None
        terms: list[tuple[str, str, bool | None, tuple[Any, ...]]] = []
        for key, value in filters.items():
            name, op = self._split_key(key)
            if name not in self._valid_columns or op not in _FAST_FILTER_OPS:
                return None
            if op in ("is_null", "not_null"):
                # The flag is written in the SQL, and the plans are kept by the
                # value's type: 1 and 0 would share one. Anything but a bool
                # takes SQLAlchemy's path.
                if type(value) is not bool:
                    return None
                terms.append((name, op, value, ()))
                continue
            if op == "between":
                if not isinstance(value, (tuple, list)) or len(value) != 2:
                    return None
                values = tuple(value)
            else:
                values = (value,)
            for v in values:
                if v is None or isinstance(v, ClauseElement) or hasattr(v, "__clause_element__"):
                    return None
            terms.append((name, op, None, values))
        orders = []
        if order_by:
            for entry in [order_by] if isinstance(order_by, str) else order_by:
                if not isinstance(entry, str):
                    return None
                desc = entry.startswith("-")
                name = entry[1:] if desc else entry
                if name not in self._valid_columns:
                    return None
                orders.append((name, desc))
        return terms, tuple(orders), limit, offset

    async def _compiled_read(
        self, kind: str, filters: dict[str, Any], order_by: _OrderBy, limit: int | None,
        offset: int | None, make: Callable[..., Any],
    ) -> tuple[bool, Any]:
        """(True, rows made by `make`) for a read the compiled path takes, or
        (False, None) for SQLAlchemy's. `kind`: "find", "count" or "exists".

        What a call compiles to depends on its shape only: which filters, the
        types of their values, the ordering, the LIMIT. Worked out once per
        shape, it costs a dict lookup afterwards instead of SQLAlchemy's type
        questions: `find(email=x, limit=10)` 10.7 µs -> 4.9, against 2.8 for
        the same SELECT in sqlite3.
        """
        try:
            shape = (
                kind, tuple(filters), tuple([_value_shape(v) for v in filters.values()]),
                order_by if order_by is None or isinstance(order_by, str) else tuple(order_by),
                limit if type(limit) is int else type(limit),
                offset if type(offset) is int else type(offset),
            )
            plan = self._find_plans.get(shape, _NOT_NOW)
        except TypeError:                   # something unhashable: no plan
            shape, plan = None, None
        engines = self._engines
        if self._schema_ready and engines is not None and monotonic() - _yielded.t <= _YIELD_EVERY:
            reader = engines[1]                 # what `_ensure_engines` would do
        else:
            _, reader = await self._ensure_engines()
        if plan is _NOT_NOW:
            plan = self._find_plan(kind, filters, order_by, limit, offset, reader.dialect)
            if len(self._find_plans) >= 256:
                self._find_plans.clear()
            self._find_plans[shape] = plan
        if plan is None:
            return False, None
        query, bounded, binds = plan
        values = {name: filters[k] if j is None else filters[k][j] for name, k, j in binds}
        if bounded or (not self._schema_ready and self._pending_tx() is not None):
            return True, self._fast_read_rows(reader, query, values, None, make)

        # Compiled too, in a thread on a connection of the pool.
        def _in_thread() -> list[Any]:
            with reader.connect() as conn:
                return self._fast_read_rows(reader, query, values, conn, make)
        return True, await asyncio.to_thread(_in_thread)

    def _find_plan(
        self, kind: str, filters: dict[str, Any], order_by: _OrderBy, limit: int | None,
        offset: int | None, dialect: Dialect,
    ) -> _FindPlan | None:
        """(compiled read, runs inline, where each parameter comes from) for a
        read of this shape, or None for SQLAlchemy's path."""
        spec = self._find_spec(filters, order_by, limit, offset)
        if spec is None:
            return None
        call = self._fast_find_call(spec, dialect)
        if call is None:
            return None
        key, _ = call
        key = (kind, *key[1:])
        query = self._fast_read(key, lambda: self._build_fast_find(key), dialect)
        names = list(filters)
        binds = tuple(
            (f"f{i}_{j}", names[i], j if op == "between" else None)
            for i, (_, op, _, operands) in enumerate(spec[0])
            for j in range(len(operands))
        )
        return query, self._bounded(filters, limit, order_by, offset,
                                    rows=kind != "count"), binds

    def _fast_find_call(
        self, spec: _FindSpec, dialect: Dialect,
    ) -> tuple[tuple[Any, ...], dict[str, Any]] | None:
        """(cache key, bind values) for a `_find_spec`, or None.

        None when a value would not be bound as the column binds it: SQLAlchemy
        types a compared value with `coerce_compared_value`, which for an int
        against a Float column is Integer, not Float. The compiled statement
        binds with the column's type, so it is taken only when that gives the
        same parameter — the same type, or two types that pass values through
        untouched.
        """
        terms, orders, limit, offset = spec
        shape = []
        values: dict[str, Any] = {}
        for i, (name, op, flag, operands) in enumerate(terms):
            col_type = self._table.c[name].type
            for j, v in enumerate(operands):
                coerced = col_type.coerce_compared_value(_FAST_FILTER_OPS[op], v)
                if coerced is not col_type and not (
                    coerced.dialect_impl(dialect).bind_processor(dialect) is None
                    and col_type.dialect_impl(dialect).bind_processor(dialect) is None
                ):
                    return None
                values[f"f{i}_{j}"] = v
            shape.append((name, op, flag))
        # LIMIT and OFFSET are written in the SQL, not bound: SQLite runs
        # `LIMIT 10` ~2 µs faster than `LIMIT ?` (measured: 4.1 against 6.4
        # for a lookup by index). They are ints, checked by `_find_spec`, and
        # a statement is compiled per value used.
        return ("find", tuple(shape), orders, limit, offset), values

    def _build_fast_find(self, key: tuple) -> Select[Any]:
        """The SELECT for a `_fast_find_call` key, its values as named bindparams."""
        kind, shape, orders, limit, offset = key
        if kind == "count":
            stmt = select(func.count()).select_from(self._table)
        elif kind == "exists":
            stmt = select(literal_column("1")).select_from(self._table)
        else:
            stmt = select(self._table)
        for i, (name, op, flag) in enumerate(shape):
            col = self._table.c[name]
            if op in ("is_null", "not_null"):
                clause = self._apply_op(col, op, flag)
            elif op == "between":
                clause = col.between(
                    bindparam(f"f{i}_0", type_=col.type), bindparam(f"f{i}_1", type_=col.type)
                )
            else:
                clause = self._apply_op(col, op, bindparam(f"f{i}_0", type_=col.type))
            stmt = stmt.where(clause)
        for name, desc in orders:
            col = self._table.c[name]
            stmt = stmt.order_by(col.desc() if desc else col.asc())
        if limit is not None:
            stmt = stmt.limit(literal_column(str(int(limit))))
        elif offset is not None:
            stmt = stmt.limit(literal_column("-1"))  # SQLite refuses OFFSET without LIMIT
        if offset is not None:
            stmt = stmt.offset(literal_column(str(int(offset))))
        return stmt

    async def get_by_id(
        self, record_id: str | int
    ) -> SchemaType | None:
        """Fetch by primary key. Accepts `str` (UUID/IdModel/TimestampedModel)
        or `int` (IntIdModel) since the PK type depends on the schema."""
        # The statement is built ONCE (see `_stmt_by_id`) and the id travels as a
        # bound parameter. Rebuilding it per call meant SQLAlchemy coercing the
        # comparison and re-deriving the statement's cache key every time —
        # together the largest single entry in a profile of this method. It is
        # also compiled once, and run on the raw connection (`_FastRead`).
        stmt = self._stmt_by_id
        if _FAST_READS:
            engines = self._engines
            if (self._schema_ready and engines is not None
                    and monotonic() - _yielded.t <= _YIELD_EVERY):
                reader = engines[1]             # what `_ensure_engines` would do
            else:
                _, reader = await self._ensure_engines()
            query = self._by_id
            if query is None:
                query = self._by_id = _FastRead(stmt, reader.dialect)
            rows = self._fast_read_rows(
                reader, query, {"pk_value": record_id}, None, self._make_row,
            )
            return rows[0] if rows else None
        row = await self._read(
            lambda c: c.execute(stmt, {"pk_value": record_id}).mappings().first(),
            bounded=True,
        )
        if row is None:
            return None
        return self._make(dict(row))

    async def find(
        self,
        order_by: str | Sequence[str] | None = None,
        limit: int | None = None,
        offset: int | None = None,
        **filters: Any,
    ) -> list[SchemaType]:
        """SELECT rows matching `**filters`, with optional ordering / paging.

        ``order_by`` accepts either ``"column"`` (ASC) or ``"-column"``
        (DESC), or a list mixing both for multi-column sorts. No other
        syntax (e.g. ``NULLS LAST``, expressions) is supported here —
        drop to ``transaction(read_only=True)`` + ``text(...)`` for
        anything more elaborate. Unknown column names raise ``ValueError``.

        ``**filters`` uses the same ``key__op=value`` mini-DSL as
        ``_build_filter_clause``: ``eq`` (default), ``neq``, ``gt``,
        ``gte``, ``lt``, ``lte``, ``like``, ``in``, ``not_in``,
        ``is_null=bool``, ``not_null=bool``, ``between=(lo, hi)``.

        A bounded find (a LIMIT, or a filter on a key or an indexed column) of
        the common shapes — comparisons, `like`, `between`, null tests, plain
        values — runs a statement compiled once per shape (`_FastRead`);
        anything else takes the SQLAlchemy path below, with the same results.
        """
        order_by = _ordering(order_by)
        if _FAST_READS:
            done, rows = await self._compiled_read("find", filters, order_by, limit, offset,
                                                   self._make_row)
            if done:
                return rows

        stmt = select(self._table)
        for clause in self._build_filter_clause(filters):
            stmt = stmt.where(clause)

        if order_by:
            order_fields = [order_by] if isinstance(order_by, str) else order_by
            for entry in order_fields:
                if entry.startswith("-"):
                    col = self._table.c[self._validate_column(entry[1:])]
                    stmt = stmt.order_by(col.desc())
                else:
                    col = self._table.c[self._validate_column(entry)]
                    stmt = stmt.order_by(col.asc())

        if limit is not None:
            stmt = stmt.limit(limit)
        elif offset is not None:
            # SQLite refuses OFFSET without LIMIT. -1 means "no limit".
            stmt = stmt.limit(-1)
        if offset is not None:
            stmt = stmt.offset(offset)

        # The objects are made where the rows are read: in the thread, for a
        # long read, not on the loop afterwards (600 ms for 300,000 rows).
        return await self._read(
            lambda c: [self._make(dict(row)) for row in c.execute(stmt).mappings()],
            bounded=self._bounded(filters, limit, order_by, offset),
        )

    async def find_columns(
        self,
        columns: list[str],
        *,
        order_by: str | Sequence[str] | None = None,
        limit: int | None = None,
        offset: int | None = None,
        **filters: Any,
    ) -> list[dict[str, Any]]:
        """Project only `columns`; return raw dicts instead of SchemaType.

        Useful for tables with large BLOB/JSON columns when you only need
        a subset — avoids deserialising fields you'll throw away. Returns
        `List[Dict]` (not `List[SchemaType]`) because partial rows can't
        be constructed as the dataclass without fake defaults for the
        missing fields, which would mislead the caller.

        Same filter / order_by / limit / offset semantics as `find()`.
        """
        if isinstance(columns, str):
            columns = [columns]         # not its letters, one column each
        if not columns:
            raise ValueError("find_columns() requires at least one column")
        order_by = _ordering(order_by)
        validated = [self._validate_column(c) for c in columns]
        await self._before_sql()
        stmt = select(*(self._table.c[c] for c in validated))
        for clause in self._build_filter_clause(filters):
            stmt = stmt.where(clause)

        if order_by:
            order_fields = [order_by] if isinstance(order_by, str) else order_by
            for entry in order_fields:
                if entry.startswith("-"):
                    col = self._table.c[self._validate_column(entry[1:])]
                    stmt = stmt.order_by(col.desc())
                else:
                    col = self._table.c[self._validate_column(entry)]
                    stmt = stmt.order_by(col.asc())

        if limit is not None:
            stmt = stmt.limit(limit)
        elif offset is not None:
            stmt = stmt.limit(-1)
        if offset is not None:
            stmt = stmt.offset(offset)

        return await self._read(
            lambda c: [dict(row) for row in c.execute(stmt).mappings()],
            bounded=self._bounded(filters, limit, order_by, offset),
        )

    async def count(self, **filters: Any) -> int:
        if _FAST_READS:
            done, rows = await self._compiled_read("count", filters, None, None, None, _first)
            if done:
                return rows[0]
        stmt = select(func.count()).select_from(self._table)
        for clause in self._build_filter_clause(filters):
            stmt = stmt.where(clause)
        return await self._read(
            lambda c: c.execute(stmt).scalar_one(),
            bounded=self._bounded(filters, None, rows=False),
        )

    async def fetch_all(self) -> list[SchemaType]:
        return await self.find()

    async def find_one(
        self,
        order_by: str | Sequence[str] | None = None,
        **filters: Any,
    ) -> SchemaType | None:
        """Return the first row matching `**filters`, or `None`.

        Thin shortcut over `find(limit=1, ...)` — replaces the very common
        `rows = await db.find(...); row = rows[0] if rows else None`
        idiom. `order_by` is supported so "most recent matching row" is
        a one-call operation (`find_one(order_by="-created_at", user=u)`).
        """
        order_by = _ordering(order_by)
        if _FAST_READS:
            done, rows = await self._compiled_read("find", filters, order_by, 1, None,
                                                   self._make_row)
            if done:
                return rows[0] if rows else None
        rows = await self.find(order_by=order_by, limit=1, **filters)
        return rows[0] if rows else None

    async def exists(self, **filters: Any) -> bool:
        """True if at least one row matches `**filters`.

        Compiles to `SELECT 1 FROM <table> WHERE ... LIMIT 1` — SQLite
        stops at the first matching row, so this is O(1) when the
        filtered columns are indexed and O(N) scan only when forced to.
        Faster than `count(**filters) > 0`, which has to count every
        match across the full table.
        """
        if _FAST_READS:
            done, rows = await self._compiled_read("exists", filters, None, 1, None, _first)
            if done:
                return bool(rows)
        stmt = select(literal(1)).select_from(self._table)
        clauses = self._build_filter_clause(filters)
        if clauses:
            stmt = stmt.where(and_(*clauses))
        stmt = stmt.limit(1)
        return await self._read(
            lambda c: c.execute(stmt).first() is not None,
            bounded=self._bounded(filters, 1),
        )

    async def aggregate(
        self,
        *,
        group_by: str | Sequence[str] | None = None,
        count: bool = False,
        count_distinct: str | Sequence[str] | None = None,
        sum: str | Sequence[str] | None = None,
        avg: str | Sequence[str] | None = None,
        min: str | Sequence[str] | None = None,
        max: str | Sequence[str] | None = None,
        having: dict[str, Any] | None = None,
        order_by: str | Sequence[str] | None = None,
        limit: int | None = None,
        **filters: Any,
    ) -> list[dict[str, Any]]:
        """Compute aggregations grouped by zero or more columns.

        Returns a list of dicts (column → value). Keys come from
        `group_by` columns plus aliases for each requested aggregate:
        `count` / `count_distinct_<col>` / `sum_<col>` / `avg_<col>` /
        `min_<col>` / `max_<col>`.

        `filters` apply via WHERE (pre-aggregation). `having` applies via
        HAVING (post-aggregation), using the same `__op` suffix syntax —
        but on alias names (`count`, `sum_<col>`, ...), not raw columns.

        Example:
            await db.aggregate(group_by="city",
                               count=True, count_distinct="user_id",
                               sum="amount",
                               amount__gt=0,
                               having={"count_distinct_user_id__gte": 5})
        """
        if not (count or count_distinct or sum or avg or min or max):
            raise ValueError(
                "aggregate() requires at least one of: "
                "count, count_distinct, sum, avg, min, max"
            )

        group_cols = _as_list(group_by)
        wanted = {"count_distinct": _as_list(count_distinct), "sum": _as_list(sum),
                  "avg": _as_list(avg), "min": _as_list(min), "max": _as_list(max)}
        for c in (*group_cols, *(c for cols in wanted.values() for c in cols)):
            self._validate_column(c)

        await self._before_sql()
        aggregates: dict[str, Any] = {"count": func.count()} if count else {}
        for kind, cols in wanted.items():
            for c in cols:
                aggregates[f"{kind}_{c}"] = self._aggregate_of(kind, c)
        clash = aggregates.keys() & set(group_cols)
        if clash:
            raise ValueError(f"aggregate(): {sorted(clash)} would be the name of both a "
                             f"group_by column and an aggregate in the result")
        # The keys of the result, and of `having` and `order_by`.
        by_alias = {**{c: self._table.c[c] for c in group_cols}, **aggregates}

        stmt = select(*(e.label(a) for a, e in by_alias.items())).select_from(self._table)
        for clause in self._build_filter_clause(filters):
            stmt = stmt.where(clause)
        for c in group_cols:
            stmt = stmt.group_by(self._grouped(c))
        for key, val in (having or {}).items():
            stmt = stmt.having(self._having(by_alias, key, val))
        for entry in _as_list(order_by or ()):
            name = entry.removeprefix("-")
            expr = by_alias.get(name)           # else a column, even if not selected
            if expr is None:
                expr = self._table.c[self._validate_column(name)]
            stmt = stmt.order_by(expr.desc() if entry != name else expr.asc())
        if limit is not None:
            stmt = stmt.limit(limit)

        # The dicts in the thread too: 155 ms on the loop for a group by id.
        return await self._read(
            lambda c: [dict(row) for row in c.execute(stmt).mappings()], bounded=False,
        )

    def _having(self, by_alias: dict[str, Any], key: str, value: Any) -> ColumnElement:
        """A key of `having`, as a filter's, on an aggregate in place of a column."""
        # The alias itself may hold "__": `sum=["price__usd"]` is
        # "sum_price__usd", and splitting at the first "__" found "sum_price".
        # The longest alias the key starts with, then the operator.
        alias = max((a for a in by_alias if key == a or key.startswith(a + "__")),
                    key=len, default=None)
        if alias is None:
            raise ValueError(
                f"having key {key!r} references unknown alias "
                f"{key.split('__', 1)[0]!r}; available: {sorted(by_alias)}"
            )
        op = key[len(alias) + 2:] or "eq"
        if op not in self.OPERATOR_MAP:
            raise ValueError(
                f"having key {key!r}: unknown operator {op!r}; "
                f"valid: {sorted(self.OPERATOR_MAP)}"
            )
        return self._apply_op(by_alias[alias], op, value, _key_for_error=key)

    def _grouped(self, name: str) -> ColumnElement:
        """The column as GROUP BY and DISTINCT must see it: 9.5 and 9.50 are
        one Decimal."""
        col = self._table.c[name]
        return _decimal_ordered(col) if isinstance(col.type, _DecimalDecorator) else col

    def _aggregate_of(self, kind: str, name: str) -> ColumnElement:
        """COUNT(DISTINCT) / SUM / AVG / MIN / MAX of a column, typed by what they
        return.

        A sum is a number whatever the column holds: typed as the column, the
        sum of three True came back as True and the sum of an IntEnum column
        failed to read. A Decimal is summed and averaged in Decimal, and its
        MIN and MAX compare numbers (see `_DEC_COLLATION`).
        """
        if kind == "count_distinct":        # SQLite has none of two columns
            return func.count(func.distinct(self._grouped(name)))
        col = self._table.c[name]
        if isinstance(col.type, _DecimalDecorator):
            if kind == "sum":
                return func.esuls_dec_sum(col, type_=col.type)
            if kind == "avg":
                return func.esuls_dec_avg(col, type_=col.type)
            return getattr(func, kind)(_decimal_ordered(col), type_=col.type)
        if kind in ("sum", "avg"):
            return getattr(func, kind)(col, type_=NullType())
        if isinstance(col.type, _FromJSONText) and col.type.live_text:
            # Numbers in a TEXT column: as text 9 was the most of 9 and 10.
            return getattr(func, kind)(sa_cast(col, col.type._impl_type), type_=col.type)
        if isinstance(col.type, _EnumDecorator) and col.type.text_column:
            return getattr(func, kind)(sa_cast(col, Integer()), type_=_EnumDecorator(
                col.type.enum_cls, impl_cls=Integer))
        return getattr(func, kind)(col)

    async def stream(
        self,
        order_by: str | Sequence[str] | None = None,
        batch_size: int = 1000,
        **filters: Any,
    ) -> AsyncIterator[SchemaType]:
        """Yield rows one at a time without loading everything into memory.

        Fetches `batch_size` rows at a time from a server-side cursor, so a
        table too large to materialise via `find()` never lands in memory at
        once. Each FETCH runs in a worker thread: this is the unbounded read by
        definition, so it is exactly the case that must not sit on the loop.

        Generator cleanup (early `break`, `aclose`, exception) closes the
        underlying connection via the `with reader.connect()` context manager.
        """
        if not isinstance(batch_size, int) or batch_size < 1:
            # 0 or less read nothing and ended the stream as if the table were
            # empty.
            raise ValueError(f"stream(batch_size={batch_size!r}): must be at least 1")
        await self._before_sql()
        stmt = select(self._table)
        for clause in self._build_filter_clause(filters):
            stmt = stmt.where(clause)
        if order_by:
            order_fields = [order_by] if isinstance(order_by, str) else order_by
            for entry in order_fields:
                if entry.startswith("-"):
                    col = self._table.c[self._validate_column(entry[1:])]
                    stmt = stmt.order_by(col.desc())
                else:
                    col = self._table.c[self._validate_column(entry)]
                    stmt = stmt.order_by(col.asc())

        _, reader = await self._ensure_engines()
        tx = None if self._schema_ready else self._pending_tx()
        if tx is not None:
            for row in tx.execute(stmt).mappings().all():
                yield self._make(dict(row))
            return
        with reader.connect() as conn:
            # In the thread too: an ORDER BY without an index sorts the whole
            # table before the first row, and that is here (100 ms for
            # 300,000 rows, on the loop).
            result = await _in_thread_to_the_end(
                conn.execution_options(yield_per=batch_size).execute, stmt
            )
            while True:
                rows = await _in_thread_to_the_end(result.mappings().fetchmany, batch_size)
                if not rows:
                    break
                for i, row in enumerate(rows):
                    # A step for the loop: 100,000 rows of a batch held it 480
                    # ms.
                    if not i & 63 and monotonic() - _yielded.t > _YIELD_EVERY:
                        await asyncio.sleep(0)
                        _yielded.t = monotonic()
                    yield self._make(dict(row))
