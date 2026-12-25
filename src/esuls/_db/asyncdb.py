"""`AsyncDB`, what programs use.
"""
from .models import SchemaType
from .writing import _Writing


class AsyncDB(_Writing[SchemaType]):
    """Async SQLite layer with dataclass schemas, built on SQLAlchemy Core.

    Locks and engines are scoped to the running event loop via the
    per-loop registry — the same AsyncDB instance can be used across
    multiple `asyncio.run()` calls without `bound to a different event
    loop` crashes.
    """
