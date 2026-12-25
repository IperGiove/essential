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
from collections.abc import Callable
from datetime import UTC, date, datetime, time
from typing import Any

from sqlalchemy import Boolean, Integer, LargeBinary, Text, literal
from sqlalchemy import cast as sa_cast
from sqlalchemy.engine import Dialect
from sqlalchemy.sql import operators as sa_operators
from sqlalchemy.sql.elements import ClauseElement
from sqlalchemy.types import TypeDecorator, TypeEngine

from .common import _B64_PREFIX

# ─── TypeDecorators ──────────────────────────────────────────────────────
#
# Each Python-level type that needs a roundtrip gets a SQLA TypeDecorator.
# These attach to specific columns; bare `str` columns get plain `Text`
# (no JSON guessing). This is the structural fix for the previous
# `_deserialize_value` `json.loads(value)` fallback that silently
# converted str-holding-"123" into int 123.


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
    """`parse` of the text in a value an older esuls stored as JSON; that text
    itself if the type cannot read it. Up to 0.28 a "" or an "N/A" under
    `NewType("Money", Decimal)` came back as it was; from 0.29 it made every
    find() of the table raise."""
    plain = _unquoted(value)
    if plain is value:
        return parse(value)
    try:
        return parse(plain)
    except (ValueError, ArithmeticError):
        return plain


def _enum_member(enum_cls: type[enum.Enum], value: Any) -> enum.Enum:
    """The member for a stored value, also when it was stored as text: an
    Enum whose values are ints, in a TEXT column or as a JSON key, comes back
    as '2', and `Level('2')` is no member.

    The class itself is asked last: a `_missing_` that returns a default took
    '2' for unknown, every member read back as that default, and the next save
    wrote it."""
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
    """TZ-aware datetime stored as ISO 8601 in UTC (Text column).

    SQLA's stock `DateTime(timezone=True)` on SQLite parses datetimes
    through a regex that drops the offset on read — naive datetime
    returned for what was stored as tz-aware. We bypass it by handling
    `isoformat()` / `fromisoformat()` ourselves.

    Always written in UTC, filters included: SQLite compares the text, and
    "10:30+01:00" sorts after "10:00+00:00" though it is half an hour before
    it. A datetime in another zone was stored with its own offset and compared
    as text, so "the last 30 minutes, Rome time" counted nothing and
    `delete_many(created_at__lt=...)` deleted what it should have kept. Rows
    stored that way before are rewritten in UTC (`AsyncDB._fix_stored_values`).

    Naive datetimes on the bind path are assumed UTC (legacy data from
    before the UTC switch). The result path always returns tz-aware UTC.
    """
    impl = Text
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> str | None:
        if value is None:
            return None
        if value.tzinfo is None:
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
    """Time-of-day stored as ISO 8601 (Text column).

    `datetime.time` has no native SQLite storage class, so — like
    `_UTCDateTimeDecorator` does for `datetime` — we store `isoformat()`
    ("13:45:00", "09:30:00.500000", optionally "13:45:00+02:00") and parse
    it back with `time.fromisoformat()`. Without this, a `time` field would
    fall through to `_JSONDecorator`, whose `json.loads` raises on the
    colons in an ISO time string.

    An offset is kept as written, and compared as text: right between times
    with the same one, not between different ones. 0.29.0 and 0.30.0 stored the
    time in UTC, where 01:00+02:00 is 23:00 of the day before: it came back as
    another time, after 08:00+02:00 instead of before it, and the offsets of
    the rows already there were lost.
    """
    impl = Text
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Dialect) -> str | None:
        if value is None:
            return None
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
        """The value to be written, if it is a UUID or the text of one: any
        other text was saved, and every find() of the table then failed on it."""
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


class _EnumDecorator(TypeDecorator):
    """Stores `enum.value`; reconstructs via `enum_cls(value)`.

    Pass `impl_cls=Integer` for IntEnum/IntFlag, `impl_cls=Text` for
    StrEnum and regular Enum. The class-level `impl = Text` satisfies
    SQLA's "TypeDecorator needs an impl" check; `load_dialect_impl`
    overrides to the per-instance impl at dialect-compile time.
    """
    impl = Text
    cache_ok = True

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


class _FromJSONText(TypeDecorator):
    """A plain INTEGER / REAL / NUMERIC / BOOLEAN column for an annotation that
    esuls stored as JSON text: a `NewType`, a `type X = ...` alias, `int |
    float`, an int `Literal` (up to 0.23), a bool under an alias (up to 0.28).
    A table made then still has a TEXT column holding '5': it is read back as
    the number, and compared as one, by CAST (`text_column`, set by the
    schema check): as text 10 < 9."""
    impl = Integer
    cache_ok = True

    class comparator_factory(TypeDecorator.Comparator):
        def operate(self, op: Callable[..., Any], *other: Any, **kwargs: Any) -> Any:
            t: Any = self.expr.type
            if t.text_column and op in _ORDERING:
                return op(sa_cast(self.expr, t._impl_type), *other, **kwargs)
            return super().operate(op, *other, **kwargs)

    def __init__(self, impl_type: Any) -> None:
        self._impl_type = impl_type
        # A TEXT column of an older table: compared by number with CAST. A
        # bool has no order to compare, but the text all the same.
        self.text_column = self.live_text = False
        super().__init__()

    def load_dialect_impl(self, dialect: Dialect) -> Any:
        return dialect.type_descriptor(self._impl_type)

    def bind_processor(self, dialect: Dialect) -> Callable[[Any], Any] | None:
        return None                 # the number as it is: no conversion

    def result_processor(self, dialect: Dialect, coltype: Any) -> Callable[[Any], Any] | None:
        is_bool = isinstance(self._impl_type, Boolean)

        def _process(value: Any) -> Any:
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except ValueError:
                    return value
            if is_bool and value is not None:
                return bool(value)
            return value
        return _process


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
