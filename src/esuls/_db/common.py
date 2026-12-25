"""Types and names used by every part: unions, aliases, identifiers, the clock.
"""
import re
import types
from datetime import UTC, datetime
from typing import Annotated, Any, Union, get_origin

from sqlalchemy.dialects.sqlite import dialect as _sqlite_dialect

# ─── transport-level encoding for BaseModel.to_dict / from_dict ──────────
#
# Used when models are shipped over JSON (cache APIs, IPC). The DB layer
# uses TypeDecorators instead — these two paths are intentionally separate.

_B64_PREFIX = "b64:"


def _get_union_origin(tp: Any) -> Any:
    """Return Union/UnionType if `tp` is a Union (any form), else None.

    Handles both `typing.Optional[X]` / `Union[...]` and PEP 604 `X | None`
    (which has origin `types.UnionType`, not `typing.Union`).
    """
    if tp is None:
        return None
    if getattr(tp, "__origin__", None) is Union:
        return Union
    if isinstance(tp, types.UnionType):
        return types.UnionType
    return None


def _is_bytes_field(ftype: Any) -> bool:
    """True for `bytes`, `Optional[bytes]`, and `bytes | None`."""
    if ftype is bytes:
        return True
    if _get_union_origin(ftype) is not None:
        return bytes in getattr(ftype, "__args__", ())
    return False


def _unwrap_optional(tp: Any) -> Any:
    """Drop NoneType from a Union and return the lone remaining arg, if any.

    Returns `tp` unchanged when it's not a Union or has multiple non-None args.
    """
    if _get_union_origin(tp) is None:
        return tp
    args = [a for a in getattr(tp, "__args__", ()) if a is not type(None)]
    if len(args) == 1:
        return args[0]
    return tp


def _resolve_alias(tp: Any) -> Any:
    """The type a `NewType` or a `type X = ...` alias stands for.

    Neither is a class, so both fell through to the JSON fallback: `Cents =
    NewType("Cents", int)` was stored as text and compared as text, 10 < 9. An
    `Annotated` in one too: `get_type_hints` takes off only those it sees, and
    `type Money = Annotated[Decimal, "EUR"]` was JSON still.
    """
    for _ in range(16):
        if hasattr(tp, "__supertype__"):            # NewType
            tp = tp.__supertype__
        elif type(tp).__name__ == "TypeAliasType":  # PEP 695
            tp = tp.__value__
        elif get_origin(tp) is Annotated:
            tp = tp.__origin__
        else:
            break
    return tp


_VALID_IDENTIFIER = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


def _validate_identifier(name: str) -> str:
    """Reject SQL identifiers that don't match `[a-zA-Z_][a-zA-Z0-9_]*`.

    The schema-column whitelist on AsyncDB is the primary defence; this
    second gate exists so the table_name argument (which isn't a schema
    column) is still validated.
    """
    if not _VALID_IDENTIFIER.match(name):
        raise ValueError(f"Invalid SQL identifier: {name!r}")
    return name


def utcnow() -> datetime:
    """Timezone-aware UTC `now`.

    The canonical clock for everything in this module: `BaseModel` /
    `TimestampedModel` / `TimestampedIntModel` defaults, `_item_to_row`,
    `update_fields`. Public so callers that build their own
    `TimestampedXxxModel`-style bases can stay consistent.

    Centralised so a future swap (e.g. injectable clock for testing) only
    touches this one symbol.
    """
    return datetime.now(UTC)


# Backward-compat alias for any internal/vendored code still importing the
# private name; new call sites should use `utcnow` directly.
_utcnow = utcnow


# Pairs of SQL type names that SQLite treats as functionally interchangeable
# (same type affinity). The drift detector uses this to avoid false-positive
# warnings when a live table was created with one of these names by an
# older version of the code (or by hand) and the dataclass would now
# declare the other.
#
#   BOOLEAN <-> INTEGER : both have NUMERIC affinity; bool is stored as
#                         0/1 either way. An older table built with
#                         `Integer` for a bool field is functionally
#                         identical to a fresh one built with `Boolean`.
#   DATETIME <-> TEXT   : we now store datetimes via _UTCDateTimeDecorator
#                         (TEXT), but older code used `DateTime(timezone=True)`
#                         which rendered as DATETIME.
#   VARCHAR  <-> TEXT   : SQLA's `String` without length renders VARCHAR;
#                         our `Text` renders TEXT. Both have TEXT affinity.
_EQUIVALENT_TYPES: frozenset[frozenset[str]] = frozenset({
    frozenset({"BOOLEAN", "INTEGER"}),
    frozenset({"DATETIME", "TEXT"}),
    frozenset({"VARCHAR", "TEXT"}),
})


def _normalise_sql_type(t: str) -> str:
    """Reduce a SQL type declaration to a comparable head token.

    Strips length / precision parens (`VARCHAR(36)` → `VARCHAR`) and
    multi-word modifiers (`UNSIGNED INTEGER` → `UNSIGNED`), then
    uppercases. Returns "" for falsy input.
    """
    if not t:
        return ""
    head = t.split("(", 1)[0].strip().split()[0]
    return head.upper()


def _types_equivalent(live: str, declared: str) -> bool:
    """True if two SQL type names compare equal under SQLite's affinity rules.

    Both inputs are normalised via `_normalise_sql_type` (strips
    `(length)` parens, takes the first whitespace-separated token,
    uppercases). The `_EQUIVALENT_TYPES` map then declares a small set
    of "same-affinity" pairs the drift detector should treat as equal.
    """
    a = _normalise_sql_type(live)
    b = _normalise_sql_type(declared)
    if a == b:
        return True
    return frozenset({a, b}) in _EQUIVALENT_TYPES


def _quoted(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


class _Done:
    """An awaitable already done, with nothing to give."""
    __slots__ = ()

    def __await__(self) -> Any:         # typing wants a Generator, `await` an iterator
        return iter(())


_DONE = _Done()


_UNSET: Any = object()


_SQLITE = _sqlite_dialect()
