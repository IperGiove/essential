"""`AsyncDB`: `save`, `delete`, `update_fields` and the others.
"""
import asyncio
import contextlib
import functools
import sqlite3
import uuid
import warnings
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict
from time import monotonic
from typing import Any

import sqlalchemy.exc as sa_exc
from loguru import logger
from sqlalchemy import bindparam, delete, update
from sqlalchemy.dialects.sqlite import Insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection, Dialect
from sqlalchemy.sql.elements import ClauseElement

from .block import ConnLike, _is_connection, _raw_conn
from .common import _UNSET, utcnow
from .connections import _dbapi_of, _open_reader
from .errors import _in_transaction
from .locks import _refuse_to_wait_for_itself
from .models import SchemaType
from .moves import _Moves, _moves
from .reading import _Reading
from .statements import _PK_BIND, _FastStmt, _remember
from .threads import _INLINE_LIMIT, _YIELD_EVERY, _a_step, _yielded
from .values import _is_integer_type
from .writes import _NOT_NOW, _in_a_group, _try_inline_write


@contextlib.contextmanager
def _savepoint(conn: Connection) -> Iterator[None]:
    """All of what the block writes, or none of it, whatever becomes of the rest of
    the transaction."""
    conn.exec_driver_sql("SAVEPOINT esuls_batch")
    try:
        yield
    except BaseException:
        # Undone only if there is still a transaction: after a full disk SQLite
        # has rolled it all back, and a ROLLBACK TO would replace the disk's
        # error with one about the savepoint.
        if _in_transaction(_dbapi_of(conn)):
            conn.exec_driver_sql("ROLLBACK TO esuls_batch")
            conn.exec_driver_sql("RELEASE esuls_batch")
        raise
    conn.exec_driver_sql("RELEASE esuls_batch")


# What ends a write that may await nothing more: it is being closed, or a Ctrl-C has come.
# Caught by the write itself: `sys.exception()` gives those its caller is handling too, and
# there, as in the `finally` of a generator that is closed, a loop of writes gave no step.
_AT_ONCE = (GeneratorExit, KeyboardInterrupt, SystemExit)

# The `conn` of a write that gives no step.
_NO_STEP: Any = object()


async def _step_after(conn: Any) -> None:
    """The step the loop is due (`_step_if_due`) after a write, however it ended: a loop over
    rows that are all refused would hold it to the end, and no timeout could stop it."""
    if conn is _NO_STEP:
        return
    if _is_connection(conn):
        await _a_step()
    else:
        _yielded.t = monotonic()
        await asyncio.sleep(0)


class _Writing(_Reading[SchemaType]):
    """The writes of an `AsyncDB`."""

    def _resolve_conflict_target(
        self,
        on_conflict: str | tuple[str, ...] | list[str] | None,
    ) -> tuple[str, ...]:
        """`on_conflict` as a tuple of columns: the primary key if None; else a column that
        is unique, or the columns of one of `__unique_together__` or of the primary key, in
        any order. SQLite refuses any other, two columns each unique by itself too."""
        if on_conflict is None:
            if self._pk_target is None:
                self._pk_target = (self._pk_column().name,)
            return self._pk_target
        targets: tuple[str, ...] = (
            (on_conflict,) if isinstance(on_conflict, str) else tuple(on_conflict))
        if len(set(targets)) == len(targets) and frozenset(targets) in self._conflict_targets:
            return targets
        raise ValueError(
            f"on_conflict={on_conflict!r}: "
            f"{'composite target' if len(targets) > 1 else 'column'} not declared on "
            f"{self.schema_class.__name__} as unique, as the primary key or in "
            f"`__unique_together__`. "
            f"Available: {sorted(tuple(sorted(t)) for t in self._conflict_targets)}"
        )

    def _item_to_row(self, item: SchemaType, *, null_id: bool = False) -> dict:
        """The values of an upsert.

        Without an id: SQLite assigns an integer one, a text one is a new UUID.
        Only None counts as "without", not 0 or "". The timestamps are set if the
        schema has them.
        """
        data = asdict(item)
        if data.get("id") is None and "id" in data:
            id_col = self._table.c.get("id")
            if id_col is not None and not id_col.primary_key:
                pass                    # a field like another: None
            elif id_col is not None and _is_integer_type(id_col.type):
                # SQLite assigns it, for a NULL too. A batch keeps the NULL: executemany
                # binds every row with the columns of the first one.
                if not null_id:
                    data.pop("id")
            else:
                data["id"] = str(uuid.uuid4())
        if self._enum_columns:
            for name, coerce in self._enum_columns.items():
                if data.get(name) is not None:
                    data[name] = coerce(data[name])
        now = utcnow()
        if self._stamps_created and data.get("created_at") is None:
            data["created_at"] = now
        if self._stamps_updated:
            data["updated_at"] = now
        return data

    def _build_upsert(self, conflict_target: tuple[str, ...]) -> Insert:
        """`INSERT ... ON CONFLICT(...) DO UPDATE SET ...`.

        Not updated: `created_at`, and the primary key. On another conflict target
        (`on_conflict="email"`) the new item's id would replace the row's, which
        other rows refer to.
        """
        stmt = sqlite_insert(self._table)
        update_cols = {
            c.name: stmt.excluded[c.name]
            for c in self._table.columns
            if c.name != "created_at" and not c.primary_key
        }
        if not update_cols:
            # Nothing but the key (and created_at): the row stays as it is. DO UPDATE
            # wants something to set; DO NOTHING would say no row was written.
            key = next(iter(self._table.primary_key.columns))
            update_cols = {key.name: key}
        return stmt.on_conflict_do_update(
            index_elements=list(conflict_target),
            set_=update_cols,
        )

    def _moves(self) -> _Moves:
        if self._last_moves.stale:
            self._last_moves = self._on_hot(
                _open_reader(self._file),
                lambda dbapi: _moves(dbapi, self._file, self.table_name))
        return self._last_moves

    def _is_long_delete(self, record_id: Any, conn: ConnLike | None = None) -> bool:
        """Whether this row takes many others with it."""
        moves = self._moves()
        if not moves.deleting:
            return False
        if not moves.probes:
            return True
        stmt = self._fast_delete(self._dialect())

        def _probe(dbapi: sqlite3.Connection) -> bool:
            return moves.by_delete(dbapi, lambda: stmt.bind({_PK_BIND: record_id}))
        if conn is None:
            return self._on_hot(_open_reader(self._file), _probe)
        # On the block's own, which sees what it has written.
        return _probe(getattr(conn, "_dbapi", None) or _dbapi_of(_raw_conn(conn)))

    def _is_long_update(self, values: Iterable[str]) -> bool:
        """Whether changing these columns may change many rows of other tables."""
        columns = self._moves().columns
        if not columns:
            return False
        names = {v.lower() for v in values}
        # "": a foreign key that names no columns refers to the primary key.
        return bool(names & columns) or "" in columns and any(
            c.name.lower() in names for c in self._table.primary_key)

    async def _point_write(self, stmt: _FastStmt, params: tuple, long: bool = False) -> int:
        """Execute one point write and return its rowcount.

        At once if nobody in this loop writes or waits to (`_try_inline_write`). Otherwise,
        or if it is `long`, in a group: committed together with those that wait next to it
        (`_Group`).
        """
        lock = self._file.here().lock
        if lock.locked():
            _refuse_to_wait_for_itself(self._file, "a write")
        elif not (lock.waiting or long):
            result = _try_inline_write(lock, stmt, params)
            if result is not _NOT_NOW:
                return result
        return await _in_a_group(lock, stmt, params, long)

    def _dialect(self) -> Dialect:
        return (self._reader or _open_reader(self._file)).dialect

    def _fast_stmt(
        self, key: tuple[Any, ...], build: Callable[[], ClauseElement], dialect: Dialect,
        column_keys: list[str] | None = None,
    ) -> _FastStmt:
        """The compiled statement for `key`, compiling it on first use."""
        stmt = self._fast_cache.get(key)
        if stmt is None:
            compiled = build().compile(dialect=dialect, column_keys=column_keys)
            stmt = _remember(self._fast_cache, key, _FastStmt(compiled, dialect))
        return stmt

    def _fast_upsert(self, conflict_target: tuple, row: dict, dialect: Dialect) -> _FastStmt:
        # Keyed by the columns present: `id` is absent when SQLite assigns it.
        return self._fast_stmt(
            ("upsert", conflict_target, frozenset(row)),
            lambda: self._build_upsert(conflict_target), dialect, list(row),
        )

    def _fast_update(self, values: dict, dialect: Dialect) -> _FastStmt:
        return self._fast_stmt(
            ("update", frozenset(values)),
            lambda: update(self._table).where(self._pk_column() == bindparam(_PK_BIND)),
            dialect, list(values),
        )

    def _fast_delete(self, dialect: Dialect) -> _FastStmt:
        return self._fast_stmt(
            ("delete",),
            lambda: delete(self._table).where(self._pk_column() == bindparam(_PK_BIND)),
            dialect,
        )

    # ──────────────── public API ────────────────

    async def save(
        self,
        item: SchemaType,
        skip_errors: bool = False,
        *,
        on_conflict: str | tuple[str, ...] | list[str] | None = None,
        max_retries: int = 3,
        conn: ConnLike | None = None,
    ) -> bool:
        """Insert or update one item, atomically.

        `on_conflict`: the column, or the columns of a `__unique_together__`, that
        identify the row; the primary key by default. The upsert is one statement,
        so concurrent writers of the same key do not race.

        Returns once committed. The writes of an event loop are done in the order in which
        they are called. One that finds the writer busy waits, without blocking the event
        loop, and is committed in one transaction with those that wait next to it; one
        that breaks a constraint fails alone. After 30 s: "database is locked".

        An error is raised, with and without `conn=`. `skip_errors=True` logs those of the
        database and returns False, and so for an object of another class. The others are
        raised all the same: a mistake in the call (`ValueError`), `strict_schema`
        (`RuntimeError`). Without `conn=` so is any error of preparing the table, at its
        first use, also of the database.

        `conn=`: write inside the caller's `transaction()`, also that of another
        AsyncDB on the same file.

        `max_retries` is accepted for compatibility: the wait is bounded by time.
        """
        try:
            if not isinstance(item, self.schema_class):
                if skip_errors:
                    logger.warning(
                        f"save(): expected {self.schema_class.__name__}, "
                        f"got {type(item).__name__}; skipping"
                    )
                    return False
                raise TypeError(
                    f"Expected {self.schema_class.__name__}, "
                    f"got {type(item).__name__}"
                )

            # These can raise too: mistakes of the caller, which `skip_errors` does not hide.
            conflict_target = self._resolve_conflict_target(on_conflict)
            row = self._item_to_row(item)

            if conn is not None:
                # Inline path: caller owns the transaction. Schema-init must
                # also run on their conn so the DDL is atomic with the rest.
                try:
                    await self._ready_on(conn)
                    self._run_on(conn, functools.partial(
                        self._fast_upsert, conflict_target, row), row)
                    return True
                except (sa_exc.SQLAlchemyError, sqlite3.Error) as e:
                    if skip_errors:
                        logger.warning(
                            f"save(): DB error in caller's transaction (skipped): {e}"
                        )
                        return False
                    raise

            # Outside the try: a failed schema init or migration is not a write error for
            # `skip_errors` to swallow.
            await self._opened()
            try:
                stmt = self._fast_upsert(conflict_target, row, self._dialect())
                await self._point_write(stmt, stmt.bind(row))
                return True
            except (sa_exc.SQLAlchemyError, sqlite3.Error) as e:
                if skip_errors:
                    logger.warning(f"save(): DB error (skipped): {e}")
                    return False
                raise
        except _AT_ONCE:
            conn = _NO_STEP
            raise
        finally:
            if monotonic() - _yielded.t > _YIELD_EVERY:
                await _step_after(conn)

    async def save_batch(
        self,
        items: Iterable[SchemaType],
        *,
        on_conflict: str | tuple[str, ...] | list[str] | None = None,
        max_retries: int = 3,
        conn: ConnLike | None = None,
        **deprecated_kwargs: Any,
    ) -> int:
        """Save many items in one transaction: all of them, or none if one fails.
        `save_each` saves the good ones and skips the others.

        `on_conflict`, `conn`: as in `save()`. `skip_errors` is deprecated: True
        calls `save_each`.
        """
        try:
            if "skip_errors" in deprecated_kwargs:
                skip = bool(deprecated_kwargs.pop("skip_errors"))
                warnings.warn(
                    "save_batch(skip_errors=...) is deprecated. "
                    "Use save_each(...) for the per-item loop with skip-and-log, "
                    "or call save_batch(...) (now always fail-fast executemany).",
                    DeprecationWarning,
                    stacklevel=2,
                )
                if skip:
                    return await self.save_each(
                        items, on_conflict=on_conflict, max_retries=max_retries,
                        conn=conn,
                    )
                # skip_errors=False is the new default — fall through.
            if deprecated_kwargs:
                raise TypeError(
                    f"save_batch() got unexpected keyword arguments: "
                    f"{list(deprecated_kwargs)}"
                )

            # Read more than once, and while the caller may go on with its own list.
            items = list(items or ())
            if not items:
                return 0
            conflict_target = self._resolve_conflict_target(on_conflict)
            # Validate all item types up-front so we never partially commit
            # via the conn path before the type check fires.
            for item in items:
                if not isinstance(item, self.schema_class):
                    raise TypeError(
                        f"Expected {self.schema_class.__name__}, "
                        f"got {type(item).__name__}"
                    )

            await self._before_sql(conn)
            stmt = self._build_upsert(conflict_target)

            def _batch(c: Connection) -> int:
                # The rows made here too: in the thread, for a long batch.
                rows = [self._item_to_row(it, null_id=True) for it in items]
                # Failing on its 3rd row, it left the first two in the caller's
                # transaction, committed if the caller handled the error.
                with contextlib.nullcontext() if conn is None else _savepoint(c):
                    c.execute(stmt, rows)
                return len(rows)

            return await self._write(_batch, conn, max_retries=max_retries,
                                     long=conn is None or len(items) > _INLINE_LIMIT)
        except _AT_ONCE:
            conn = _NO_STEP
            raise
        finally:
            if monotonic() - _yielded.t > _YIELD_EVERY:
                await _step_after(conn)

    async def save_each(
        self,
        items: Iterable[SchemaType],
        *,
        on_conflict: str | tuple[str, ...] | list[str] | None = None,
        max_retries: int = 3,
        conn: ConnLike | None = None,
    ) -> int:
        """Save the items one by one in a single transaction, skipping those that fail,
        with a warning in the log. Returns how many were saved.

        For data that may hold bad rows; `save_batch` is faster, and raises.
        `on_conflict`, `conn`: as in `save()`.
        """
        try:
            items = list(items or ())       # as in `save_batch`
            if not items:
                return 0
            conflict_target = self._resolve_conflict_target(on_conflict)
            await self._before_sql(conn)

            def _loop(c: Connection) -> int:
                saved = 0
                for item in items:
                    try:
                        if not isinstance(item, self.schema_class):
                            logger.warning(
                                f"save_each skipped non-{self.schema_class.__name__} "
                                f"item ({type(item).__name__})"
                            )
                            continue
                        row = self._item_to_row(item)
                        stmt = self._build_upsert(conflict_target).values(**row)
                        c.execute(stmt)
                        saved += 1
                    except Exception as e:
                        # Not a bad item: SQLite ended the whole transaction (a full disk),
                        # and the items saved so far went with it.
                        if not _in_transaction(_dbapi_of(c)):
                            raise
                        logger.warning(f"save_each skipped item: {e}")
                        continue
                return saved

            return await self._write(_loop, conn, max_retries=max_retries,
                                     long=conn is None or len(items) > 10)
        except _AT_ONCE:
            conn = _NO_STEP
            raise
        finally:
            if monotonic() - _yielded.t > _YIELD_EVERY:
                await _step_after(conn)

    async def delete(
        self,
        record_id: str | int,
        *,
        max_retries: int = 3,
        conn: ConnLike | None = None,
    ) -> bool:
        """Delete by id. `conn=` runs inline (see `save()` for semantics).

        A point write: it runs at once or joins the group commit, exactly like
        `save()`.
        """
        try:
            if conn is not None:
                await self._ready_on(conn, turn=not self._last_moves.deleting)
                run = functools.partial(
                    self._run_on, conn, self._fast_delete, {_PK_BIND: record_id})
                if self._last_moves.deleting:
                    return await self._on_conn(
                        conn, lambda: (run, self._is_long_delete(record_id, conn))) > 0
                return run() > 0

            await self._opened()
            stmt = self._fast_delete(self._dialect())
            return (await self._point_write(
                stmt, stmt.bind({_PK_BIND: record_id}),
                self._last_moves.deleting and self._is_long_delete(record_id))) > 0
        except _AT_ONCE:
            conn = _NO_STEP
            raise
        finally:
            if monotonic() - _yielded.t > _YIELD_EVERY:
                await _step_after(conn)

    async def delete_many(
        self,
        *,
        max_retries: int = _UNSET,
        conn: ConnLike | None = _UNSET,
        **filters: Any,
    ) -> int:
        """Delete every row matching `**filters`. `conn=` runs inline.

        A column named `max_retries` or `conn` is a filter like any other:
        see `_READ_KEYWORDS`."""
        try:
            conn = self._columns_first(filters, max_retries, conn)
            max_retries = 3 if max_retries is _UNSET else max_retries
            if not filters:
                raise ValueError(
                    "delete_many() requires at least one filter to prevent "
                    "accidental full table delete"
                )
            await self._before_sql(conn)
            stmt = delete(self._table).where(*self._build_filter_clause(filters))
            # As for a read: a filter the schema cannot bound may scan the table.
            return await self._write(
                lambda c: c.execute(stmt).rowcount, conn, max_retries=max_retries,
                long=not self._bounded(filters, None) or self._moves().deleting)
        except _AT_ONCE:
            conn = _NO_STEP
            raise
        finally:
            if monotonic() - _yielded.t > _YIELD_EVERY:
                await _step_after(conn)

    async def update_fields(
        self,
        record_id: str | int,
        /,
        *,
        max_retries: int = _UNSET,
        conn: ConnLike | None = _UNSET,
        **values: Any,
    ) -> bool:
        """Update these fields of a row, by id. Concurrency and `conn=` as in `save()`.

        A column named `max_retries` or `conn` is updated like any other: see
        `_READ_KEYWORDS`.
        """
        try:
            conn = self._columns_first(values, max_retries, conn)
            if not values:
                return False
            for k in values:
                self._validate_column(k)
            # Only auto-set updated_at if the schema actually declares it
            # (an IdModel-only schema has no timestamp columns).
            if self._stamps_updated:
                values["updated_at"] = utcnow()
            for v in values.values():
                if isinstance(v, ClauseElement):
                    # An SQL expression, `n=db.col("n") + 1`, has no value to bind for the
                    # compiled statement: `update_many` builds one, for this row.
                    key: dict[str, Any] = {self._pk_column().name: record_id}
                    if conn is not None:        # None is a filter, if a column has the name
                        key["conn"] = conn
                    conn = _NO_STEP     # it has given it: see `_a_step` for why not twice
                    return (await self.update_many(values, **key)) > 0
            self._check_enums(values)
            params = {**values, _PK_BIND: record_id}

            if conn is not None:
                await self._ready_on(conn, turn=not self._last_moves.columns)
                run = functools.partial(
                    self._run_on, conn, functools.partial(self._fast_update, values), params)
                if self._last_moves.columns:
                    return await self._on_conn(
                        conn, lambda: (run, self._is_long_update(values))) > 0
                return run() > 0

            await self._opened()
            stmt = self._fast_update(values, self._dialect())
            return (await self._point_write(
                stmt, stmt.bind(params),
                bool(self._last_moves.columns) and self._is_long_update(values))) > 0
        except _AT_ONCE:
            conn = _NO_STEP
            raise
        finally:
            if monotonic() - _yielded.t > _YIELD_EVERY:
                await _step_after(conn)

    async def update_many(
        self,
        values: dict[str, Any],
        /,
        *,
        max_retries: int = _UNSET,
        conn: ConnLike | None = _UNSET,
        **filters: Any,
    ) -> int:
        """Set `values` on every row that matches `**filters` (as in `find()`), and
        return how many. `updated_at` is set too, unless given.

        Without filters it raises `ValueError`: to update every row, use raw SQL in a
        `transaction()`. `conn=` as in `save()`.
        """
        try:
            conn = self._columns_first(filters, max_retries, conn)
            max_retries = 3 if max_retries is _UNSET else max_retries
            if not values:
                return 0
            if not filters:
                raise ValueError(
                    "update_many() requires at least one filter to prevent "
                    "an accidental update-every-row. Use transaction() + text() "
                    "if you really mean it."
                )
            for k in values:
                self._validate_column(k)
            values = dict(values)
            self._check_enums(values)
            if self._stamps_updated:
                values.setdefault("updated_at", utcnow())

            await self._before_sql(conn)
            stmt = update(self._table).where(*self._build_filter_clause(filters)).values(**values)
            # As for a read: a filter the schema cannot bound may scan the table.
            return await self._write(
                lambda c: c.execute(stmt).rowcount, conn, max_retries=max_retries,
                long=not self._bounded(filters, None) or self._is_long_update(values))
        except _AT_ONCE:
            conn = _NO_STEP
            raise
        finally:
            if monotonic() - _yielded.t > _YIELD_EVERY:
                await _step_after(conn)
