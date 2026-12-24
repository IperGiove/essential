"""`AsyncDB`: `save`, `delete`, `update_fields` and the others.
"""
import asyncio
import functools
import sqlite3
import uuid
import warnings
from dataclasses import asdict
from typing import Any, Dict, List, Optional, TYPE_CHECKING, Tuple, Union

from loguru import logger
from sqlalchemy import bindparam, delete, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection
from sqlalchemy.sql.elements import ClauseElement
import sqlalchemy.exc as sa_exc

from .common import _UNSET, utcnow
from .errors import _in_transaction
from .state import _db_loop_state
from .values import _INLINE_LIMIT, _is_integer_type
from .connections import _WRITE_LOCK_TIMEOUT, _get_engines
from .fsync import _started
from .locks import _refuse_to_wait_for_itself
from .block import _raw_conn
from .moves import _Moves, _moves
from .writes import (
    _FastStmt, _NOT_NOW, _PK_BIND, _WriteQueue, _drain_writes, _try_inline_write,
)
from .models import SchemaType

if TYPE_CHECKING:
    from .block import ConnLike


class _Writing:
    """The writes of an `AsyncDB`."""

    def _resolve_conflict_target(
        self,
        on_conflict: Optional[Union[str, Tuple[str, ...], List[str]]],
    ) -> tuple[str, ...]:
        """Validate and normalise `on_conflict` to a tuple of column names.

        Three accepted shapes:
          1. `None` → defaults to the primary key (`"id"`).
          2. A single column name (str) → must be declared
             `primary_key=True` or `unique=True`.
          3. A tuple/list of column names → either every column is
             individually unique/PK (rare but legal), OR the set of
             column names matches a declared `__unique_together__` entry
             (order-insensitive).
        """
        if on_conflict is None:
            target = self._pk_target
            if target is None:
                target = self._pk_target = (self._pk_column().name,)
            return target
        if isinstance(on_conflict, str):
            targets = (on_conflict,)
        else:
            targets = tuple(on_conflict)

        # Composite target: prefer matching a declared __unique_together__
        # (order-insensitive via frozenset). Otherwise fall back to "every
        # column is individually unique" — rare but harmless.
        if len(targets) > 1:
            if frozenset(targets) in self._composite_conflict_targets:
                return targets
            unknown = [c for c in targets if c not in self._conflict_targets]
            if unknown:
                composites = sorted(
                    tuple(sorted(s)) for s in self._composite_conflict_targets
                )
                raise ValueError(
                    f"on_conflict={on_conflict!r}: composite target not "
                    f"declared on {self.schema_class.__name__}. Add "
                    f"`__unique_together__ = [{tuple(targets)!r}]` to the schema, "
                    f"or use columns that are individually primary_key=True / "
                    f"unique=True. Available composite targets: {composites}. "
                    f"Individually-eligible columns: {sorted(self._conflict_targets)}."
                )
            return targets

        # Single target: must be individually unique/PK.
        unknown = [c for c in targets if c not in self._conflict_targets]
        if unknown:
            raise ValueError(
                f"on_conflict={on_conflict!r}: column(s) {unknown} are not "
                f"declared primary_key=True or unique=True on "
                f"{self.schema_class.__name__}. "
                f"Available conflict targets: {sorted(self._conflict_targets)}"
            )
        return targets

    def _item_to_row(self, item: SchemaType, *, null_id: bool = False) -> dict:
        """Build the SQLA values dict for an upsert.

        - `id` semantics depend on the PK column type:
            * Integer PK + id=None → pop the key so SQLite assigns rowid
              (autoincrement). Falsy non-None values (e.g. 0) are preserved.
            * String PK + id=None → auto-generate a UUID. Falsy non-None
              values (e.g. "") are preserved.
        - `created_at` / `updated_at` are only injected if the schema
          declares them (composition: IdModel has no timestamps,
          TimestampedModel does).
        - All other fields pass through unchanged — TypeDecorators handle
          the actual roundtripping.
        """
        data = asdict(item)
        if data.get("id") is None and "id" in data:
            id_col = self._table.c.get("id")
            if id_col is not None and not id_col.primary_key:
                pass                    # a field like another: None
            elif id_col is not None and _is_integer_type(id_col.type):
                # Let SQLite assign rowid: a NULL does it as well as no value.
                # A batch keeps the NULL: executemany binds every row with
                # the columns of the first, and a new row first made the ids
                # of the next ones vanish — existing rows saved again as new
                # copies (the 0.23.1 audit, B2).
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

    def _build_upsert(self, conflict_target: tuple[str, ...]):
        """Build the `INSERT ... ON CONFLICT(...) DO UPDATE SET ...` statement.

        `created_at` is excluded from the UPDATE branch so the original
        row's creation timestamp survives upserts, and so is the primary key:
        on another conflict target (`on_conflict="email"`) the new item's id
        replaced the row's, leaving behind whatever referred to it, and an
        integer id moved on at every upsert (the 0.23.1 audit, B1). On the
        primary key itself the two are equal anyway.
        """
        stmt = sqlite_insert(self._table)
        update_cols = {
            c.name: stmt.excluded[c.name]
            for c in self._table.columns
            if c.name != "created_at" and not c.primary_key
        }
        if not update_cols:
            # Nothing but the key (and created_at): the row stays as it is.
            # DO UPDATE wants something to set, and every save failed (the
            # audit of 0.30.0); DO NOTHING would say no row was written.
            key = next(iter(self._table.primary_key.columns))
            update_cols = {key.name: key}
        return stmt.on_conflict_do_update(
            index_elements=list(conflict_target),
            set_=update_cols,
        )

    def _moves(self) -> _Moves:
        if self._last_moves.stale:
            self._last_moves = _moves(self._shared_read_dbapi(_get_engines(self.db_path)[1]),
                                      self._path_str, self.table_name)
        return self._last_moves

    def _is_long_delete(self, record_id, conn: "Optional[ConnLike]" = None) -> bool:
        """Whether this row takes many others with it."""
        moves = self._moves()
        if not moves.deleting:
            return False
        if not moves.probes:
            return True
        if conn is None:
            dbapi = self._shared_read_dbapi(_get_engines(self.db_path)[1])
        else:                           # which sees what the block has written
            dbapi = getattr(conn, "_dbapi", None) or _raw_conn(conn).connection.dbapi_connection
        stmt = self._fast_delete(self._writer_dialect())
        return moves.by_delete(dbapi, lambda: stmt.bind({_PK_BIND: record_id}))

    def _is_long_update(self, values) -> bool:
        """Whether changing these columns may change many rows of other tables."""
        columns = self._moves().columns
        if not columns:
            return False
        names = {v.lower() for v in values}
        return bool(names & columns) or "" in columns and self._pk_column().name.lower() in names

    async def _point_write(self, stmt: _FastStmt, params: tuple, long: bool = False) -> int:
        """Execute one point write and return its rowcount.

        With the writer free it runs at once, inline (`_try_inline_write`).
        Otherwise — another process holds the file, a transaction or batch
        holds the lock, a group is being committed, or the COMMIT is durable —
        it joins the file's queue, and the queue commits it together with
        whatever else arrived meanwhile (`_drain_writes`). So does a `long`
        one, whose group runs in the writer thread.
        """
        state = _db_loop_state()
        key = self._path_str
        lock = self._write_lock_in(state)
        queue = state["queues"].get(key)
        if queue is None:
            queue = state["queues"][key] = _WriteQueue()
            lock.pending = queue.pending
        if queue.task is None and not queue.pending and not lock.locked() and not long:
            result = _try_inline_write(self.db_path, lock, stmt, params)
            if result is not _NOT_NOW:
                return result
        elif lock.locked():
            _refuse_to_wait_for_itself(state, key, "a write")
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        queue.pending.append((stmt, params, fut, loop.time() + _WRITE_LOCK_TIMEOUT, long))
        if queue.task is None or queue.task.done():
            queue.task = _started(loop, _drain_writes(queue, self.db_path, lock))
        return await fut

    def _writer_dialect(self):
        return (self._engines or _get_engines(self.db_path))[0].dialect

    def _fast_stmt(self, key: tuple, build, dialect, column_keys=None) -> _FastStmt:
        """The compiled statement for `key`, compiling it on first use."""
        stmt = self._fast_cache.get(key)
        if stmt is None:
            compiled = build().compile(dialect=dialect, column_keys=column_keys)
            stmt = _FastStmt(compiled, dialect)
            if len(self._fast_cache) >= 256:     # shapes are few; never unbounded
                self._fast_cache.clear()
            self._fast_cache[key] = stmt
        return stmt

    def _fast_upsert(self, conflict_target: tuple, row: dict, dialect) -> _FastStmt:
        # Keyed by the columns present: `id` is absent when SQLite assigns it.
        return self._fast_stmt(
            ("upsert", conflict_target, frozenset(row)),
            lambda: self._build_upsert(conflict_target), dialect, list(row),
        )

    def _fast_update(self, values: dict, dialect) -> _FastStmt:
        return self._fast_stmt(
            ("update", frozenset(values)),
            lambda: update(self._table).where(self._pk_column() == bindparam(_PK_BIND)),
            dialect, list(values),
        )

    def _fast_delete(self, dialect) -> _FastStmt:
        return self._fast_stmt(
            ("delete",),
            lambda: delete(self._table).where(self._pk_column() == bindparam(_PK_BIND)),
            dialect,
        )

    # ──────────────── public API ────────────────

    async def save(
        self,
        item: SchemaType,
        skip_errors: Optional[bool] = None,
        *,
        on_conflict: Optional[Union[str, Tuple[str, ...], List[str]]] = None,
        max_retries: int = 3,
        conn: Optional["ConnLike"] = None,
    ) -> bool:
        """Atomically insert or upsert one item.

        With `on_conflict=None` (default), the upsert is by primary key
        (`id`), so retrying a save is idempotent. Pass a natural-key column
        (e.g. `on_conflict="external_id"`) — or a composite tuple declared
        in `__unique_together__` — to make the upsert race-free against
        concurrent writers identifying rows by that key.

        Concurrency. With the writer free the write runs at once. When it is
        busy — another process holds the file, a `transaction()` or batch holds
        the lock — the write queues, and everything queued for the file in the
        meantime is committed as ONE transaction, each write inside its own
        SAVEPOINT: a constraint violation fails that write alone, a failed
        COMMIT fails the group. The call returns only after the COMMIT. The
        wait for another process's lock happens on the event loop and gives
        up after 30 s ("database is locked").

        `max_retries` is kept for compatibility: the lock wait above is
        bounded by time, not by attempts, and a stale connection is
        reopened by the queue itself.

        `skip_errors=True` (the default without `conn=`) only swallows
        **DB-level** errors (SQLAlchemy / sqlite3). Programming errors —
        `TypeError` (wrong item type), `ValueError` (bad `on_conflict`, a
        value its Enum does not have), `AttributeError`, etc. — always
        propagate so bugs in the caller don't hide as "save failed". Set
        `skip_errors=False` to surface DB errors too.

        With `conn=` the default is `skip_errors=False`: the error leaves the
        block and the transaction rolls back. Swallowing it, as before, let
        the rest of the block commit without this write, which is exactly what
        a transaction is there to prevent (the 0.23.1 audit, B4). Pass
        `skip_errors=True` to keep going without it.

        `conn` lets the caller inject their own open connection
        (typically from `async with another_db.transaction(): ...`) so
        multiple AsyncDBs sharing a single SQLite file can write inside
        one atomic transaction. When `conn` is passed:
          - the write lock is NOT acquired (caller's `transaction()` already
            holds the only writer connection via StaticPool);
          - `writer.begin()` is NOT entered (caller owns the transaction);
          - `max_retries` is IGNORED (a transient failure mid-transaction
            requires the caller to retry the whole transaction, not just
            this statement).
        Both AsyncDBs must point at the same .db file for the cross-table
        atomicity to actually hold — esuls does not promise atomicity
        across separate SQLite files (impossible).
        """
        if skip_errors is None:
            skip_errors = conn is None
        # Type check first — wrong type is a programming error path. When
        # skip_errors=True we degrade to a warning + False; otherwise raise.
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

        # The next three calls can raise (`_resolve_conflict_target` →
        # ValueError on bad on_conflict; `_item_to_row` / `_build_upsert`
        # could fail on a malformed schema). These are setup-time
        # programming errors — let them propagate rather than be silently
        # swallowed by skip_errors.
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

        # Outside the try, as before: a failing schema init or migration is not
        # a write error for `skip_errors` to swallow.
        await self._ensure_engines()
        try:
            stmt = self._fast_upsert(conflict_target, row, self._writer_dialect())
            await self._point_write(stmt, stmt.bind(row))
            return True
        except (sa_exc.SQLAlchemyError, sqlite3.Error) as e:
            if skip_errors:
                logger.warning(f"save(): DB error (skipped): {e}")
                return False
            raise

    async def save_batch(
        self,
        items: List[SchemaType],
        *,
        on_conflict: Optional[Union[str, Tuple[str, ...], List[str]]] = None,
        max_retries: int = 3,
        conn: Optional["ConnLike"] = None,
        **deprecated_kwargs,
    ) -> int:
        """Save many items atomically via `executemany` — fail-fast.

        All rows go in a single round-trip to SQLite. Any per-row error
        (type mismatch, constraint violation, …) rolls back the whole
        batch. This is the path you want for scrapers / pipelines that
        do many inserts and need to notice failures immediately.

        For best-effort per-item saves (log + skip on error), use
        `save_each(...)` instead.

        `conn` (optional) lets the caller run this inside their own open
        transaction — see `save()` for the semantics and caveats.

        ``skip_errors`` kwarg (deprecated): the old `save_batch` accepted
        ``skip_errors`` to choose between two paths. The fast path is now
        the default and the per-item loop has moved to `save_each`.
        Passing ``skip_errors=True`` emits a `DeprecationWarning` and
        forwards to `save_each`; ``skip_errors=False`` emits a warning
        and runs the new default path.
        """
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

        if conn is not None:
            await self._ready_on(conn)
            stmt = self._build_upsert(conflict_target)
            # In a SAVEPOINT: failing on its 3rd row, the batch left the first
            # two in the transaction, committed if the caller handled the
            # error (the 0.23.1 audit, C7).
            raw = _raw_conn(conn)
            dbapi = raw.connection.dbapi_connection

            def _batch() -> int:
                # The rows made here too, in the thread for a long batch.
                rows = [self._item_to_row(it, null_id=True) for it in items]
                raw.exec_driver_sql("SAVEPOINT esuls_batch")
                try:
                    raw.execute(stmt, rows)
                except BaseException:
                    # Undone only if there is still a transaction: after a full
                    # disk SQLite has rolled it all back, and a ROLLBACK TO would
                    # replace the disk's error with one about the savepoint.
                    if _in_transaction(dbapi):
                        raw.exec_driver_sql("ROLLBACK TO esuls_batch")
                        raw.exec_driver_sql("RELEASE esuls_batch")
                    raise
                raw.exec_driver_sql("RELEASE esuls_batch")
                return len(rows)
            return await self._on_conn(conn, _batch, len(items) > _INLINE_LIMIT)

        await self._ensure_engines()

        def _do(own_conn) -> int:
            rows = [self._item_to_row(it, null_id=True) for it in items]
            stmt = self._build_upsert(conflict_target)
            own_conn.execute(stmt, rows)
            return len(rows)

        return await self._locked_write(_do, max_retries=max_retries, in_thread=True)

    async def save_each(
        self,
        items: List[SchemaType],
        *,
        on_conflict: Optional[Union[str, Tuple[str, ...], List[str]]] = None,
        max_retries: int = 3,
        conn: Optional["ConnLike"] = None,
    ) -> int:
        """Save items one-by-one inside a single transaction, skipping rotten ones.

        Each row gets its own `execute()` (N round-trips to the aiosqlite
        worker). Items that fail are logged via `logger.warning` and the
        loop continues. Returns the count of items successfully written.

        Use this when the batch contains untrusted/mixed data and you'd
        rather persist the good rows than reject the whole batch. For
        clean batches prefer `save_batch()` — it's faster and surfaces
        bugs immediately.

        `conn` (optional) lets the caller run this inside their own open
        transaction — see `save()` for the semantics and caveats.
        """
        if not items:
            return 0
        conflict_target = self._resolve_conflict_target(on_conflict)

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
                    # Not a bad item: SQLite ended the whole transaction (a
                    # full disk), and with it the items "saved" so far. Going
                    # on committed each next one by itself, and the count
                    # included rows no longer there (the 0.23.1 audit, A6).
                    if not _in_transaction(c.connection.dbapi_connection):
                        raise
                    logger.warning(f"save_each skipped item: {e}")
                    continue
            return saved

        if conn is not None:
            await self._ready_on(conn)
            raw = _raw_conn(conn)
            return await self._on_conn(conn, functools.partial(_loop, raw), len(items) > 10)

        await self._ensure_engines()
        return await self._locked_write(_loop, max_retries=max_retries, in_thread=True)

    async def delete(
        self,
        record_id: Union[str, int],
        *,
        max_retries: int = 3,
        conn: Optional["ConnLike"] = None,
    ) -> bool:
        """Delete by id. `conn=` runs inline (see `save()` for semantics).

        A point write: it runs at once or joins the group commit, exactly like
        `save()`.
        """
        if conn is not None:
            await self._ready_on(conn)
            key = {_PK_BIND: record_id}
            if self._last_moves.deleting and self._is_long_delete(record_id, conn):
                return await self._on_conn(
                    conn, lambda: self._run_on(conn, self._fast_delete, key), True) > 0
            return self._run_on(conn, self._fast_delete, key) > 0

        await self._ensure_engines()
        stmt = self._fast_delete(self._writer_dialect())
        return (await self._point_write(
            stmt, stmt.bind({_PK_BIND: record_id}),
            self._last_moves.deleting and self._is_long_delete(record_id))) > 0

    async def delete_many(
        self,
        *,
        max_retries: int = _UNSET,
        conn: Optional["ConnLike"] = None,
        **filters,
    ) -> int:
        """Delete every row matching `**filters`. `conn=` runs inline.

        A column named `max_retries` or `conn` is a filter like any other:
        see `_READ_KEYWORDS`."""
        conn = self._columns_first(filters, max_retries, conn)
        max_retries = 3 if max_retries is _UNSET else max_retries
        if not filters:
            raise ValueError(
                "delete_many() requires at least one filter to prevent "
                "accidental full table delete"
            )
        stmt = delete(self._table)
        for clause in self._build_filter_clause(filters):
            stmt = stmt.where(clause)

        if conn is not None:
            await self._ready_on(conn)
            raw = _raw_conn(conn)
            return await self._on_conn(
                conn, lambda: raw.execute(stmt).rowcount,
                not self._bounded(filters, None) or self._moves().deleting)

        await self._ensure_engines()
        # Same rule as reads: a filter the schema cannot bound may scan the
        # table, and a scan does not run on the event loop.
        return await self._locked_write(
            lambda own_conn: own_conn.execute(stmt).rowcount,
            max_retries=max_retries,
            in_thread=not self._bounded(filters, None) or self._moves().deleting,
        )

    async def update_fields(
        self,
        record_id: Union[str, int],
        /,
        *,
        max_retries: int = _UNSET,
        conn: Optional["ConnLike"] = None,
        **values,
    ) -> bool:
        """Update specific fields by id, without round-tripping the full row.

        `conn=` runs inline (see `save()` for semantics). Without it this is
        a point write: it runs at once or joins the group commit, exactly
        like `save()`. A column named `max_retries` or `conn` is updated like
        any other: see `_READ_KEYWORDS`.
        """
        conn = self._columns_first(values, max_retries, conn)
        if not values:
            return False
        for k in values:
            self._validate_column(k)
        for v in values.values():
            if isinstance(v, ClauseElement):
                # An SQL expression, `n=db.col("n") + 1`: no value to bind, so
                # not the compiled statement, which failed binding it (the
                # audit of 0.27.0). `update_many` builds it; one row, by its key.
                key = {self._pk_column().name: record_id}
                return (await self.update_many(values, conn=conn, **key)) > 0
        self._check_enums(values)
        # Only auto-set updated_at if the schema actually declares it
        # (an IdModel-only schema has no timestamp columns).
        if self._stamps_updated:
            values["updated_at"] = utcnow()
        params = {**values, _PK_BIND: record_id}

        if conn is not None:
            await self._ready_on(conn)
            build = functools.partial(self._fast_update, values)
            if self._last_moves.columns and self._is_long_update(values):
                return await self._on_conn(
                    conn, lambda: self._run_on(conn, build, params), True) > 0
            return self._run_on(conn, build, params) > 0

        await self._ensure_engines()
        stmt = self._fast_update(values, self._writer_dialect())
        return (await self._point_write(
            stmt, stmt.bind(params),
            bool(self._last_moves.columns) and self._is_long_update(values))) > 0

    async def update_many(
        self,
        values: Dict[str, Any],
        /,
        *,
        max_retries: int = _UNSET,
        conn: Optional["ConnLike"] = None,
        **filters,
    ) -> int:
        """Update every row matching `**filters` with the `values` dict.

        Returns the count of rows affected. `filters` uses the standard
        `key__op=value` mini-DSL; `values` is a flat `column → new value`
        dict. `updated_at` is auto-set if the schema declares it AND the
        caller hasn't passed an explicit value for it.

        For safety, an empty `filters` raises ValueError — pass at least
        one filter, or use `transaction(read_only=False)` + raw SQL if
        you really mean "update every row". This mirrors the
        `delete_many()` guard.

        `conn=` runs inline (see `save()` for semantics).
        """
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
        if (
            self._stamps_updated
            and "updated_at" not in values
        ):
            values = {**values, "updated_at": utcnow()}

        stmt = update(self._table)
        for clause in self._build_filter_clause(filters):
            stmt = stmt.where(clause)
        stmt = stmt.values(**values)

        if conn is not None:
            await self._ready_on(conn)
            raw = _raw_conn(conn)
            return await self._on_conn(
                conn, lambda: raw.execute(stmt).rowcount,
                not self._bounded(filters, None) or self._is_long_update(values))

        await self._ensure_engines()
        # Same rule as reads: a filter the schema cannot bound may scan the
        # table, and a scan does not run on the event loop.
        return await self._locked_write(
            lambda own_conn: own_conn.execute(stmt).rowcount,
            max_retries=max_retries,
            in_thread=not self._bounded(filters, None) or self._is_long_update(values),
        )
