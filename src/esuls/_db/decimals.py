"""Decimals: stored as text, compared and computed as numbers.
"""
import decimal
import functools
import sqlite3
from collections.abc import Callable
from decimal import Decimal
from typing import Any, cast

from sqlalchemy import Integer, Numeric, Text, bindparam, func, literal, type_coerce
from sqlalchemy import cast as sa_cast
from sqlalchemy.engine import Dialect
from sqlalchemy.sql import operators as sa_operators
from sqlalchemy.sql.elements import ColumnElement
from sqlalchemy.types import TypeDecorator

from .values import _FromJSONText, _is_clause, _read_old_json, _unquoted

# ─── Decimal: stored as text, compared and computed as numbers ───────────
#
# A Decimal is stored as its text, the only lossless form SQLite has. Text is
# also how SQLite compared it, though: "9.50" > "50", "-5" < "-20", an ORDER BY
# that put 1E+3 between 2 and 100.25, `delete_many(amount__lt=5)` that deleted
# 7 rows of 8. `col("amount") + 5` was a concatenation (100 + 5 = 1005) and
# SUM/AVG went through floating point.
#
# The stored text stays as it is, readable and writable by anything. What
# changes is what esuls asks SQLite: comparisons, ORDER BY, GROUP BY, MIN and
# MAX on a Decimal column use the collation `esuls_decimal`, which compares the
# numbers; + - * / and SUM/AVG call functions that compute in Decimal. Both are
# registered on every connection esuls opens (`_on_connect`). An index on
# the column is BINARY and cannot serve these comparisons: a filter on a
# Decimal column scans, and runs in a thread like any scan (`_bounded`).

_DEC_COLLATION = "esuls_decimal"


# Wide enough for + - * of any real amount to be exact. Not unlimited: one
# stored 1e-20000000 made a sum of twenty million digits; past 1000 digits a
# result is rounded.
_EXACT = decimal.Context(prec=1000, Emax=decimal.MAX_EMAX, Emin=decimal.MIN_EMIN)


def _to_decimal(value: Any) -> Decimal:
    """A stored value as a Decimal: text as written; a float (a NUMERIC column
    made by older code) by its shortest repr, so 0.1 reads 0.1 and not
    0.1000000000000000055…"""
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(repr(value))
    if isinstance(value, str) and value[:1] == '"':
        value = _unquoted(value)
    return Decimal(value)


@functools.lru_cache(maxsize=8192)
def _decimal_order(value: Any) -> tuple[Any, ...]:
    """Sort key: numbers in order, then NaN, then text that is no number."""
    try:
        d = _to_decimal(value)
    except (decimal.InvalidOperation, ValueError, TypeError):
        return (2, str(value))
    return (1,) if d.is_nan() else (0, d)


def _compare_decimals(a: str, b: str) -> int:
    ka, kb = _decimal_order(a), _decimal_order(b)
    return (ka > kb) - (ka < kb)


def _decimal_function(
    op: Callable[[Decimal, Decimal], Decimal],
) -> Callable[[Any, Any], str | None]:
    def _run(a: Any, b: Any) -> str | None:
        if a is None or b is None:
            return None
        try:
            return str(op(_to_decimal(a), _to_decimal(b)))
        except (decimal.DivisionByZero, decimal.InvalidOperation):
            return None             # as SQL's own x / 0
    return _run


def _decimal_divide(a: Decimal, b: Decimal) -> Decimal:
    if not b:
        raise decimal.DivisionByZero()
    return a / b


class _DecimalSum:
    def __init__(self) -> None:
        self.total: Decimal | None = None
        self.n = 0

    def step(self, value: Any) -> None:
        if value is not None:
            d = _to_decimal(value)
            self.total = d if self.total is None else _EXACT.add(self.total, d)
            self.n += 1

    def finalize(self) -> str | None:
        return None if self.total is None else str(self.total)


class _DecimalAvg(_DecimalSum):
    def finalize(self) -> str | None:
        if self.total is None:
            return None
        # Exact where the quotient ends; a third is rounded, at 28 digits or at
        # as many as the sum has: the average of one 36-digit row was not that
        # row.
        digits = len(self.total.as_tuple().digits) if self.total.is_finite() else 0
        return str(decimal.Context(prec=max(28, digits + len(str(self.n)) + 1)).divide(
            self.total, Decimal(self.n)))


_DECIMAL_FUNCTIONS = {
    "esuls_dec_add": _decimal_function(_EXACT.add),
    "esuls_dec_sub": _decimal_function(_EXACT.subtract),
    "esuls_dec_mul": _decimal_function(_EXACT.multiply),
    "esuls_dec_div": _decimal_function(_decimal_divide),
}


def _register_decimal_sql(dbapi_conn: sqlite3.Connection) -> None:
    dbapi_conn.create_collation(_DEC_COLLATION, _compare_decimals)
    for name, fn in _DECIMAL_FUNCTIONS.items():
        dbapi_conn.create_function(name, 2, fn, deterministic=True)
    dbapi_conn.create_function(
        "esuls_dec_neg", 1,
        lambda a: None if a is None else str(_EXACT.minus(_to_decimal(a))), deterministic=True,
    )
    # typeshed has every aggregate take and return an int.
    dbapi_conn.create_aggregate("esuls_dec_sum", 1, cast(Any, _DecimalSum))
    dbapi_conn.create_aggregate("esuls_dec_avg", 1, cast(Any, _DecimalAvg))


_DEC_COMPARE = frozenset({
    sa_operators.eq, sa_operators.ne, sa_operators.lt, sa_operators.le,
    sa_operators.gt, sa_operators.ge,
})

_DEC_ARITHMETIC = {
    sa_operators.add: "esuls_dec_add", sa_operators.sub: "esuls_dec_sub",
    sa_operators.mul: "esuls_dec_mul", sa_operators.truediv: "esuls_dec_div",
}


def _is_number_type(t: Any) -> bool:
    """INTEGER or REAL storage (a Decimal's is TEXT)."""
    if isinstance(t, _FromJSONText):
        t = t._impl_type
    if isinstance(t, TypeDecorator):
        t = t.impl_instance if hasattr(t, "impl_instance") else t.impl
    return isinstance(t, (Integer, Numeric))


class _NumberColumn(TypeDecorator):
    """What `AsyncDB.col()` gives for a column of plain numbers: the same
    column, whose arithmetic and comparisons with a Decimal column are the
    Decimal's. `col("qty") * col("price")` multiplied as REAL and stored 15
    digits of a total."""
    impl: Any = Integer
    cache_ok = True

    def __init__(self, impl_type: Any) -> None:
        super().__init__()
        self.impl = impl_type

    def load_dialect_impl(self, dialect: Dialect) -> Any:
        return dialect.type_descriptor(self.impl)

    class comparator_factory(TypeDecorator.Comparator):
        def operate(self, op: Callable[..., Any], *other: Any, **kwargs: Any) -> Any:
            right: Any = other[0] if other else None
            if isinstance(right, Decimal):
                # A plain Decimal, as a parameter of the column's own type, was
                # refused by sqlite3.
                right = literal(right, type_=_DecimalDecorator())
                other = (right, *other[1:])
            if _is_clause(right) and isinstance(getattr(right, "type", None), _DecimalDecorator):
                if op in _DEC_ARITHMETIC:
                    return getattr(func, _DEC_ARITHMETIC[op])(self.expr, right, type_=right.type)
                if op in _DEC_COMPARE:
                    return op(_decimal_ordered(sa_cast(self.expr, Text())), right)
            return super().operate(op, *other, **kwargs)


def _decimal_ordered(expr: ColumnElement[Any]) -> ColumnElement:
    """`expr` as SQLite must compare it: by number (see `_DEC_COLLATION`)."""
    return type_coerce(expr, Text()).collate(_DEC_COLLATION)


class _DecimalDecorator(TypeDecorator):
    """Lossless Decimal roundtrip via TEXT storage, compared as a number.

    SQLite's NUMERIC affinity coerces high-precision decimals through
    `float`, losing digits past ~15-17. Storing the Decimal as its string
    representation in a TEXT column preserves arbitrary precision; the
    comparator below makes SQL compare and compute it as a number.
    """
    impl = Text
    cache_ok = True

    class comparator_factory(TypeDecorator.Comparator):
        def _value(self, value: Any) -> Any:
            return value if _is_clause(value) else literal(value, type_=self.expr.type)

        def _compared(self, value: Any) -> Any:
            # A column of numbers as text, for the collation to compare it by
            # number: with an INTEGER column on the other side SQLite turned
            # the Decimal into a REAL first.
            if _is_clause(value) and _is_number_type(getattr(value, "type", None)):
                return sa_cast(value, Text())
            return self._value(value)

        def operate(self, op: Callable[..., Any], *other: Any, **kwargs: Any) -> Any:
            if op in _DEC_COMPARE and other[0] is not None:
                return op(_decimal_ordered(self.expr), self._compared(other[0]))
            if op is sa_operators.between_op:
                return _decimal_ordered(self.expr).between(
                    self._compared(other[0]), self._compared(other[1]),
                    symmetric=kwargs.get("symmetric", False),
                )
            if op in (sa_operators.in_op, sa_operators.not_in_op):
                values = other[0]
                if isinstance(values, (list, tuple, set, frozenset)):
                    if any(_is_clause(v) for v in values):
                        values = [self._compared(v) for v in values]
                    else:
                        # One parameter that takes a list: with one each,
                        # SQLAlchemy kept a statement for every length, 600 MB
                        # after 400 of them.
                        values = bindparam(None, list(values), type_=self.expr.type,
                                           expanding=True, unique=True)
                left = _decimal_ordered(self.expr)
                return left.in_(values) if op is sa_operators.in_op else left.not_in(values)
            if op in (sa_operators.asc_op, sa_operators.desc_op):
                return op(_decimal_ordered(self.expr))
            if op in _DEC_ARITHMETIC:
                return getattr(func, _DEC_ARITHMETIC[op])(
                    self.expr, self._value(other[0]), type_=self.expr.type,
                )
            if op is sa_operators.neg:
                return func.esuls_dec_neg(self.expr, type_=self.expr.type)
            return super().operate(op, *other, **kwargs)

        def reverse_operate(self, op: Callable[..., Any], other: Any, **kwargs: Any) -> Any:
            if op in _DEC_ARITHMETIC:
                return getattr(func, _DEC_ARITHMETIC[op])(
                    self._value(other), self.expr, type_=self.expr.type,
                )
            return super().reverse_operate(op, other, **kwargs)

    def process_bind_param(self, value: Any, dialect: Dialect) -> str | None:
        if value is None:
            return None
        return str(value if isinstance(value, Decimal) else Decimal(str(value)))

    def process_result_value(self, value: Any, dialect: Dialect) -> Decimal | None:
        if value is None:
            return None
        if isinstance(value, str) and value[:1] == '"':
            return _read_old_json(value, Decimal)
        return _to_decimal(value)
