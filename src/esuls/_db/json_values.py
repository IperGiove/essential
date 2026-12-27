"""Lists, dicts and dataclasses: stored as JSON, read back as their annotation says.
"""
import base64
import enum
import functools
import json
import uuid
from collections.abc import Callable
from dataclasses import asdict, fields, is_dataclass
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, get_args, get_origin, get_type_hints

from sqlalchemy import Text, bindparam, case, func, literal, type_coerce
from sqlalchemy.engine import Dialect
from sqlalchemy.sql import operators as sa_operators
from sqlalchemy.sql.elements import BindParameter
from sqlalchemy.types import TypeDecorator

from .common import _B64_PREFIX, _resolve_alias, _unwrap_optional
from .decimals import _to_decimal
from .values import _enum_member, _is_clause, _WithTheCallers


def _json_encode_default(v: Any) -> Any:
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
    if is_dataclass(v) and not isinstance(v, type):
        return asdict(v)
    raise TypeError(f"Object of type {type(v).__name__} is not JSON serialisable")


# JSON has only text keys: how those of a `Dict[K, V]` column become `K` again. Only for
# the column's own dict, not for one nested in it (`List[Dict[int, X]]`).
_KEY_COERCIONS: dict[type, Callable[[Any], Any]] = {
    int: int,
    float: float,
    Decimal: Decimal,
    uuid.UUID: uuid.UUID,
    bool: lambda k: k == "true",            # json.dumps writes True as "true"
    date: date.fromisoformat,
    datetime: datetime.fromisoformat,
    time: time.fromisoformat,
}


def _coercion_for_key_type(key_type: Any) -> Callable[[Any], Any] | None:
    """What turns a JSON key back into `key_type`, or None if it stays text."""
    if key_type is None or key_type is str:
        return None
    if isinstance(key_type, type) and issubclass(key_type, enum.Enum):
        read: Callable[[Any], Any] = functools.partial(_enum_member, key_type)
    elif key_type in _KEY_COERCIONS:
        read = _KEY_COERCIONS[key_type]
    else:
        return None

    def _key(k: Any) -> Any:
        # Not text: from `from_dict(to_dict())`, without JSON between. And a key the
        # type does not have stays text: one bad key must not fail every read.
        if not isinstance(k, str):
            return k
        try:
            return read(k)
        except (ValueError, ArithmeticError):
            return k
    return _key


def _stringify_dict_key(k: Any) -> Any:
    """A dict key as `json.dumps` accepts it: Decimal, UUID and the others as
    `_json_encode_default` writes them as values."""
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


class _JSONDecorator(_WithTheCallers):
    """A list, dict, set or nested dataclass, as JSON text. Never for a `str`
    column: '123' would come back as an int.

    `key_coercion` gives the keys of a `Dict[K, V]` their type back on read. What
    JSON does not have stays lost: a tuple or a set is read back as a list, and the
    keys of a nested dict (`List[Dict[int, X]]`) as text.
    """
    cache_ok = True
    callers = "_key_coercion", "_reader"

    class comparator_factory(TypeDecorator.Comparator):
        def operate(self, op: Callable[..., Any], *other: Any, **kwargs: Any) -> Any:
            # LIKE matches the text, not a JSON-encoded pattern: '%python%'
            # was encoded as '"%python%"' and matched no list of tags; and a
            # JSON string loses its quotes, so 'se%' matches "sell".
            if op in (sa_operators.like_op, sa_operators.not_like_op,
                      sa_operators.ilike_op, sa_operators.not_ilike_op):
                # Text that is not JSON (written by another program) as it is: on it
                # json_extract fails the whole query. A JSON string by its value. A list
                # or an object as written, with its escapes (\\u00e9) written out.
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
        self, *, key_coercion: Callable[[Any], Any] | None = None,
        reader: Callable[[Any], Any] | None = None,
    ) -> None:
        self._key_coercion = key_coercion
        self._reader = reader
        super().__init__()

    def process_bind_param(self, value: Any, dialect: Dialect) -> str | None:
        if value is None:
            return None
        if isinstance(value, dict):
            # JSON spec only allows str/int/float/bool/None keys. Convert
            # other key types (Decimal, UUID, Enum, ...) via the symmetric
            # helper so `key_coercion` can reverse them on read.
            value = {_stringify_dict_key(k): v for k, v in value.items()}
        return json.dumps(value, default=_json_encode_default)

    def process_result_value(self, value: Any, dialect: Dialect) -> Any:
        if value is None:
            return None
        try:
            decoded = json.loads(value)
        except ValueError:
            # Not JSON: written by another program. As it is, rather than
            # failing every read of the table.
            return value
        if self._reader is not None:
            try:
                return self._reader(decoded)
            except ReferenceError:
                raise                   # never: see `_WithTheCallers`
            except Exception:
                pass                # data of another shape: give it back as it is
        if self._key_coercion is not None and isinstance(decoded, dict):
            return {self._key_coercion(k): v for k, v in decoded.items()}
        return decoded


def _json_reader(tp: Any, _open: dict | None = None) -> Callable[[Any], Any] | None:
    """How to turn the decoded JSON of a field annotated `tp` back into what the
    annotation says (JSON has text for Decimal, dates and UUIDs, objects for
    dataclasses), or None when it is that already. Sets and tuples stay lists.

    `_open`: the dataclasses and aliases this call is inside of, each with its
    reader once made, for one that refers to itself (`children: List["Node"]`).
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
            return functools.partial(_read_once_made, made)
        entered.append(_open.setdefault(key, [None]))
    reader = _reader_of(tp, _open)
    for made in entered:
        made[0] = reader
    return reader


def _read_once_made(made: list[Any], value: Any) -> Any:
    return value if made[0] is None else made[0](value)


def _reader_of(tp: Any, _open: dict) -> Callable[[Any], Any] | None:
    """`_json_reader`, for a type that is no alias."""
    if tp is Decimal:
        return lambda v: _to_decimal(v) if isinstance(v, (str, int, float)) else v
    if tp in (datetime, date, time):
        return lambda v: tp.fromisoformat(v) if isinstance(v, str) else v
    if tp is uuid.UUID:
        return lambda v: uuid.UUID(v) if isinstance(v, str) else v
    if tp is bytes:
        # Came back as "b64:...".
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

        def _dataclass(v: Any) -> Any:
            if not isinstance(v, dict) or not set(v) <= set(readers):
                return v
            values = {k: x if x is None or (read := readers[k]) is None else read(x)
                      for k, x in v.items()}
            obj = tp(**{k: x for k, x in values.items() if k in init})
            # A field with init=False was written too, and made the row come
            # back as a dict.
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
        # A tuple of fixed length, `Tuple[Decimal, Decimal]`: a list, as other tuples.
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


def _json_text(stored: Any) -> str | None:
    """A JSON list or object as esuls wrote it, with its non-ASCII characters
    as themselves instead of \\u escapes: what LIKE on such a column matches."""
    try:
        out = json.dumps(json.loads(stored), ensure_ascii=False)
    except (ValueError, TypeError):
        return stored
    # Half a surrogate pair is no text to SQLite: one such row fails every LIKE on
    # the column.
    return out.encode("utf-8", "replace").decode()
