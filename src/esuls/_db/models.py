"""The base classes of a table's dataclass.
"""
import base64
import enum
import uuid
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any, Dict, Optional, Type, TypeVar, get_type_hints

from .common import _B64_PREFIX, _is_bytes_field, utcnow
from .json_values import _json_reader, _stringify_dict_key


T = TypeVar("T")
SchemaType = TypeVar("SchemaType", bound="_ModelBase")


@dataclass
class _ModelBase:
    """Shared `to_dict` / `from_dict` (transport-level JSON encoding).

    No fields of its own. Concrete bases — `IdModel`, `IntIdModel`,
    `TimestampedModel` — add primary-key and (optionally) timestamp
    fields. Compose by inheritance: `class MyRow(TimestampedModel)`
    for the legacy default, `class MyRow(IdModel)` for "id only, no
    timestamps", `class MyRow(IntIdModel)` for autoincrement int PK.
    """

    def to_dict(self) -> dict:
        result = {}
        for f in fields(self):
            value = getattr(self, f.name)
            result[f.name] = self._serialize_value(value)
        return result

    @classmethod
    def from_dict(cls: Type[SchemaType], data: dict) -> SchemaType:
        """The object `to_dict()` was made from, also after a trip through JSON.

        Each field is read back by its annotation, as a JSON column is: dates,
        times, Decimals, UUIDs, enums, nested dataclasses, dict keys. Only
        bytes were, and `from_dict(json.loads(json.dumps(x.to_dict())))` gave
        strings where `x` had dates (found re-running the audit on 0.27.0).
        A `str` field that happens to hold the literal text `"b64:..."` is
        preserved as-is; a value of another shape is kept as it came.
        """
        type_hints, readers = _transport_readers(cls)
        converted: Dict[str, Any] = {}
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
        # refused it (the audit of 0.30.0).
        after = {f.name: converted.pop(f.name) for f in fields(cls)
                 if not f.init and f.name in converted}
        obj = cls(**converted)
        for k, v in after.items():
            object.__setattr__(obj, k, v)
        return obj

    def _serialize_value(self, value):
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


def _transport_readers(cls) -> tuple:
    """(type hints, field -> reader) for `from_dict`, once per class. Kept on
    the class: a cache of them kept every class ever made alive (the audit of
    0.30.0)."""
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
    id: Optional[int] = field(default=None, metadata={"primary_key": True})


@dataclass
class TimestampedModel(IdModel):
    """String id + `created_at` / `updated_at` (the legacy default).

    `created_at` is preserved across upserts (excluded from the SET
    clause of ON CONFLICT DO UPDATE). `updated_at` is overwritten on
    every save / update_fields.
    """
    created_at: datetime = field(default_factory=utcnow)
    updated_at: datetime = field(default_factory=utcnow)


@dataclass
class TimestampedIntModel(IntIdModel):
    """Integer autoincrement PK + `created_at` / `updated_at`.

    The high-throughput counterpart to `TimestampedModel`. Use when you
    want the perf characteristics of an INTEGER PRIMARY KEY (no UUID
    string fragmentation, smaller indexes, faster joins) but also need
    the auto-managed timestamp columns.
    """
    created_at: datetime = field(default_factory=utcnow)
    updated_at: datetime = field(default_factory=utcnow)


# Backward-compat alias — `BaseModel` was the old single class; everything
# that inherits from it keeps working because `TimestampedModel` has the
# same fields + methods. New code can prefer the explicit names.
BaseModel = TimestampedModel
