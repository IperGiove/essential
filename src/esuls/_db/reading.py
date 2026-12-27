"""`AsyncDB`: `get_by_id`, `find`, `count`, `aggregate`, `stream` and the others.
"""
import asyncio
import sqlite3
import weakref
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from time import monotonic
from typing import Any

import sqlalchemy.exc as sa_exc
from sqlalchemy import Integer, Select, bindparam, func, literal, literal_column, select
from sqlalchemy import cast as sa_cast
from sqlalchemy.engine import Connection, Dialect, Engine
from sqlalchemy.sql import operators as sa_operators
from sqlalchemy.sql.elements import ClauseElement, ColumnElement
from sqlalchemy.types import NullType, TypeEngine

from .connections import _dbapi_of
from .decimals import _decimal_ordered, _DecimalDecorator
from .files import _HotRead
from .filters import _Filters
from .models import SchemaType
from .statements import _FastRead, _remember
from .threads import _INLINE_LIMIT, _YIELD_EVERY, _in_thread_to_the_end, _yielded
from .transactions import _Transactions
from .values import _EnumDecorator, _FromJSONText
from .writes import _NOT_NOW

type _OrderBy = str | Sequence[str] | None
# A compiled read, whether it runs inline, and where each parameter comes from: its
# name, the filter, and which of the filter's two values (`between`).
type _FindPlan = tuple[_FastRead, bool, tuple[tuple[str, str, int | None], ...]]

# Off only in tests, to compare the compiled reads with SQLAlchemy's.
_FAST_READS = True

# The filters a compiled read takes, and the SQLAlchemy operator each one compares
# with: the one `coerce_compared_value` is asked about.
_FAST_FILTER_OPS: dict[str, Any] = {
    "eq": sa_operators.eq, "neq": sa_operators.ne,
    "gt": sa_operators.gt, "gte": sa_operators.ge,
    "lt": sa_operators.lt, "lte": sa_operators.le,
    "like": sa_operators.like_op, "between": sa_operators.and_,
    "is_null": None, "not_null": None,
}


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
    return list(order_by) if isinstance(order_by, Iterable) else order_by     # refused later


def _as_list(names: str | Iterable[str] | None) -> list[str]:
    if names is None:
        return []
    return [names] if isinstance(names, str) else list(names)


def _binds_as(sa_type: TypeEngine[Any], op: str, value: Any, dialect: Dialect) -> bool:
    """Whether SQLAlchemy would bind `value`, compared by `op` with a column of this
    type, as the column binds it. It asks `coerce_compared_value`, which for an int
    against a Float is Integer: another parameter, unless neither type converts."""
    if value is None or isinstance(value, ClauseElement) or hasattr(value, "__clause_element__"):
        return False
    coerced = sa_type.coerce_compared_value(_FAST_FILTER_OPS[op], value)
    return coerced is sa_type or all(
        t.dialect_impl(dialect).bind_processor(dialect) is None for t in (coerced, sa_type))


def _paged(stmt: Select[Any], limit: Any, offset: Any) -> Select[Any]:
    if limit is None and offset is not None:
        limit = literal_column("-1")    # none: SQLite refuses OFFSET without LIMIT
    if limit is not None:
        stmt = stmt.limit(limit)
    return stmt if offset is None else stmt.offset(offset)


def _written(number: int | None) -> ColumnElement[Any] | None:
    """A LIMIT or OFFSET written in the SQL, not bound: SQLite runs `LIMIT 10` faster
    than `LIMIT ?` (4.1 µs against 6.4 for a lookup by index)."""
    return None if number is None else literal_column(str(number))


class _Reading(_Filters[SchemaType], _Transactions[SchemaType]):
    """The reads of an `AsyncDB`."""

    def _bounded(self, filters: dict[str, Any], limit: int | None, order_by: _OrderBy = None,
                 offset: int | None = None, *, rows: bool = True) -> bool:
        """Whether this read touches a bounded slice of the table, whatever is in it.

        A point read takes microseconds, a trip to a thread ten times that: it runs
        on the loop. A read that may scan goes to a thread. Decided by the schema,
        not by the data: a filter without an index is a scan even if it matches two
        rows. `rows=False`: they are only counted, which costs little each.
        """
        # On an index, only `eq` and `in`: a range may read the whole table. On a
        # unique column that is one row a value; on another index, and for None on a
        # unique one, any number, so a LIMIT is needed too. And a LIMIT bounds the work
        # only if SQLite can stop early: no filter to test row by row, no ORDER BY it has
        # to sort, no OFFSET with many rows to skip.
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
            if value is not None and name in self._unique_columns:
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
        reader = await self._ensure_open()
        if not self._schema_ready:
            tx = self._pending_tx()
            if tx is not None:
                return fn(tx)

        def _run() -> T:
            with reader.connect() as conn:
                return fn(conn)

        if not bounded:
            return await asyncio.to_thread(_run)

        # One connection per file and loop: a checkout from the pool costs more than
        # the query (76 µs against 44). Safe because a bounded read has no `await`
        # inside: nothing else of the loop can use the connection meanwhile.
        here = self._file.here()
        with here.lock.mutex:
            conn = self._loop_read_conn(reader)
            try:
                result = fn(conn)
            except BaseException:
                # Whatever failed: the read transaction the query began may still be open,
                # and later reads would see its snapshot for good.
                here.drop_read_conn()
                raise
            # Ends the read transaction the `begin` listener opened, AUTOCOMMIT or not.
            # Left open, every later read would see this snapshot, and no checkpoint could
            # go past it.
            conn.rollback()
            here.drop_read_conn_if_shut()       # see `_on_hot`
            return result

    def _loop_read_conn(self, reader: Engine) -> Connection:
        """This loop's shared read connection, opened on first use."""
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

    def _on_hot[T](self, reader: Engine, read: Callable[..., T], *args: Any) -> T:
        """`read(connection, *args)` on this loop's shared connection, without the
        per-loop registry at every read."""
        loop = asyncio.get_running_loop()
        while True:
            hot = self._hot_read
            if hot is None or hot.loop() is not loop:
                here = self._file.here()
                with here.lock.mutex:
                    conn = self._loop_read_conn(reader)
                    if self._file.opened.reader is not reader:
                        # Another loop has closed the file since, and has been here
                        # already: for this read only.
                        try:
                            return read(_dbapi_of(conn), *args)
                        finally:
                            here.drop_read_conn()
                    hot = self._hot_read = _HotRead(
                        weakref.ref(loop), here.lock.mutex, conn, _dbapi_of(conn))
            with hot.mutex:
                if hot.conn.engine is reader and not hot.conn.closed:
                    try:
                        return read(hot.dbapi, *args)
                    except (sa_exc.SQLAlchemyError, sqlite3.Error):
                        self._file.here().drop_read_conn()
                        raise
            self._hot_read = None       # another loop has closed the file since

    def _fast_read_rows[T](
        self, reader: Engine, query: _FastRead, values: dict[str, Any], make: Callable[..., T],
        conn: Connection | None = None,
    ) -> list[T]:
        """Run a compiled read: on `conn`, from a thread, or on this loop's shared
        connection, inline as in `_read`."""
        if conn is None and not self._schema_ready:
            conn = self._pending_tx()
        if conn is not None:
            return query.rows(_dbapi_of(conn), values, make)
        return self._on_hot(reader, query.rows, values, make)

    def _ready_reader(self) -> Engine | None:
        """The reader, when `_ensure_open` would have nothing to do but give it:
        without the coroutine."""
        if self._schema_ready and monotonic() - _yielded.t <= _YIELD_EVERY:
            return self._reader
        return None

    async def _compiled_read(
        self, kind: str, filters: dict[str, Any], order_by: _OrderBy, limit: int | None,
        offset: int | None, make: Callable[..., Any],
    ) -> tuple[bool, Any]:
        """(True, rows made by `make`) for a read the compiled path takes, or
        (False, None) for SQLAlchemy's, with the table ready. `kind`: "find",
        "count" or "exists".

        What a call compiles to depends on its shape only: which filters, the
        types of their values, the ordering, the LIMIT. It is worked out once per
        shape, then looked up.
        """
        reader = self._ready_reader() or await self._ensure_open()
        shape = (
            kind, tuple(filters), tuple([_value_shape(v) for v in filters.values()]),
            order_by if order_by is None or isinstance(order_by, str) else tuple(order_by),
            limit if type(limit) is int else type(limit),
            offset if type(offset) is int else type(offset),
        )
        try:
            plan = self._find_plans.get(shape, _NOT_NOW)
        except TypeError:                   # an ordering that is no name
            plan = None
        if plan is _NOT_NOW:
            plan = _remember(self._find_plans, shape, self._find_plan(
                kind, filters, order_by, limit, offset, reader.dialect))
        if plan is None or not _FAST_READS:
            return False, None
        query, bounded, binds = plan
        values = {name: filters[k] if j is None else filters[k][j] for name, k, j in binds}
        if bounded or (not self._schema_ready and self._pending_tx() is not None):
            return True, self._fast_read_rows(reader, query, values, make)

        # Compiled too, in a thread on a connection of the pool.
        def _in_thread() -> list[Any]:
            with reader.connect() as conn:
                return self._fast_read_rows(reader, query, values, make, conn)
        return True, await asyncio.to_thread(_in_thread)

    def _find_plan(
        self, kind: str, filters: dict[str, Any], order_by: _OrderBy, limit: int | None,
        offset: int | None, dialect: Dialect,
    ) -> _FindPlan | None:
        """The compiled read for calls of this shape, or None for SQLAlchemy's path,
        which also owns the error messages: anything unusual is not taken here. An
        unknown column or operator, `in` (its SQL changes with the list's length), a
        None (`= NULL` is not `IS NULL`), a column or expression as the value, a value
        the column would bind otherwise (`_binds_as`), a LIMIT that is no int."""
        if any(type(n) is not int for n in (limit, offset) if n is not None):
            return None
        clauses, binds = [], []
        for i, (key, value) in enumerate(filters.items()):
            name, op = self._split_key(key)
            if name not in self._valid_columns or op not in _FAST_FILTER_OPS:
                return None
            col = self._table.c[name]
            if op in ("is_null", "not_null"):
                # The flag is written in the SQL, and the plans are kept by the
                # value's type: 1 and 0 would share one.
                if type(value) is not bool:
                    return None
                clauses.append(self._apply_op(col, op, value))
                continue
            pair = op == "between"
            if pair and not (isinstance(value, (tuple, list)) and len(value) == 2):
                return None
            if not all(_binds_as(col.type, op, v, dialect) for v in (value if pair else (value,))):
                return None
            # Named, for the values of each call.
            params = [bindparam(f"f{i}_{j}", type_=col.type) for j in range(1 + pair)]
            binds += [(f"f{i}_{j}", key, j if pair else None) for j in range(1 + pair)]
            clauses.append(self._apply_op(col, op, params if pair else params[0]))
        if not all(isinstance(e, str) and e.removeprefix("-") in self._valid_columns
                   for e in _as_list(order_by or ())):
            return None
        what = {"count": func.count(), "exists": literal_column("1")}.get(kind, self._table)
        stmt = select(what).select_from(self._table).where(*clauses).order_by(
            *self._order_clauses(order_by))
        stmt = _paged(stmt, _written(limit), _written(offset))
        return (_FastRead(stmt, dialect),
                self._bounded(filters, limit, order_by, offset, rows=kind != "count"),
                tuple(binds))

    def _order_clauses(self, order_by: _OrderBy) -> list[ColumnElement[Any]]:
        """ORDER BY: `"column"`, `"-column"` for the greatest first, or a list."""
        clauses: list[ColumnElement[Any]] = []
        for entry in _as_list(order_by or ()):
            name = entry.removeprefix("-")
            col = self._table.c[self._validate_column(name)]
            clauses.append(col.asc() if name == entry else col.desc())
        return clauses

    def _selected(
        self, columns: Iterable[Any], filters: dict[str, Any], order_by: _OrderBy = None,
        limit: int | None = None, offset: int | None = None,
    ) -> Select[Any]:
        """The SELECT for SQLAlchemy's path."""
        stmt = select(*columns).select_from(self._table)
        stmt = stmt.where(*self._build_filter_clause(filters))
        return _paged(stmt.order_by(*self._order_clauses(order_by)), limit, offset)

    async def get_by_id(
        self, record_id: str | int
    ) -> SchemaType | None:
        """Fetch by primary key. Accepts `str` (UUID/IdModel/TimestampedModel)
        or `int` (IntIdModel) since the PK type depends on the schema."""
        reader = self._ready_reader() or await self._ensure_open()
        query = self._by_id
        if query is None:
            stmt = select(self._table).where(self._pk_column() == bindparam("pk_value"))
            query = self._by_id = _FastRead(stmt, reader.dialect)
        rows = self._fast_read_rows(reader, query, {"pk_value": record_id}, self._make_row)
        return rows[0] if rows else None

    async def find(
        self,
        order_by: str | Sequence[str] | None = None,
        limit: int | None = None,
        offset: int | None = None,
        **filters: Any,
    ) -> list[SchemaType]:
        """The rows that match `**filters`, with optional ordering and paging.

        `order_by`: `"column"`, `"-column"` for the greatest first, or a list of
        them. For more (`NULLS LAST`, expressions) use
        `transaction(read_only=True)` and `text(...)`.

        `**filters`: `column=value` or `column__op=value`, with `eq` (default),
        `neq`, `gt`, `gte`, `lt`, `lte`, `like`, `in`, `not_in`, `is_null=bool`,
        `not_null=bool`, `between=(lo, hi)`. Unknown columns raise `ValueError`.
        """
        order_by = _ordering(order_by)
        done, rows = await self._compiled_read(
            "find", filters, order_by, limit, offset, self._make_row)
        return rows if done else await self._find_by_sqlalchemy(filters, order_by, limit, offset)

    async def _find_by_sqlalchemy(
        self, filters: dict[str, Any], order_by: _OrderBy, limit: int | None, offset: int | None,
    ) -> list[SchemaType]:
        stmt = self._selected((self._table,), filters, order_by, limit, offset)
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
        """Only `columns`, as dicts: a partial row cannot be the dataclass. For
        tables with large columns that you do not need.

        Same filters, ordering and paging as `find()`.
        """
        await self._ensure_open()
        names = [self._validate_column(c) for c in _as_list(columns)]
        if not names:
            raise ValueError("find_columns() requires at least one column")
        order_by = _ordering(order_by)
        stmt = self._selected(
            [self._table.c[c] for c in names], filters, order_by, limit, offset)
        return await self._read(
            lambda c: [dict(row) for row in c.execute(stmt).mappings()],
            bounded=self._bounded(filters, limit, order_by, offset),
        )

    async def count(self, **filters: Any) -> int:
        done, rows = await self._compiled_read("count", filters, None, None, None, _first)
        if done:
            return rows[0]
        stmt = self._selected((func.count(),), filters)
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
        """The first row that matches, or `None`: `find(limit=1)`. The latest one:
        `find_one(order_by="-created_at", user=u)`."""
        order_by = _ordering(order_by)
        done, rows = await self._compiled_read("find", filters, order_by, 1, None, self._make_row)
        if not done:
            rows = await self._find_by_sqlalchemy(filters, order_by, 1, None)
        return rows[0] if rows else None

    async def exists(self, **filters: Any) -> bool:
        """Whether a row matches. It stops at the first, where `count() > 0` counts
        them all."""
        done, rows = await self._compiled_read("exists", filters, None, 1, None, _first)
        if done:
            return bool(rows)
        stmt = self._selected((literal(1),), filters, limit=1)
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
        """Aggregates, grouped by zero or more columns, as a list of dicts.

        The keys are the `group_by` columns and one alias per aggregate: `count`,
        `count_distinct_<col>`, `sum_<col>`, `avg_<col>`, `min_<col>`, `max_<col>`.
        `filters` choose the rows (WHERE); `having` the groups, with the same
        operators on the aliases:

            await db.aggregate(group_by="city",
                               count=True, count_distinct="user_id",
                               sum="amount",
                               amount__gt=0,
                               having={"count_distinct_user_id__gte": 5})
        """
        await self._ensure_open()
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

        stmt = self._selected([e.label(a) for a, e in by_alias.items()], filters)
        stmt = stmt.group_by(*(self._grouped(c) for c in group_cols))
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

        # The dicts are made in the thread too: a group may be a row.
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
        return: a sum is a number whatever the column holds (True + True, members of
        an IntEnum). Decimals are added and compared as such (see `_DEC_COLLATION`)."""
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
        """Yield the rows one at a time, read `batch_size` at a time, each batch in a
        thread: for a table too large for `find()`."""
        reader = await self._ensure_open()
        if not isinstance(batch_size, int) or batch_size < 1:
            # 0 or less read nothing and ended the stream as if the table were
            # empty.
            raise ValueError(f"stream(batch_size={batch_size!r}): must be at least 1")
        stmt = self._selected((self._table,), filters, order_by)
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
