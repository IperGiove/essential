"""`AsyncDB`: columns, operators and filters.
"""
import json
import math
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    Float,
    Integer,
    ScalarSelect,
    Text,
    bindparam,
    func,
    literal,
    literal_column,
    select,
    type_coerce,
)
from sqlalchemy import cast as sa_cast
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.types import TypeDecorator

from .block import ConnLike, _is_connection
from .common import _SQLITE, _UNSET
from .core import _Core
from .decimals import _is_number_type, _NumberColumn
from .models import SchemaType
from .values import _FromJSONText, _is_clause


def _many_values(lhs: ColumnElement[Any], values: list) -> ScalarSelect[Any] | None:
    """A long IN list as `SELECT +value FROM json_each(?)`, or None.

    Each value is first converted as the column stores it. With the "+" SQLite compares
    it as it does a parameter, by the type the column has in the file: a number in a TEXT
    column as text. A column whose stored values are no JSON scalars (bytes) keeps the
    ordinary IN.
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
    return select(literal_column("+value")).select_from(rows).scalar_subquery()


_MANY_IN = 1000


class _Filters(_Core[SchemaType]):
    """Column names, operators and filters of an `AsyncDB`."""

    # ──────────────── validation helpers ────────────────

    def col(self, name: str) -> ColumnElement:
        """The SQL column, for a write that the database must compute itself:

            taken = DB_COURSE.col("taken")
            claimed = await DB_COURSE.update_many(
                {"taken": taken + 1},                    # SET taken = taken + 1
                id=course_id, taken__lt=DB_COURSE.col("capacity"),
            )

        Reading the row, adding one and writing it back loses updates as soon as two
        tasks do it at once. Here the check and the write are one statement.

        Raises `ValueError` for a name the schema does not declare.
        """
        column = self._table.c[self._validate_column(name)]
        if type(column.type) in (Integer, Float):
            return type_coerce(column, _NumberColumn(column.type))
        if (isinstance(column.type, _FromJSONText)
                and not isinstance(column.type._impl_type, Boolean)):
            # A NewType or alias over a number: as a plain one. In a TEXT
            # column of an older table, by CAST.
            kind = column.type._impl_type
            return type_coerce(
                sa_cast(column, kind) if column.type.text_column else column, _NumberColumn(kind))
        return column

    def _split_key(self, key: str) -> tuple[str, str]:
        """A filter key as (column, operator). A column may have "__" in its
        name (`a__b`): `a__b=1` and `a__b__gt=1` filter on it, where they took
        `a` for the column."""
        if key in self._valid_columns:
            return key, "eq"
        name, sep, op = key.rpartition("__")
        if sep and op in self.OPERATOR_MAP and name in self._valid_columns:
            return name, op
        name, _, op = key.partition("__")
        return name, op or "eq"

    def _columns_first(self, into: dict, max_retries: Any, conn: Any) -> ConnLike | None:
        """Move into `into` the keywords that name a column of the schema
        rather than the method's own parameter; returns the connection, or None.

        `conn=None` is one too: left out, `delete_many(conn=None, n=1)` deleted the rows
        with a `conn` as well."""
        if self._keyword_columns:
            if max_retries is not _UNSET and "max_retries" in self._valid_columns:
                into["max_retries"] = max_retries
            if conn is not _UNSET and "conn" in self._valid_columns and not _is_connection(conn):
                into["conn"] = conn
                return None
        return None if conn is _UNSET else conn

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
        """`lhs <op> value`, for WHERE and for HAVING. `_key_for_error`: for the message."""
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
            # It reads the text in the file, whatever the type. SQLAlchemy 2.1 wants one that has
            # LIKE; those of esuls say themselves what they do with it.
            if not isinstance(lhs.type, TypeDecorator):
                lhs = type_coerce(lhs, Text)
            return lhs.like(value)
        if op in ("in", "not_in"):
            if not _is_clause(value) and not isinstance(value, (str, bytes)):
                value = list(value)
                # SQLite takes at most 32,766 parameters. Past _MANY_IN the values go as
                # one JSON array, read by json_each.
                if len(value) > _MANY_IN:
                    many = _many_values(lhs, value)
                    if many is not None:
                        value = many
                elif (_is_number_type(lhs.type) or isinstance(lhs.type, _FromJSONText)
                      and not isinstance(lhs.type._impl_type, Boolean)
                      ) and not any(map(_is_clause, value)):
                    # SQLAlchemy gives them the type of the first: [True, 5]
                    # was refused, [2.0, 2**53 + 1] lost the second.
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

    def _build_filter_clause(self, filters: dict[str, Any]) -> list:
        """The conditions for `key__op=value` keywords: see `find()`. `__in` takes any
        iterable; an empty one matches nothing."""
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
