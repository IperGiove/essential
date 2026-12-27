"""Column types: how a Python value is stored, and compared, in SQLite. Dates, Enum,
UUID, bytes; `decimals` and `json_values` have the others.
"""
import base64
import contextlib
import enum
import functools
import json
import math
import uuid
import weakref
from collections.abc import Callable
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Any

from sqlalchemy import Boolean, Float, Integer, LargeBinary, Text, literal, type_coerce
from sqlalchemy import cast as sa_cast
from sqlalchemy.engine import Dialect
from sqlalchemy.sql import operators as sa_operators
from sqlalchemy.sql.elements import ClauseElement
from sqlalchemy.types import TypeDecorator, TypeEngine

from .common import _B64_PREFIX

# ─── column types ────────────────────────────────────────────────────────
#
# One for each Python type that SQLite does not have. A `str` column is plain `Text`:
# what it holds is never guessed.


def _unquoted(value: Any) -> Any:
    """A value an older esuls stored as JSON text ('"9.50"'), as the text in
    it; anything else as it is. A NewType or `type X = ...` alias over a
    Decimal, a date, a UUID, a str... was a JSON column up to 0.28; a row a
    process of then writes still comes that way."""
    if isinstance(value, str) and value[:1] == '"':
        try:
            out = json.loads(value)
        except ValueError:
            return value
        if isinstance(out, str):
            return out
    return value


def _read_old_json(value: Any, parse: Callable[[str], Any]) -> Any:
    """`parse` of the text in a value an older esuls stored as JSON; that text itself
    if the type cannot read it, as a "" or an "N/A" under `NewType("Money", Decimal)`:
    one such row must not fail every find() of the table."""
    plain = _unquoted(value)
    if plain is value:
        return parse(value)
    try:
        return parse(plain)
    except (ValueError, ArithmeticError):
        return plain


def _enum_member(enum_cls: type[enum.Enum], value: Any) -> enum.Enum:
    """The member for a stored value, also when it was stored as text: an Enum whose
    values are ints, in a TEXT column or as a JSON key, comes back as '2'.

    The class itself is asked last: its `_missing_` may answer anything with a
    default."""
    try:
        member = enum_cls._value2member_map_.get(value)
    except TypeError:                   # not hashable
        return enum_cls(value)
    if member is not None:
        return member
    if (plain := _unquoted(value)) is not value:
        return _enum_member(enum_cls, plain)
    text_ = str(value)
    for member in enum_cls:
        if str(member.value) == text_:
            return member
    if isinstance(value, str):
        if value.lstrip("-").isdigit():
            return enum_cls(int(value))         # a Flag's combination
        for member in enum_cls:
            # SQLite writes 1e16 as '1.0e+16', and up to 3.51 15 digits.
            if isinstance(member.value, float):
                with contextlib.suppress(ValueError):
                    if math.isclose(float(value), member.value, rel_tol=1e-14):
                        return member
    return enum_cls(value)


class _UTCDateTimeDecorator(TypeDecorator):
    """A datetime as ISO 8601 text, always in UTC, read back timezone-aware: SQLAlchemy's
    `DateTime(timezone=True)` loses the offset on SQLite.

    In UTC, filters included, because SQLite compares the text: "10:30+01:00" sorts
    after "10:00+00:00", half an hour later. Rows stored otherwise by older versions
    are rewritten (`_fix_stored_values`). A naive datetime is taken as UTC.
    """
    impl = Text
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> str | None:
        if value is None:
            return None
        if value.tzinfo is None:
            if isinstance(value, time):     # one with a zone has no `astimezone`
                raise TypeError(f"{value!r} is not a datetime")
            return value.replace(tzinfo=UTC).isoformat()
        return value.astimezone(UTC).isoformat()

    def process_result_value(self, value: Any, dialect: Dialect) -> datetime | str | None:
        if value is None:
            return None
        if not isinstance(value, datetime):
            try:
                value = datetime.fromisoformat(value)
            except ValueError:
                value = _read_old_json(value, datetime.fromisoformat)
                if isinstance(value, str):
                    return value
        if value.tzinfo is UTC:       # what is written: nothing to do
            return value
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


# What `_UTCDateTimeDecorator` writes, as a GLOB: the date, 'T', the time, and
# +00:00 at the end, fractions of a second or not.
_UTC_TEXT_GLOB = (
    "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]*+00:00"
)


def _in_utc_text(value: Any) -> str | None:
    """A stored date as `_UTCDateTimeDecorator` writes it, or None if it is none."""
    try:
        dt = datetime.fromisoformat(_unquoted(value))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat()


class _TimeDecorator(TypeDecorator):
    """A time of day as ISO 8601 text.

    An offset is kept as written, and compared as text: right between times with the
    same one, not between different ones. In UTC it would be another time:
    01:00+02:00 is 23:00 of the day before.
    """
    impl = Text
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> str | None:
        if value is None:
            return None
        if not isinstance(value, time):     # a datetime has `isoformat()` too
            raise TypeError(f"{value!r} is not a time")
        return value.isoformat()

    def process_result_value(self, value: Any, dialect: Dialect) -> time | None:
        if value is None:
            return None
        if isinstance(value, time):
            return value
        try:
            return time.fromisoformat(value)
        except ValueError:
            return _read_old_json(value, time.fromisoformat)


def _is_clause(value: Any) -> bool:
    return isinstance(value, ClauseElement) or hasattr(value, "__clause_element__")


class _UUIDDecorator(TypeDecorator):
    impl = Text
    cache_ok = True

    def coerce(self, value: Any) -> Any:
        """The value to be written, if it is a UUID or the text of one: any other text
        would fail every find() of the table."""
        if not isinstance(value, uuid.UUID):
            try:
                uuid.UUID(value)
            except (ValueError, TypeError, AttributeError):
                raise ValueError(f"{value!r} is not a UUID") from None
        return value

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        return None if value is None else str(value)

    def process_result_value(self, value: Any, dialect: Dialect) -> Any:
        if value is None:
            return None
        try:
            return uuid.UUID(value)
        except ValueError:
            return _read_old_json(value, uuid.UUID)


class _WithTheCallers(TypeDecorator):
    """A type that has something of the caller's, in the attributes `callers`: an Enum, what
    makes the objects of a JSON field.

    An engine's dialect keeps the copy it has made of a type for as long as the type lives. What
    is the caller's may refer to the class of the rows, and that has its Tables (`_tables_of`),
    with the type: the copy has it weakly, or none of them would ever be let go. The type itself
    has it, and is in the Table and in every statement whose rows are still to be read.
    """
    impl = Text
    callers: tuple[str, ...] = ()

    def _gen_dialect_impl(self, dialect: Dialect) -> TypeEngine[Any]:
        kept = super()._gen_dialect_impl(dialect)
        kept.__dict__.pop("_static_cache_key", None)            # they are in it too
        for name in self.callers:
            if (its := getattr(kept, name)) is not None:
                setattr(kept, name, weakref.proxy(its))
        return kept


class _EnumDecorator(_WithTheCallers):
    """An Enum by its `value`: `impl_cls=Integer` for IntEnum and IntFlag, `Text` for
    the others."""
    cache_ok = True
    callers = "enum_cls",

    class comparator_factory(TypeDecorator.Comparator):
        def operate(self, op: Callable[..., Any], *other: Any, **kwargs: Any) -> Any:
            t: Any = self.expr.type
            if t.text_column and op in _ORDERING:
                # Ints in a TEXT column: as text 10 < 5, and `prio >= MID`
                # missed HIGH. Equality needs none.
                other = tuple(o if _is_clause(o) else literal(o, type_=t) for o in other)
                return op(sa_cast(self.expr, Integer()), *other, **kwargs)
            return super().operate(op, *other, **kwargs)

    def __init__(
        self, enum_cls: type[enum.Enum], *, impl_cls: type[TypeEngine[Any]] = Text,
    ) -> None:
        self.enum_cls = enum_cls
        self._impl_cls = impl_cls
        # Every value an int (and not a bool): compared as numbers.
        self.numbers = all(
            isinstance(m.value, int) and not isinstance(m.value, bool) for m in enum_cls
        )
        # Kept as text: by CAST then. An IntEnum's INTEGER column needs none,
        # unless an older esuls made it TEXT (`_check_schema_drift`).
        self.text_column = self.numbers and impl_cls is Text
        self.live_text = impl_cls is Text
        super().__init__()

    @property
    def python_type(self) -> type[Any]:
        return self.enum_cls

    def load_dialect_impl(self, dialect: Dialect) -> Any:
        return dialect.type_descriptor(self._impl_cls())

    def coerce(self, value: Any) -> Any:
        """The member for a value about to be written; ValueError for one the
        enum does not have. Written as they were, values outside the enum made
        every later read of the row fail. Only writes check: a filter value may
        be a LIKE pattern."""
        return value if isinstance(value, self.enum_cls) else self.enum_cls(value)

    def process_bind_param(self, value: Any, dialect: Dialect) -> Any:
        if value is None:
            return None
        return value.value if isinstance(value, enum.Enum) else value

    def process_result_value(self, value: Any, dialect: Dialect) -> Any:
        # An Enum (not an IntEnum) whose values are ints lives in a TEXT
        # column, which stores 2 as '2' (see `_enum_member`).
        if value is None:
            return None
        try:
            return _enum_member(self.enum_cls, value)
        except ValueError:
            return _read_old_json(value, functools.partial(_enum_member, self.enum_cls))


def _whole(value: Any) -> Any:
    """For an `int` in a TEXT column, where SQLite keeps 9.0 as '9.0': not equal to '9'."""
    if isinstance(value, (float, Decimal)):
        # Not past 64 bits: SQLite has no such integer, and compares the float.
        whole = math.isfinite(value) and -2**63 < value < 2**63 and value == int(value)
        return int(value) if whole else float(value)
    return value


class _FromJSONText(TypeDecorator):
    """A plain INTEGER / REAL / NUMERIC / BOOLEAN column for an annotation that older
    versions stored as JSON text: a `NewType`, a `type X = ...` alias, `int | float`.
    A table made then still has a TEXT column holding '5': it is read back as the
    number, and compared as one, by CAST (`text_column`, set by the schema check)."""
    impl = Integer
    cache_ok = True

    class comparator_factory(TypeDecorator.Comparator):
        def operate(self, op: Callable[..., Any], *other: Any, **kwargs: Any) -> Any:
            t: Any = self.expr.type
            if t.text_column and op in _ORDERING:
                return op(sa_cast(self.expr, t._impl_type), *other, **kwargs)
            if op in _LIKES:
                other = tuple(int(o) if type(o) is bool else o for o in other)  # as in the file
                return op(type_coerce(self.expr, Text), *other, **kwargs)
            return super().operate(op, *other, **kwargs)

    def __init__(self, impl_type: Any, *, declared: bool = False) -> None:
        self._impl_type = impl_type
        # Declared as this type, and no alias: written and compared as it is, 1 as 1.0
        # for a `float`.
        self.declared = declared
        # A TEXT column of an older table: compared by number with CAST. A
        # bool has no order to compare, but the text all the same.
        self.text_column = self.live_text = False
        super().__init__()

    def load_dialect_impl(self, dialect: Dialect) -> Any:
        return dialect.type_descriptor(self._impl_type)

    def bind_processor(self, dialect: Dialect) -> Callable[[Any], Any] | None:
        if not self.declared:
            return None             # the number as it is: no conversion
        if isinstance(self._impl_type, Integer):
            return _whole
        return self._impl_type.dialect_impl(dialect).bind_processor(dialect)

    def coerce_compared_value(self, op: Any, value: Any) -> Any:
        if self.declared and (isinstance(value, str) or (
                isinstance(self._impl_type, Boolean) and not isinstance(value, bool))):
            return self._impl_type.coerce_compared_value(op, value)     # LIKE, `flag=1`
        return self

    def result_processor(self, dialect: Dialect, coltype: Any) -> Callable[[Any], Any] | None:
        is_bool = isinstance(self._impl_type, Boolean)
        is_float = self.declared and isinstance(self._impl_type, Float)

        def _process(value: Any) -> Any:
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except ValueError:
                    return value
            if is_bool and value is not None:
                return bool(value)
            return float(value) if is_float and type(value) is int else value
        return _process


# They read the text in the file: SQLAlchemy 2.1 has them for the types of a text only.
_LIKES = frozenset({
    sa_operators.like_op, sa_operators.not_like_op,
    sa_operators.ilike_op, sa_operators.not_ilike_op,
})

# Operators whose answer depends on the order of values, ORDER BY included.
_ORDERING = frozenset({
    sa_operators.lt, sa_operators.le, sa_operators.gt, sa_operators.ge,
    sa_operators.between_op, sa_operators.not_between_op,
    sa_operators.asc_op, sa_operators.desc_op,
})


class _DateText(TypeDecorator):
    """A date under a NewType or a `type X = ...` alias: ISO text, as
    SQLAlchemy's Date writes it on SQLite, in a TEXT column as esuls up to
    0.28 made it for one."""
    impl = Text
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> str | None:
        if value is None:
            return None
        return f"{value.year:04d}-{value.month:02d}-{value.day:02d}"

    def process_result_value(self, value: Any, dialect: Dialect) -> date | None:
        if value is None or isinstance(value, date):
            return value
        return _read_old_json(value, date.fromisoformat)


class _BytesFromJSON(TypeDecorator):
    """bytes under a NewType or a `type X = ...` alias: a BLOB; up to 0.28 it
    was JSON text, '"b64:..."'."""
    impl = LargeBinary
    cache_ok = True

    def process_result_value(self, value: Any, dialect: Dialect) -> Any:
        if isinstance(value, str):
            text_ = _unquoted(value)
            if text_.startswith(_B64_PREFIX):
                return base64.b64decode(text_[len(_B64_PREFIX):])
        return value


def _is_integer_type(t: TypeEngine[Any]) -> bool:
    """INTEGER storage: also a NewType or alias over int (`_FromJSONText`),
    whose autoincrement key got a UUID and "datatype mismatch"."""
    return isinstance(t, Integer) or (
        isinstance(t, _FromJSONText) and isinstance(t._impl_type, Integer)
    )
