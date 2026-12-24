"""Column types: how a Python value is stored, and compared, in SQLite.
"""
import base64
import contextlib
import decimal
import enum
import functools
import inspect
import json
import math
import sqlite3
import uuid
from dataclasses import asdict, fields, is_dataclass
from datetime import date, datetime, time, timezone
from decimal import Decimal
from typing import Any, Callable, Dict, Optional, get_args, get_origin, get_type_hints

from sqlalchemy import (
    Boolean, Float, Integer, LargeBinary, Numeric, Text, bindparam, case, func, literal,
    cast as sa_cast, select, type_coerce,
)
from sqlalchemy.sql import operators as sa_operators
from sqlalchemy.sql.elements import BindParameter, ClauseElement, ColumnElement
from sqlalchemy.types import NullType, TypeDecorator

from .common import _B64_PREFIX, _SQLITE, _resolve_alias, _unwrap_optional


# ─── TypeDecorators ──────────────────────────────────────────────────────
#
# Each Python-level type that needs a roundtrip gets a SQLA TypeDecorator.
# These attach to specific columns; bare `str` columns get plain `Text`
# (no JSON guessing). This is the structural fix for the previous
# `_deserialize_value` `json.loads(value)` fallback that silently
# converted str-holding-"123" into int 123.


def _unquoted(value):
    """A value an older esuls stored as JSON text ('"9.50"'), as the text in
    it; anything else as it is. A NewType or `type X = ...` alias over a
    Decimal, a date, a UUID, a str... was a JSON column up to 0.28 (the audit
    of 0.27.0, V4); a row a process of then writes still comes that way."""
    if isinstance(value, str) and value[:1] == '"':
        try:
            out = json.loads(value)
        except ValueError:
            return value
        if isinstance(out, str):
            return out
    return value


def _read_old_json(value, parse):
    """`parse` of the text in a value an older esuls stored as JSON; that text
    itself if the type cannot read it. Up to 0.28 a "" or an "N/A" under
    `NewType("Money", Decimal)` came back as it was; from 0.29 it made every
    find() of the table raise (the audit of 0.30.0)."""
    plain = _unquoted(value)
    if plain is value:
        return parse(value)
    try:
        return parse(plain)
    except (ValueError, ArithmeticError):
        return plain


def _json_encode_default(v):
    """JSON default for nested values embedded in list/dict/set columns."""
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, time):
        return v.isoformat()
    if isinstance(v, bytes):
        return _B64_PREFIX + base64.b64encode(v).decode("ascii")
    if isinstance(v, enum.Enum):
        return v.value
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, uuid.UUID):
        return str(v)
    if isinstance(v, (set, frozenset)):
        return list(v)
    if is_dataclass(v):
        return asdict(v)
    raise TypeError(f"Object of type {type(v).__name__} is not JSON serialisable")


# Annotation-driven key coercion for JSON dict columns. When a dataclass
# field is declared `Dict[K, V]`, the column-level `_JSONDecorator` reads
# `K` and uses the matching callable to restore the original key type on
# load. JSON serialises non-string keys as strings (lossy by design), so
# without this the read path returns `Dict[str, V]` regardless of `K`.
#
# Limitation: only applies at the column boundary. Nested dicts inside a
# list/dict column (e.g. `List[Dict[int, X]]`) are NOT coerced — JSON
# loses that nesting information and we can't recover it from the
# annotation. If you need full-fidelity nested keys, coerce at the
# application boundary.
_KEY_COERCIONS: Dict[type, Callable[[Any], Any]] = {
    int: int,
    float: float,
    Decimal: Decimal,
    uuid.UUID: uuid.UUID,
    bool: lambda k: k == "true",            # json.dumps writes True as "true"
    date: date.fromisoformat,
    datetime: datetime.fromisoformat,
    time: time.fromisoformat,
}


def _coercion_for_key_type(key_type) -> Optional[Callable[[Any], Any]]:
    """Return a callable that converts a JSON-loaded `str` key back to `key_type`.

    Returns None for `str` (the no-op default) and for types we don't
    know how to coerce (the value falls through as str — preserving the
    pre-coercion behaviour for unrecognised types).
    """
    if key_type is None or key_type is str:
        return None
    if isinstance(key_type, type) and issubclass(key_type, enum.Enum):
        read = functools.partial(_enum_member, key_type)
    elif (read := _KEY_COERCIONS.get(key_type)) is None:
        return None

    def _key(k):
        # Only text is read: `from_dict(to_dict())` without JSON between has
        # the keys as they were, and True became False. And a key the type
        # does not have stays text: one None in a Dict[int, X] made every
        # find() of the table raise (the audit of 0.30.0).
        if not isinstance(k, str):
            return k
        try:
            return read(k)
        except (ValueError, ArithmeticError):
            return k
    return _key


def _enum_member(enum_cls, value):
    """The member for a stored value, also when it was stored as text: an
    Enum whose values are ints, in a TEXT column or as a JSON key, comes back
    as '2', and `Level('2')` is no member.

    The class itself is asked last: a `_missing_` that returns a default took
    '2' for unknown, every member read back as that default, and the next
    save wrote it (the audit of 0.30.0)."""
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


def _stringify_dict_key(k):
    """Convert a dict key to something `json.dumps` will accept.

    JSON only allows str / int / float / bool / None as keys, and
    `json.dumps` stringifies the non-string variants automatically.
    Other types (Decimal, UUID, etc.) need explicit conversion or
    `json.dumps` raises TypeError. We mirror the value-side
    `_json_encode_default` for symmetry, so a key written via the JSON
    column comes back through the right coercion on read.
    """
    if isinstance(k, (str, int, float, bool)) or k is None:
        return k
    if isinstance(k, (date, datetime, time)):
        return k.isoformat()
    if isinstance(k, Decimal):
        return str(k)
    if isinstance(k, uuid.UUID):
        return str(k)
    if isinstance(k, enum.Enum):
        return k.value
    # Fall through — json.dumps will raise TypeError with a clear message.
    return k


class _JSONDecorator(TypeDecorator):
    """JSON-encoded TEXT column for list / dict / set / nested dataclass fields.

    NEVER attach this to a bare `str` column — that is the bug being fixed.

    For `Dict[K, V]` columns, pass `key_coercion=<callable>` to restore
    the original key type on read (`{1: 0.5}` round-trips as `{1: 0.5}`
    instead of `{"1": 0.5}`). Without `key_coercion`, JSON behavior is
    preserved (all keys are str on read).

    Other annotation-vs-runtime footguns to remember (dataclass annotations
    are NOT enforced at runtime — these are JSON limitations):

      - `Tuple[X, ...]`: JSON has no tuple, so `(1, 2)` round-trips as
        `[1, 2]` (a list). Declare `List[X]` if you care about the runtime
        type matching the annotation.
      - `Set[X]` / `FrozenSet[X]`: same — round-trips as list (order loss).
      - Nested dict keys (`List[Dict[int, X]]`) are NOT coerced —
        `key_coercion` only fires at the column boundary.
    """
    impl = Text
    cache_ok = True

    class comparator_factory(TypeDecorator.Comparator):
        def operate(self, op, *other, **kwargs):
            # LIKE matches the text, not a JSON-encoded pattern: '%python%'
            # was encoded as '"%python%"' and matched no list of tags; and a
            # JSON string loses its quotes, so 'se%' matches "sell".
            if op in (sa_operators.like_op, sa_operators.not_like_op,
                      sa_operators.ilike_op, sa_operators.not_ilike_op):
                # Text that is not JSON (written by another program) as it is:
                # json_extract failed the whole query on it. A JSON string by
                # its value. A list or an object as written, its escapes
                # (\\u00e9) written out: '%café%' found nothing (found
                # re-running the audit on 0.27.0).
                x = self.expr
                plain = type_coerce(case(
                    # A NaN, which Python writes and SQLite does not take for
                    # JSON, has escapes to write out too.
                    (func.json_valid(x) == 0, case(
                        (func.instr(x, "\\u") > 0, func.esuls_json_text(x)), else_=x)),
                    (func.json_type(x) == "text", func.json_extract(x, "$")),
                    (func.instr(x, "\\u") > 0, func.esuls_json_text(x)),
                    else_=x,
                ), Text())
                pattern = other[0]
                if isinstance(pattern, BindParameter):
                    # The compiled path's parameter, typed as the column:
                    # it would be JSON-encoded too.
                    pattern = bindparam(pattern.key, type_=Text())
                elif not _is_clause(pattern):
                    pattern = literal(pattern, type_=Text())
                return op(plain, pattern, *other[1:], **kwargs)
            return super().operate(op, *other, **kwargs)

    def __init__(
        self, *, key_coercion: Optional[Callable[[Any], Any]] = None,
        reader: Optional[Callable[[Any], Any]] = None,
    ):
        self._key_coercion = key_coercion
        self._reader = reader
        super().__init__()

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, dict):
            # JSON spec only allows str/int/float/bool/None keys. Convert
            # other key types (Decimal, UUID, Enum, ...) via the symmetric
            # helper so `key_coercion` can reverse them on read.
            value = {_stringify_dict_key(k): v for k, v in value.items()}
        return json.dumps(value, default=_json_encode_default)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        try:
            decoded = json.loads(value)
        except ValueError:
            # Not JSON: written by another program. As it is, rather than
            # failing every read of the table (found re-running the audit on
            # 0.27.0).
            return value
        if self._reader is not None:
            try:
                return self._reader(decoded)
            except Exception:
                pass                # data of another shape: give it back as it is
        if self._key_coercion is not None and isinstance(decoded, dict):
            return {self._key_coercion(k): v for k, v in decoded.items()}
        return decoded


def _json_reader(tp, _open: Optional[dict] = None) -> Optional[Callable[[Any], Any]]:
    """How to turn the decoded JSON of a field annotated `tp` back into what the
    annotation says, or None when the JSON is it already.

    JSON has strings for Decimal, dates and UUIDs, objects for dataclasses:
    `List[Decimal]` came back as strings, an `Optional[Point]` as a dict (the
    0.23.1 audit, C6). Containers stay lists, as documented for sets and tuples.

    `_open`: the dataclasses and aliases this call is inside of, each with
    its reader once made. One that refers to itself, `children: List["Node"]`
    or `type Tree = dict[str, Tree]`, was followed for ever, and the AsyncDB
    could not be constructed (the audit of 0.30.0).
    """
    _open = {} if _open is None else _open
    alias, tp = tp, _resolve_alias(_unwrap_optional(_resolve_alias(tp)))
    entered = []
    for key in {id(alias): alias, id(tp): tp}.values():
        if key is tp and not (isinstance(tp, type) and is_dataclass(tp)):
            continue
        try:
            made = _open.get(key)
        except TypeError:               # not hashable: no name to refer to it by
            continue
        if made is not None:
            return lambda v: v if made[0] is None else made[0](v)
        entered.append(_open.setdefault(key, [None]))
    reader = _reader_of(tp, _open)
    for made in entered:
        made[0] = reader
    return reader


def _reader_of(tp, _open: dict) -> Optional[Callable[[Any], Any]]:
    """`_json_reader`, for a type that is no alias."""
    if tp is Decimal:
        return lambda v: _to_decimal(v) if isinstance(v, (str, int, float)) else v
    for kind in (datetime, date, time):
        if tp is kind:
            return lambda v, k=kind: k.fromisoformat(v) if isinstance(v, str) else v
    if tp is uuid.UUID:
        return lambda v: uuid.UUID(v) if isinstance(v, str) else v
    if tp is bytes:
        # Came back as "b64:..." (the audit of 0.30.0).
        return lambda v: (base64.b64decode(v[len(_B64_PREFIX):])
                          if isinstance(v, str) and v.startswith(_B64_PREFIX) else v)
    if isinstance(tp, type) and issubclass(tp, enum.Enum):
        return lambda v: _enum_member(tp, v)
    if isinstance(tp, type) and is_dataclass(tp):
        try:
            hints = get_type_hints(tp)
        except NameError:
            hints = {}      # a name imported under TYPE_CHECKING: values as JSON has them
        readers = {f.name: _json_reader(hints.get(f.name), _open) for f in fields(tp)}
        init = {f.name for f in fields(tp) if f.init}

        def _dataclass(v):
            if not isinstance(v, dict) or not set(v) <= set(readers):
                return v
            values = {k: x if x is None or readers[k] is None else readers[k](x)
                      for k, x in v.items()}
            obj = tp(**{k: x for k, x in values.items() if k in init})
            # A field with init=False was written too, and made the row come
            # back as a dict (the audit of 0.27.0).
            for k, x in values.items():
                if k not in init:
                    object.__setattr__(obj, k, x)
            return obj
        return _dataclass
    origin, args = get_origin(tp), get_args(tp)
    if origin in (list, set, frozenset) or (origin is tuple and len(args) == 2 and args[1] is ...):
        elem = _json_reader(args[0], _open) if args else None
        if elem is None:
            return None
        return lambda v: [x if x is None else elem(x) for x in v] if isinstance(v, list) else v
    if origin is tuple and args and args != ((),):
        # A tuple of fixed length, `Tuple[Decimal, Decimal]`: came back as
        # strings (the audit of 0.27.0). A list, as other tuples.
        each = [_json_reader(a, _open) for a in args]
        if all(r is None for r in each):
            return None
        return lambda v: [
            x if x is None or r is None else r(x) for x, r in zip(v, each)
        ] if isinstance(v, list) and len(v) == len(each) else v
    if origin is dict and len(args) == 2:
        key, val = _coercion_for_key_type(_resolve_alias(args[0])), _json_reader(args[1], _open)
        if key is None and val is None:
            return None
        return lambda v: {
            (k if key is None else key(k)): (x if x is None or val is None else val(x))
            for k, x in v.items()
        } if isinstance(v, dict) else v
    return None


class _UTCDateTimeDecorator(TypeDecorator):
    """TZ-aware datetime stored as ISO 8601 in UTC (Text column).

    SQLA's stock `DateTime(timezone=True)` on SQLite parses datetimes
    through a regex that drops the offset on read — naive datetime
    returned for what was stored as tz-aware. We bypass it by handling
    `isoformat()` / `fromisoformat()` ourselves.

    Always written in UTC, filters included: SQLite compares the text, and
    "10:30+01:00" sorts after "10:00+00:00" though it is half an hour
    before it. A datetime in another zone was stored with its own offset and
    compared as text, so "the last 30 minutes, Rome time" counted nothing
    and `delete_many(created_at__lt=...)` deleted what it should have kept
    (the 0.23.1 audit, A3). Rows stored that way before are rewritten in UTC
    (`AsyncDB._fix_stored_values`).

    Naive datetimes on the bind path are assumed UTC (legacy data from
    before the UTC switch). The result path always returns tz-aware UTC.
    """
    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc).isoformat()
        return value.astimezone(timezone.utc).isoformat()

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if not isinstance(value, datetime):
            try:
                value = datetime.fromisoformat(value)
            except ValueError:
                value = _read_old_json(value, datetime.fromisoformat)
                if isinstance(value, str):
                    return value
        if value.tzinfo is timezone.utc:       # what is written: nothing to do
            return value
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


# What `_UTCDateTimeDecorator` writes, as a GLOB: the date, 'T', the time, and
# +00:00 at the end, fractions of a second or not.
_UTC_TEXT_GLOB = (
    "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T[0-9][0-9]:[0-9][0-9]:[0-9][0-9]*+00:00"
)


def _in_utc_text(value) -> Optional[str]:
    """A stored date as `_UTCDateTimeDecorator` writes it, or None if it is none."""
    try:
        dt = datetime.fromisoformat(_unquoted(value))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


class _TimeDecorator(TypeDecorator):
    """Time-of-day stored as ISO 8601 (Text column).

    `datetime.time` has no native SQLite storage class, so — like
    `_UTCDateTimeDecorator` does for `datetime` — we store `isoformat()`
    ("13:45:00", "09:30:00.500000", optionally "13:45:00+02:00") and parse
    it back with `time.fromisoformat()`. Without this, a `time` field would
    fall through to `_JSONDecorator`, whose `json.loads` raises on the
    colons in an ISO time string.

    An offset is kept as written, and compared as text: right between times
    with the same one, not between different ones. 0.29.0 and 0.30.0 stored
    the time in UTC, where 01:00+02:00 is 23:00 of the day before: it came
    back as another time, after 08:00+02:00 instead of before it, and the
    offsets of the rows already there were lost (the audit of 0.30.0).
    """
    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return value.isoformat()

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, time):
            return value
        try:
            return time.fromisoformat(value)
        except ValueError:
            return _read_old_json(value, time.fromisoformat)


# ─── Decimal: stored as text, compared and computed as numbers ───────────
#
# A Decimal is stored as its text, the only lossless form SQLite has. Text is
# also how SQLite compared it, though: "9.50" > "50", "-5" < "-20", an ORDER BY
# that put 1E+3 between 2 and 100.25, `delete_many(amount__lt=5)` that deleted
# 7 rows of 8. `col("amount") + 5` was a concatenation (100 + 5 = 1005) and
# SUM/AVG went through floating point (the 0.23.1 audit, A2).
#
# The stored text stays as it is, readable and writable by anything. What
# changes is what esuls asks SQLite: comparisons, ORDER BY, GROUP BY, MIN and
# MAX on a Decimal column use the collation `esuls_decimal`, which compares the
# numbers; + - * / and SUM/AVG call functions that compute in Decimal. Both are
# registered on every connection esuls opens (`_attach_pragmas`). An index on
# the column is BINARY and cannot serve these comparisons: a filter on a
# Decimal column scans, and runs in a thread like any scan (`_bounded`).

_DEC_COLLATION = "esuls_decimal"
# Wide enough for + - * of any real amount to be exact. Not unlimited: one
# stored 1e-20000000 made a sum of twenty million digits (found re-running the
# audit on 0.27.0); past 1000 digits a result is rounded.
_EXACT = decimal.Context(prec=1000, Emax=decimal.MAX_EMAX, Emin=decimal.MIN_EMIN)


def _to_decimal(value) -> Decimal:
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
def _decimal_order(value):
    """Sort key: numbers in order, then NaN, then text that is no number."""
    try:
        d = _to_decimal(value)
    except (decimal.InvalidOperation, ValueError, TypeError):
        return (2, str(value))
    return (1,) if d.is_nan() else (0, d)


def _compare_decimals(a: str, b: str) -> int:
    ka, kb = _decimal_order(a), _decimal_order(b)
    return (ka > kb) - (ka < kb)


def _decimal_function(op):
    def _run(a, b):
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
    def __init__(self):
        self.total: Optional[Decimal] = None
        self.n = 0

    def step(self, value):
        if value is not None:
            d = _to_decimal(value)
            self.total = d if self.total is None else _EXACT.add(self.total, d)
            self.n += 1

    def finalize(self):
        return None if self.total is None else str(self.total)


class _DecimalAvg(_DecimalSum):
    def finalize(self):
        if self.total is None:
            return None
        # Exact where the quotient ends; a third is rounded, at 28 digits or
        # at as many as the sum has: the average of one 36-digit row was not
        # that row (the audit of 0.30.0).
        digits = len(self.total.as_tuple().digits) if self.total.is_finite() else 0
        return str(decimal.Context(prec=max(28, digits + len(str(self.n)) + 1)).divide(
            self.total, Decimal(self.n)))


_DECIMAL_FUNCTIONS = {
    "esuls_dec_add": _decimal_function(_EXACT.add),
    "esuls_dec_sub": _decimal_function(_EXACT.subtract),
    "esuls_dec_mul": _decimal_function(_EXACT.multiply),
    "esuls_dec_div": _decimal_function(_decimal_divide),
}


def _register_decimal_sql(dbapi_conn) -> None:
    dbapi_conn.create_collation(_DEC_COLLATION, _compare_decimals)
    for name, fn in _DECIMAL_FUNCTIONS.items():
        dbapi_conn.create_function(name, 2, fn, deterministic=True)
    dbapi_conn.create_function(
        "esuls_dec_neg", 1,
        lambda a: None if a is None else str(_EXACT.minus(_to_decimal(a))), deterministic=True,
    )
    dbapi_conn.create_aggregate("esuls_dec_sum", 1, _DecimalSum)
    dbapi_conn.create_aggregate("esuls_dec_avg", 1, _DecimalAvg)
    dbapi_conn.create_function("esuls_json_text", 1, _json_text, deterministic=True)


def _json_text(stored):
    """A JSON list or object as esuls wrote it, with its non-ASCII characters
    as themselves instead of \\u escapes: what LIKE on such a column matches."""
    try:
        out = json.dumps(json.loads(stored), ensure_ascii=False)
    except (ValueError, TypeError):
        return stored
    # Half a surrogate pair is no text to SQLite: one such row failed every
    # LIKE on the column (the audit of 0.30.0).
    return out.encode("utf-8", "replace").decode()


_DEC_COMPARE = frozenset({
    sa_operators.eq, sa_operators.ne, sa_operators.lt, sa_operators.le,
    sa_operators.gt, sa_operators.ge,
})
_DEC_ARITHMETIC = {
    sa_operators.add: "esuls_dec_add", sa_operators.sub: "esuls_dec_sub",
    sa_operators.mul: "esuls_dec_mul", sa_operators.truediv: "esuls_dec_div",
}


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


def _first(value, *_):
    return value


def _value_shape(value):
    """What of a filter value decides how `find()` compiles it: its type, and
    for a bool (a null test's flag) or a pair (`between`) the value's own."""
    kind = type(value)
    if kind is bool:
        return value
    if (kind is tuple or kind is list) and len(value) == 2:
        return kind, type(value[0]), type(value[1])
    return kind             # a long one's types were 48 MB of keys (the audit of 0.30.0)


def _ordering(order_by):
    """`order_by`, once for all the places that go through it: an iterator was
    empty at the second, the rows came unsorted, and so did those of every
    later call of the same shape (the audit of 0.30.0)."""
    if order_by is None or isinstance(order_by, (str, list, tuple)):
        return order_by
    return list(order_by)


def _is_clause(value) -> bool:
    return isinstance(value, ClauseElement) or hasattr(value, "__clause_element__")


def _changes(dbapi) -> int:
    """`total_changes`, or 0 on a connection closed under the transaction (its
    COMMIT then says so)."""
    try:
        return dbapi.total_changes
    except sqlite3.Error:
        return 0


# The largest LIMIT a read may run with on the event loop (`AsyncDB._bounded`).
_INLINE_LIMIT = 1000
_MANY_IN = 1000


def _is_number_type(t) -> bool:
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
    digits of a total (found re-running the audit on 0.27.0)."""
    impl = Integer
    cache_ok = True

    def __init__(self, impl_type):
        super().__init__()
        self.impl = impl_type

    def load_dialect_impl(self, dialect):
        return dialect.type_descriptor(self.impl)

    class comparator_factory(TypeDecorator.Comparator):
        def operate(self, op, *other, **kwargs):
            right = other[0] if other else None
            if isinstance(right, Decimal):
                # A plain Decimal, as a parameter of the column's own type,
                # was refused by sqlite3 (the audit of 0.30.0).
                right = literal(right, type_=_DecimalDecorator())
                other = (right, *other[1:])
            if _is_clause(right) and isinstance(getattr(right, "type", None), _DecimalDecorator):
                if op in _DEC_ARITHMETIC:
                    return getattr(func, _DEC_ARITHMETIC[op])(self.expr, right, type_=right.type)
                if op in _DEC_COMPARE:
                    return op(_decimal_ordered(sa_cast(self.expr, Text())), right)
            return super().operate(op, *other, **kwargs)


def _decimal_ordered(expr) -> ColumnElement:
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
        def _value(self, value):
            return value if _is_clause(value) else literal(value, type_=self.expr.type)

        def _compared(self, value):
            # A column of numbers as text, for the collation to compare it by
            # number: with an INTEGER column on the other side SQLite turned
            # the Decimal into a REAL first (found re-running the audit on
            # 0.27.0).
            if _is_clause(value) and _is_number_type(getattr(value, "type", None)):
                return sa_cast(value, Text())
            return self._value(value)

        def operate(self, op, *other, **kwargs):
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
                        # after 400 of them (the audit of 0.30.0).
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

        def reverse_operate(self, op, other, **kwargs):
            if op in _DEC_ARITHMETIC:
                return getattr(func, _DEC_ARITHMETIC[op])(
                    self._value(other), self.expr, type_=self.expr.type,
                )
            return super().reverse_operate(op, other, **kwargs)

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return str(value if isinstance(value, Decimal) else Decimal(str(value)))

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if isinstance(value, str) and value[:1] == '"':
            return _read_old_json(value, Decimal)
        return _to_decimal(value)


class _UUIDDecorator(TypeDecorator):
    impl = Text
    cache_ok = True

    def coerce(self, value):
        """The value to be written, if it is a UUID or the text of one: any
        other text was saved, and every find() of the table then failed on it
        (the audit of 0.30.0)."""
        if not isinstance(value, uuid.UUID):
            try:
                uuid.UUID(value)
            except (ValueError, TypeError, AttributeError):
                raise ValueError(f"{value!r} is not a UUID") from None
        return value

    def process_bind_param(self, value, dialect):
        return None if value is None else str(value)

    def process_result_value(self, value, dialect):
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
        def operate(self, op, *other, **kwargs):
            t = self.expr.type
            if t.text_column and op in _ORDERING:
                # Ints in a TEXT column: as text 10 < 5, and `prio >= MID`
                # missed HIGH (the audit of 0.27.0, V7). Equality needs none.
                other = tuple(o if _is_clause(o) else literal(o, type_=t) for o in other)
                return op(sa_cast(self.expr, Integer()), *other, **kwargs)
            return super().operate(op, *other, **kwargs)

    def __init__(self, enum_cls, *, impl_cls=Text):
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
    def python_type(self):
        return self.enum_cls

    def load_dialect_impl(self, dialect):
        return dialect.type_descriptor(self._impl_cls())

    def coerce(self, value):
        """The member for a value about to be written; ValueError for one
        the enum does not have. Written as they were, values outside the enum
        made every later read of the row fail (the 0.23.1 audit, B3). Only
        writes check: a filter value may be a LIKE pattern."""
        return value if isinstance(value, self.enum_cls) else self.enum_cls(value)

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return value.value if isinstance(value, enum.Enum) else value

    def process_result_value(self, value, dialect):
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
        def operate(self, op, *other, **kwargs):
            t = self.expr.type
            if t.text_column and op in _ORDERING:
                return op(sa_cast(self.expr, t._impl_type), *other, **kwargs)
            return super().operate(op, *other, **kwargs)

    def __init__(self, impl_type):
        self._impl_type = impl_type
        # A TEXT column of an older table: compared by number with CAST. A
        # bool has no order to compare, but the text all the same.
        self.text_column = self.live_text = False
        super().__init__()

    def load_dialect_impl(self, dialect):
        return dialect.type_descriptor(self._impl_type)

    def bind_processor(self, dialect):
        return None                 # the number as it is: no conversion

    def result_processor(self, dialect, coltype):
        is_bool = isinstance(self._impl_type, Boolean)

        def _process(value):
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

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        return f"{value.year:04d}-{value.month:02d}-{value.day:02d}"

    def process_result_value(self, value, dialect):
        if value is None or isinstance(value, date):
            return value
        return _read_old_json(value, date.fromisoformat)


class _BytesFromJSON(TypeDecorator):
    """bytes under a NewType or a `type X = ...` alias: a BLOB; up to 0.28 it
    was JSON text, '"b64:..."'."""
    impl = LargeBinary
    cache_ok = True

    def process_result_value(self, value, dialect):
        if isinstance(value, str):
            text_ = _unquoted(value)
            if text_.startswith(_B64_PREFIX):
                return base64.b64decode(text_[len(_B64_PREFIX):])
        return value


_NUMBERS = frozenset({int, float})


def _is_integer_type(t) -> bool:
    """INTEGER storage: also a NewType or alias over int (`_FromJSONText`),
    whose autoincrement key got a UUID and "datatype mismatch" (found
    re-running the audit on 0.27.0)."""
    return isinstance(t, Integer) or (
        isinstance(t, _FromJSONText) and isinstance(t._impl_type, Integer)
    )


def _literal_type(tp):
    """The type of a `Literal`'s values when they share one: str or int."""
    values = get_args(tp)
    kinds = {type(v) for v in values}
    if kinds == {str}:
        return str
    if kinds == {int}:
        return int
    return None
