"""SQLite's errors: which ones are transient, which mean a dead connection, and how
they become SQLAlchemy's.
"""
import sqlite3
from typing import Any, cast

import sqlalchemy.exc as sa_exc
from sqlalchemy.engine import Dialect

# ─── retry classification ────────────────────────────────────────────────

_RETRYABLE_SQLITE_CODES = frozenset({sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED})


def _is_sqlite_busy(exc: BaseException) -> bool:
    """True if `exc` is a transient SQLite contention error worth retrying.

    SQLA wraps `sqlite3.OperationalError` in `sa_exc.OperationalError` with
    the original DBAPI exception under `.orig`. We inspect both layers.
    """
    inner = getattr(exc, "orig", None) or exc
    code = getattr(inner, "sqlite_errorcode", None)
    if code in _RETRYABLE_SQLITE_CODES:
        return True
    # Its own text: SQLAlchemy's has the SQL and the values as well, and a
    # value saying "database is locked" ran a failed batch three times.
    msg = str(inner).lower()
    return "database is locked" in msg or "database is busy" in msg


_STALE_CONNECTION_TYPES: tuple[type, ...] = (
    sa_exc.ResourceClosedError,
    sa_exc.DisconnectionError,
    sa_exc.InvalidRequestError,
)


def _is_stale_connection(exc: BaseException) -> bool:
    """True if `exc` indicates the pooled connection is dead.

    Prefers SQLA's typed exceptions (`ResourceClosedError`,
    `DisconnectionError`, `InvalidRequestError`); falls back to string
    match on the wrapped DBAPI error for cases that don't surface a
    typed SQLA exception (e.g. raw aiosqlite errors leaking through).
    """
    if isinstance(exc, _STALE_CONNECTION_TYPES):
        return True
    inner = getattr(exc, "orig", None) or exc
    if isinstance(inner, sqlite3.Error) and not isinstance(inner, sqlite3.ProgrammingError):
        return False                    # "UNIQUE constraint failed: t.closed_at"
    msg = str(inner).lower()
    return "closed" in msg or "no active connection" in msg


def _db_closed(exc: BaseException) -> bool:
    """A DATABASE error saying a connection was closed under us.

    `_is_stale_connection` alone matches any exception whose text says
    "closed": a `ValueError("market closed")` raised by the caller's own code
    inside `transaction()` used to throw away the file's engines under every
    other task, and a durable commit running meanwhile skipped its fsync. A
    transaction SQLite rolled back by itself is not a closed connection either.
    """
    return (
        isinstance(exc, (sa_exc.SQLAlchemyError, sqlite3.Error))
        and _LOST not in str(exc)
        and _is_stale_connection(exc)
    )


_LOST = "this transaction was rolled back after an earlier error"


def _in_transaction(dbapi: sqlite3.Connection) -> bool:
    try:
        return dbapi.in_transaction
    except sqlite3.Error:               # closed under us
        return False


def _wrap_db_error(
    exc: Exception, statement: str | None, params: Any, dialect: Dialect | None,
) -> Exception:
    """The exception SQLAlchemy would have raised for `exc` on `statement`.

    The point-write path talks to sqlite3 directly, and callers catch
    `sqlalchemy.exc.IntegrityError`, `OperationalError`, `StatementError`…
    — the tests do too. `DBAPIError.instance` is the factory SQLAlchemy uses
    itself: a sqlite3 error becomes its typed counterpart with `.orig` set, any
    other exception (a type processor rejecting a value) a `StatementError`.
    """
    if isinstance(exc, sa_exc.SQLAlchemyError):
        return exc
    # Without `connection_invalidated`, an Exception for an Exception.
    return cast(Exception, sa_exc.DBAPIError.instance(
        statement, params, exc, sqlite3.Error, dialect=dialect,
    ))


def _io_error(e: BaseException) -> bool:
    """SQLITE_IOERR, any of its extended codes."""
    return isinstance(e, sqlite3.Error) and (getattr(e, "sqlite_errorcode", 0) & 0xFF) == 10
