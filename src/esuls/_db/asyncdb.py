"""`AsyncDB`, what programs use.
"""
from .models import SchemaType
from .writing import _Writing


class AsyncDB(_Writing[SchemaType]):
    """Async SQLite layer with dataclass schemas, built on SQLAlchemy Core.

    One instance may be used from several event loops, one `asyncio.run()` after
    another or in threads.
    """
