"""The base classes of a table's dataclass.
"""
import base64
import enum
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, TypeVar, get_type_hints

from .common import _B64_PREFIX, _is_bytes_field, utcnow
from .json_values import _json_reader, _stringify_dict_key

T = TypeVar("T")
SchemaType = TypeVar("SchemaType", bound="_ModelBase")


@dataclass
class _ModelBase:
    """`to_dict` / `from_dict`. The primary key, and the timestamps if any, are in the
    bases to inherit from: `IdModel`, `IntIdModel`, `TimestampedModel`,
    `TimestampedIntModel`."""

    def to_dict(self) -> dict:
        result = {}
        for f in fields(self):
            value = getattr(self, f.name)
            result[f.name] = self._serialize_value(value)
        return result

    @classmethod
    def from_dict(cls: type[SchemaType], data: dict) -> SchemaType:
        """The object `to_dict()` was made from, also after a trip through JSON.

        Each field is read back by its annotation. A `str` that happens to hold
        `"b64:..."` stays as it is; a value of another shape too.
        """
        type_hints, readers = _transport_readers(cls)
        converted: dict[str, Any] = {}
        for k, v in data.items():
            if (
                isinstance(v, str)
                and v.startswith(_B64_PREFIX)
                and _is_bytes_field(type_hints.get(k))
            ):
                converted[k] = base64.b64decode(v[len(_B64_PREFIX):])
            elif v is not None and (read := readers.get(k)) is not None:
                try:
                    converted[k] = read(v)
                except Exception:
                    converted[k] = v
            else:
                converted[k] = v
        # A field with init=False is in `to_dict()` too, and the constructor
        # refused it.
        after = {f.name: converted.pop(f.name) for f in fields(cls)
                 if not f.init and f.name in converted}
        obj = cls(**converted)
        for k, v in after.items():
            object.__setattr__(obj, k, v)
        return obj

    def _serialize_value(self, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, datetime):
            return value.isoformat()
        if isinstance(value, (date, time)):
            return value.isoformat()
        if isinstance(value, bytes):
            return _B64_PREFIX + base64.b64encode(value).decode("ascii")
        if isinstance(value, enum.Enum):
            return value.value
        if isinstance(value, uuid.UUID):
            return str(value)
        if isinstance(value, Decimal):
            # Lossless. Previous version coerced to float() — that silently
            # truncated precision for big-decimal payloads.
            return str(value)
        if isinstance(value, (list, tuple, set, frozenset)):
            return [self._serialize_value(v) for v in value]
        if isinstance(value, dict):
            return {_stringify_dict_key(k): self._serialize_value(v) for k, v in value.items()}
        if hasattr(value, "to_dict"):
            return value.to_dict()
        if is_dataclass(value):
            # Field by field: `asdict` left the dates of a nested dataclass
            # as dates, which json.dumps refuses.
            return {f.name: self._serialize_value(getattr(value, f.name)) for f in fields(value)}
        return value


def _transport_readers(cls: Any) -> tuple[dict[str, Any], dict[str, Callable[[Any], Any]]]:
    """(type hints, field -> reader) for `from_dict`, once per class. Kept on
    the class: a cache of them kept every class ever made alive."""
    if (known := cls.__dict__.get("_esuls_readers")) is None:
        hints = get_type_hints(cls)
        readers = {f.name: read for f in fields(cls)
                   if (read := _json_reader(hints.get(f.name))) is not None}
        cls._esuls_readers = known = hints, readers
    return known


@dataclass
class IdModel(_ModelBase):
    """String-id only — for cache/lookup tables that don't need timestamps."""
    id: str = field(default_factory=lambda: str(uuid.uuid4()), metadata={"primary_key": True})


@dataclass
class IntIdModel(_ModelBase):
    """Integer autoincrement PK. SQLite assigns the rowid on insert when
    `id` is None. Use for high-throughput tables where UUID4-as-string PK
    fragments the B-tree."""
    id: int | None = field(default=None, metadata={"primary_key": True})


@dataclass
class TimestampedModel(IdModel):
    """Text id, `created_at` and `updated_at`: the first is kept by an upsert, the
    second set at every write."""
    created_at: datetime = field(default_factory=utcnow)
    updated_at: datetime = field(default_factory=utcnow)


@dataclass
class TimestampedIntModel(IntIdModel):
    """Integer autoincrement id, `created_at` and `updated_at`. The integer key makes
    smaller indexes and faster joins than a UUID."""
    created_at: datetime = field(default_factory=utcnow)
    updated_at: datetime = field(default_factory=utcnow)


# Backward-compat alias — `BaseModel` was the old single class; everything
# that inherits from it keeps working because `TimestampedModel` has the
# same fields + methods. New code can prefer the explicit names.
BaseModel = TimestampedModel
