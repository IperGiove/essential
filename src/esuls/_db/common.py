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
    """The type a `NewType` or a `type X = ...` alias stands for, an `Annotated` in
    it taken off (`get_type_hints` takes off only those it sees). Neither is a class:
    unresolved, `NewType("Cents", int)` would be stored as JSON, and 10 < 9."""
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


_VALID_IDENTIFIER = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*\Z")


def _validate_identifier(name: str) -> str:
    """Refuse a name that is not `[a-zA-Z_][a-zA-Z0-9_]*`: it goes in the SQL as it is."""
    if not _VALID_IDENTIFIER.match(name):
        raise ValueError(f"Invalid SQL identifier: {name!r}")
    return name


def utcnow() -> datetime:
    """Now, in UTC and timezone-aware: the clock of `created_at` and `updated_at`.
    Public for models with timestamps of their own."""
    return datetime.now(UTC)


# Backward-compat alias for any internal/vendored code still importing the
# private name; new call sites should use `utcnow` directly.
_utcnow = utcnow


# Pairs of SQL type names with the same affinity in SQLite, not reported as drift: a
# table made by hand, or by an older esuls, may have one where the dataclass gives the
# other. A bool is 0/1 in both of the first; `DateTime(timezone=True)` gave DATETIME;
# SQLAlchemy's `String` without a length gives VARCHAR.
_EQUIVALENT_TYPES: frozenset[frozenset[str]] = frozenset({
    frozenset({"BOOLEAN", "INTEGER"}),
    frozenset({"DATETIME", "TEXT"}),
    frozenset({"VARCHAR", "TEXT"}),
})


def _normalise_sql_type(t: str) -> str:
    """A SQL type name to compare: upper case, without length and modifiers
    (`VARCHAR(36)` → `VARCHAR`, `UNSIGNED INTEGER` → `UNSIGNED`)."""
    if not t:
        return ""
    head = t.split("(", 1)[0].strip().split()[0]
    return head.upper()


def _types_equivalent(live: str, declared: str) -> bool:
    """Whether SQLite treats the two SQL types alike (`_EQUIVALENT_TYPES`)."""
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
