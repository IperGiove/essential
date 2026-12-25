"""Statements compiled once per shape, and run on the sqlite3 connection itself.
"""
import sqlite3
from collections.abc import Callable
from typing import Any

from sqlalchemy import Select
from sqlalchemy.engine import Compiled, Dialect
from sqlalchemy.sql.compiler import SQLCompiler

from .errors import _wrap_db_error

# Bind name for the primary key in point UPDATE / DELETE. Starts with a digit,
# so no column can share it (identifiers must start with a letter or `_`):
# in an UPDATE the SET binds are named after the columns.
_PK_BIND = "0pk"


class _FastStmt:
    """A write statement compiled ONCE, executed with positional parameters.

    The SQL is SQLAlchemy's own compilation of the statement the slow path
    built, and each value goes through the same bind processor SQLAlchemy would
    apply (`TypeDecorator.process_bind_param` and the dialect's own), so the
    bytes stored are identical; only the per-call rebuilding is gone.
    """
    __slots__ = ("sql", "keys", "processors", "dialect", "_plain")

    def __init__(self, compiled: Compiled, dialect: Dialect) -> None:
        if not isinstance(compiled, SQLCompiler) or compiled.positiontup is None:
            # Never on SQLite, whose parameters are question marks.
            raise RuntimeError("the fast write path needs a positional dialect")
        self.sql: str = compiled.string
        self.keys: tuple[str, ...] = tuple(compiled.positiontup)
        self.processors = tuple(
            compiled.binds[k].type.dialect_impl(dialect).bind_processor(dialect)
            for k in self.keys
        )
        self.dialect = dialect
        # Nothing to convert: the values as they are, in order.
        self._plain = all(p is None for p in self.processors)

    def bind(self, values: dict[str, Any]) -> tuple:
        """The positional parameters for `values`, converted for sqlite3.

        A value its type rejects raises `StatementError`, as it did when
        SQLAlchemy converted it during execute.
        """
        try:
            if self._plain:
                return tuple([values[k] for k in self.keys])
            return tuple([
                values[k] if proc is None else proc(values[k])
                for k, proc in zip(self.keys, self.processors)
            ])
        except Exception as e:
            raise _wrap_db_error(e, self.sql, values, self.dialect) from e


class _FastRead:
    """A SELECT compiled ONCE, run on the raw sqlite3 connection.

    The parameters go through `_FastStmt`, so they are bound exactly as
    SQLAlchemy binds them; each column of each row goes through the result
    processor SQLAlchemy would apply (`TypeDecorator.process_result_value` and
    the dialect's own), so the values are the ones it returned. What is gone is
    the per-call work around the query: building the statement, deriving its
    cache key, the execution context, the BEGIN and ROLLBACK the shared read
    connection paid for every read — measured, 37 of the 44 µs of a
    `get_by_id`, for 7 µs of SQLite.
    """
    __slots__ = ("query", "fixed", "processors")

    def __init__(self, stmt: Select[Any], dialect: Dialect) -> None:
        compiled = stmt.compile(dialect=dialect)
        self.query = _FastStmt(compiled, dialect)
        # Parameters with a value of their own: SQLite's compiler writes
        # `OFFSET 0` as `OFFSET ?` when there is no offset.
        self.fixed: dict[str, Any] = {
            k: b.effective_value for k, b in compiled.binds.items() if not b.required
        }
        self.processors = tuple(
            (i, proc)
            for i, c in enumerate(stmt.selected_columns)
            if (proc := c.type.dialect_impl(dialect).result_processor(dialect, None))
            is not None
        )

    def rows[T](
        self, dbapi: sqlite3.Connection, values: dict[str, Any], make: Callable[..., T],
    ) -> list[T]:
        """The rows for `values`, each as `make(*row)`.

        With the connection in autocommit, the SELECT runs in a read
        transaction of its own that ends when `fetchall` has consumed it: no
        snapshot outlives the call, and none is left to roll back.
        """
        params = self.query.bind({**self.fixed, **values} if self.fixed else values)
        try:
            raw = dbapi.execute(self.query.sql, params).fetchall()
        except sqlite3.Error as e:
            raise _wrap_db_error(e, self.query.sql, params, self.query.dialect) from e
        processors = self.processors
        if not processors:
            return [make(*r) for r in raw]
        out = []
        for r in raw:
            r = list(r)
            for i, proc in processors:
                r[i] = proc(r[i])
            out.append(make(*r))
        return out


def _remember[K, V](known: dict[K, V], key: K, value: V) -> V:
    """`value`, kept in `known`. The shapes of an application's statements are few;
    one that makes them without end starts over every 256."""
    if len(known) >= 256:
        known.clear()
    known[key] = value
    return value
