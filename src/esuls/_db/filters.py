"""`AsyncDB`: columns, operators and filters.
"""
import json
import math
from decimal import Decimal
from typing import Any, Dict

from sqlalchemy import (
    bindparam, Boolean, cast as sa_cast, Column, Float, func, Integer, literal, Numeric,
    select, Text, type_coerce,
)
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.types import NullType

from .common import _SQLITE, _UNSET
from .values import _FromJSONText, _is_clause
from .decimals import _NumberColumn, _is_number_type
from .block import _is_connection


def _many_values(lhs, values: list):
    """A long IN list as `SELECT CAST(value AS TEXT) FROM json_each(?)`, or None.

    Each value is first converted as the column converts it (a Decimal, a
    UUID, a date, an enum, a JSON-stored string become what is stored), and
    compared as text: `json_each` gives a number no affinity, so a TEXT column
    never equalled it, and a JSON column holds '"abc"' where json_each gave
    abc. Unconverted, `__in` found nothing and `__not_in` everything (found
    re-running the audit on 0.27.0). A column whose stored values are no
    JSON scalars (bytes) keeps the ordinary IN. A column of numbers takes them
    as they are: as text 0.1 + 0.2 lost its last digits (up to 3.51) and inf
    was 'Inf', so `delete_many(score__not_in=keep)` deleted what it had to
    keep; and a count compared with '3' came back as it (the audit of 0.30.0).
    """
    try:
        process = lhs.type.dialect_impl(_SQLITE).bind_processor(_SQLITE)
        stored = [v if v is None or process is None else process(v) for v in values]
    except Exception:
        return None
    if not all(v is None or type(v) in (int, str, float) for v in stored):
        return None
    if any(type(v) is float and v != v for v in stored):
        return None                     # NaN is no JSON
    if any(type(v) is float and abs(v) == math.inf for v in stored):
        # json.dumps writes it as a word; 9e999 is how JSON has it.
        array = "[" + ",".join(
            ("9e999" if v > 0 else "-9e999") if type(v) is float and abs(v) == math.inf
            else json.dumps(v) for v in stored) + "]"
    else:
        array = json.dumps(stored)
    rows = func.json_each(literal(array, type_=Text())).table_valued("value")
    if _holds_numbers(lhs.type):
        return select(rows.c.value).scalar_subquery()
    return select(sa_cast(rows.c.value, Text())).scalar_subquery()


def _holds_numbers(sa_type) -> bool:
    """Whether what has this type is stored, or computed, as a number."""
    if getattr(sa_type, "live_text", False):
        return False                    # a TEXT column of an older table
    impl = sa_type.dialect_impl(_SQLITE)
    impl = getattr(impl, "impl_instance", impl)
    return isinstance(impl, (Integer, Numeric, Float, Boolean, NullType))


_MANY_IN = 1000


class _Filters:
    """Column names, operators and filters of an `AsyncDB`."""

    # ──────────────── validation helpers ────────────────

    def col(self, name: str) -> ColumnElement:
        """The SQL column, for the write the database must compute ITSELF.

            taken = DB_COURSE.col("taken")
            claimed = await DB_COURSE.update_many(
                {"taken": taken + 1},                    # SET taken = taken + 1
                id=course_id, taken__lt=DB_COURSE.col("capacity"),
            )

        Read-modify-write in Python — read the row, add one, write it back — is
        the single most common way to lose data on this layer, and concurrency
        does not have to mean processes: 200 coroutines each reading the same
        counter before any of them writes lands 200 increments as one. Measured
        on a real endpoint: 200 concurrent claims on a 30-seat course produced 91
        rows through the read-then-write path, and exactly 30 through this one.

        Naming a column also lets a filter compare two columns
        (`taken__lt=self.col("capacity")`), which is what turns "check the
        capacity, then insert" into a single statement with no window in it.

        Raises `ValueError` for a name the schema doesn't declare.
        """
        column = self._table.c[self._validate_column(name)]
        if type(column.type) in (Integer, Float):
            return type_coerce(column, _NumberColumn(column.type))
        if (isinstance(column.type, _FromJSONText)
                and not isinstance(column.type._impl_type, Boolean)):
            # A NewType or alias over a number: as a plain one (the audit of
            # 0.30.0). In a TEXT column of an older table, by CAST.
            kind = column.type._impl_type
            return type_coerce(
                sa_cast(column, kind) if column.type.text_column else column, _NumberColumn(kind))
        return column

    def _split_key(self, key: str) -> "tuple[str, str]":
        """A filter key as (column, operator). A column may have "__" in its
        name (`a__b`): `a__b=1` and `a__b__gt=1` filter on it, where they
        took `a` for the column (the 0.23.1 audit, C12)."""
        if key in self._valid_columns:
            return key, "eq"
        name, sep, op = key.rpartition("__")
        if sep and op in self.OPERATOR_MAP and name in self._valid_columns:
            return name, op
        name, _, op = key.partition("__")
        return name, op or "eq"

    def _pk_column(self) -> Column:
        """The primary key, whatever its name: one declared `primary_key` and not
        named `id` made every save fail on `ON CONFLICT (id)` (the 0.23.1
        audit, C12)."""
        pk = list(self._table.primary_key.columns)
        if len(pk) != 1:
            raise ValueError(
                f"{self.schema_class.__name__}: by-key operations need a single "
                f"primary key column; this table has {[c.name for c in pk]}"
            )
        return pk[0]

    def _columns_first(self, into: dict, max_retries, conn):
        """Move into `into` the keywords that name a column of the schema
        rather than the method's own parameter; returns the connection."""
        if not self._keyword_columns:
            return conn
        if max_retries is not _UNSET and "max_retries" in self._valid_columns:
            into["max_retries"] = max_retries
        if conn is not None and "conn" in self._valid_columns and not _is_connection(conn):
            into["conn"] = conn
            return None
        return conn

    def _check_enums(self, values: dict) -> None:
        if not self._enum_columns:
            return
        for name, coerce in self._enum_columns.items():
            v = values.get(name)
            if v is not None and not _is_clause(v):
                values[name] = coerce(v)

    def _validate_column(self, name: str) -> str:
        if name not in self._valid_columns:
            raise ValueError(
                f"Unknown column {name!r} on {self.schema_class.__name__}. "
                f"Valid columns: {sorted(self._valid_columns)}"
            )
        return name

    @staticmethod
    def _apply_op(
        lhs: ColumnElement, op: str, value: Any, *, _key_for_error: str = "",
    ) -> ColumnElement:
        """Compile a single `lhs <op> value` SQLA expression.

        Shared between WHERE (`_build_filter_clause`) and HAVING
        (`aggregate(having=...)`) so both surfaces support exactly the
        same operator set. The `_key_for_error` argument is used purely
        for error messages on `__between` mis-shapes.
        """
        if type(value) is bool and op in ("gt", "lt", "gte", "lte"):
            value = literal(value, type_=lhs.type)      # SQLAlchemy refuses `< True`
        if op == "gt":
            return lhs > value
        if op == "lt":
            return lhs < value
        if op == "gte":
            return lhs >= value
        if op == "lte":
            return lhs <= value
        if op == "neq":
            return lhs != value
        if op == "like":
            return lhs.like(value)
        if op in ("in", "not_in"):
            if not _is_clause(value) and not isinstance(value, (str, bytes)):
                value = list(value)
                # SQLite takes at most 32,766 parameters: 40,000 ids failed
                # with "too many SQL variables" (the 0.23.1 audit, C12). Past
                # _MANY_IN they go as one JSON array, read by json_each.
                if len(value) > _MANY_IN:
                    many = _many_values(lhs, value)
                    if many is not None:
                        value = many
                elif (_is_number_type(lhs.type) or isinstance(lhs.type, _FromJSONText)
                      and not isinstance(lhs.type._impl_type, Boolean)
                      ) and not any(map(_is_clause, value)):
                    # SQLAlchemy gives them the type of the first: [True, 5]
                    # was refused, [2.0, 2**53 + 1] lost the second (the audit
                    # of 0.30.0).
                    value = bindparam(None, [
                        (int(v) if v == v.to_integral_value() else float(v))
                        if isinstance(v, Decimal) and v.is_finite() else v for v in value
                    ], type_=lhs.type, expanding=True, unique=True)
            return lhs.in_(value) if op == "in" else lhs.not_in(value)
        if op == "is_null":
            # is_null=True → IS NULL; is_null=False → IS NOT NULL.
            return lhs.is_(None) if value else lhs.is_not(None)
        if op == "not_null":
            return lhs.is_not(None) if value else lhs.is_(None)
        if op == "between":
            try:
                lo, hi = value
            except (TypeError, ValueError) as e:
                key_msg = f"{_key_for_error}: " if _key_for_error else ""
                raise ValueError(
                    f"{key_msg}__between requires a 2-element sequence "
                    f"(lo, hi); got {value!r}"
                ) from e
            return lhs.between(lo, hi)
        # eq (default)
        return lhs == value

    def _build_filter_clause(self, filters: Dict[str, Any]) -> list:
        """Translate `key__op=value` kwargs into SQLA boolean expressions.

        Supported suffixes:
          eq (default), neq, gt, gte, lt, lte, like, in, not_in,
          is_null=bool, not_null=bool, between=(lo, hi).

        `__in` and `__not_in` accept any iterable; an empty iterable
        compiles to a SQLA expression that always evaluates false
        (`col IN ()` semantics).
        """
        clauses = []
        for key, value in filters.items():
            name, op = self._split_key(key)
            col = self._table.c[self._validate_column(name)]
            if op not in self.OPERATOR_MAP:
                raise ValueError(
                    f"filter key {key!r}: unknown operator {op!r}; "
                    f"valid: {sorted(self.OPERATOR_MAP)}"
                )
            clauses.append(self._apply_op(col, op, value, _key_for_error=key))
        return clauses
