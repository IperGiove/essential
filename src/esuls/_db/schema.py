"""`AsyncDB`: the table is made, migrated and checked before its first use.
"""
import asyncio
import contextlib
import contextvars
import dataclasses
import functools
import sqlite3
import weakref
from dataclasses import fields
from pathlib import Path
from time import monotonic
from typing import Any, Dict, List, Optional, TYPE_CHECKING

from loguru import logger
from sqlalchemy import Boolean, CheckConstraint, Column, UniqueConstraint, text
from sqlalchemy.engine import Connection
import sqlalchemy.exc as sa_exc

from .common import _DONE, _normalise_sql_type, _quoted, _types_equivalent
from .errors import _in_transaction
from .threads import _YIELD_EVERY, _a_step, _own_thread_to_the_end, _yielded
from .state import (
    _dates_checked, _db_loop_state, _db_state_guard, _initialized_dbs, _migrating,
    _table_owners, _users_by_path,
)
from .values import (
    _DecimalDecorator, _EnumDecorator, _FromJSONText, _UTCDateTimeDecorator,
    _UTC_TEXT_GLOB, _in_utc_text,
)
from .tables import (
    _change_default, _checks_in, _clash_free_name, _or_null, _sql_literal, _sql_tokens,
    _unclash_index_names,
)
from .connections import (
    _WRITE_LOCK_TIMEOUT, _get_engines, _pre_begun, _rollback_quietly, _writer_dbapi,
)
from .old_json import (
    _Look, _OLD_JSON, _aliases_of, _convert_old_json, _dates_looks, _dates_tasks,
    _from_old_json, _has_old_json_list, _keys_and_triggers_off, _list_old_json,
    _old_json_where, _settle_old_json,
)
from .fsync import _timed_fsync
from .locks import _open_write, _transaction_here
from .block import _TransactionConn, _guarded, _raw_conn, _still_open
from .moves import _forget_moves
from .migrations import (
    _apply_pending_migrations, _discover_migrations, _no_transaction_end,
)

if TYPE_CHECKING:
    from .block import ConnLike


class _Schema:
    """An `AsyncDB`'s table: made, migrated and checked before its first use."""

    async def _ensure_schema_initialized(
        self, conn: Optional["ConnLike"] = None,
    ) -> None:
        """Run schema init + pending migrations once per (instance, process).

        When called without `conn` (the normal path), it opens its own
        `writer.begin()` and does the work inside that transaction, then
        caches the result in `_initialized_dbs` so subsequent calls
        are no-ops.

        When called WITH `conn` (the `save(conn=...)` path), it runs on
        the caller's connection so the schema-init DDL is atomic with
        the caller's transaction — and crucially is rolled back together
        if the caller's transaction fails. For this reason we do NOT
        cache the init result: a future call after a rollback must redo
        the schema init. The op is idempotent (CREATE TABLE IF NOT EXISTS,
        ALTER ADD COLUMN only on missing columns, migrations gated by
        PRAGMA user_version), so re-running is safe and cheap.
        """
        if conn is not None:
            self._check_same_file(conn)
        if self._db_key in _initialized_dbs:
            self._schema_ready = True
            self._check_dates_once()
            if conn.__class__ is _TransactionConn:
                await conn.free()
            return
        if conn is None:
            # First use from inside a write `transaction()` on this file, or a
            # task it started, typically a read of another table. A transaction
            # of its own would wait for the write lock the block holds: it
            # always failed in the block's own task, and deadlocked the process
            # for good if another task had the init lock meanwhile (the 0.23.1
            # audit, A5). The block's transaction is the one to use.
            conn = _transaction_here(self._path_str)
        if conn is not None:
            # Inline path: schema-init runs on the caller's conn so it's
            # atomic with the rest of their transaction. Marked as done only
            # once that commits — if the caller rolls back, the CREATE TABLE
            # rolls back too and the next call must redo it.
            #
            # No init lock here: the caller's transaction already
            # holds the write lock, and taking the init lock under it would
            # invert the order the normal path takes them in (init, then
            # write) — two tasks, each holding the lock the other waits for.
            if not isinstance(conn, _TransactionConn):
                await self._init_or_migrate_schema(_raw_conn(conn))
                return
            await conn.free()
            raw = _raw_conn(conn)
            async with conn.alone():        # part of it runs in a thread
                await self._init_or_migrate_schema(raw)
            dbapi = raw.connection.dbapi_connection
            conn.on_commit.append(functools.partial(
                self._ready_after, dbapi, self._schema_now(dbapi)))
            return
        state = _db_loop_state()
        key = self._path_str
        if (state.get("init_owner", {}).get(key) is asyncio.current_task()
                or _migrating.get() == key):
            # From inside a migration: it would wait for the migration it is
            # part of, forever (the 0.23.1 audit, C12).
            raise RuntimeError(
                f"{self.table_name}: an AsyncDB of {key} used by a migration of the "
                f"same file would wait for the migration to end: in upgrade(conn) "
                f"use conn.execute(...), or this AsyncDB's writes with conn=conn"
            )
        # One per file: with one per loop, a first use on another file inside
        # a transaction() waited for an init that waited for that transaction,
        # for good (found re-running the audit on 0.27.0).
        init_lock = state["init_locks"].get(key)
        if init_lock is None:
            init_lock = state["init_locks"][key] = asyncio.Lock()
        async with init_lock:
            if self._db_key in _initialized_dbs:
                self._schema_ready = True
                return
            # The write lock too: the writer connection may be in use by a
            # thread that holds it (a batch, a durable COMMIT).
            owners = state.setdefault("init_owner", {})
            async with self._write_lock_in(state):
                owners[key] = state["lock_owners"][key] = asyncio.current_task()
                try:
                    await self._run_migrations()
                    await self._init_schema_in_own_transaction()
                finally:
                    owners.pop(key, None)
                    state["lock_owners"].pop(key, None)
            _initialized_dbs.add(self._db_key)
            self._schema_ready = True
            _forget_moves(key)
            self._check_dates_once()

    def _schema_now(self, dbapi) -> tuple:
        """The table as it is in the file, with the columns still to convert."""
        out = dbapi.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE tbl_name = ? COLLATE NOCASE "
            "ORDER BY 1, 2", (self.table_name,)).fetchall()
        if any(kind == "table" for kind, *_ in out) and dbapi.execute(
                "SELECT 1 FROM sqlite_master WHERE name = ?", (_OLD_JSON,)).fetchone():
            out.append(dbapi.execute(
                f"SELECT col FROM {_OLD_JSON} WHERE tbl = ? COLLATE NOCASE ORDER BY 1",
                (self.table_name,)).fetchall())
        return tuple(map(str, out))

    def _ready_after(self, dbapi, made: tuple) -> None:
        """Once the transaction the table was first used in has ended. The block
        may have undone it and ended well: `conn.rollback()`, a savepoint
        rolled back. Marked as ready all the same, the table did not exist for
        the rest of the process (the audit of 0.30.0)."""
        _forget_moves(self._path_str)
        if self._schema_now(dbapi) == made:
            _initialized_dbs.add(self._db_key)
            self._check_dates_once()

    def _check_dates_once(self) -> None:
        """Start `_fix_stored_values`, once per process and table, from
        whichever path made the table ready: started only on the normal one,
        it never ran where a table's first use was inside a transaction
        (found re-running the audit on 0.27.0)."""
        mark = (self._path_str, self.table_name)
        if self._engines is None or mark in _dates_checked or not self._fixable_columns():
            return              # without engines: `_ensure_engines` calls again
        loop = asyncio.get_running_loop()
        ref = _dates_tasks.get(mark)
        task = None if ref is None else ref()
        if task is not None and not task.done() and (
                task.get_loop() is loop or task.get_loop().is_running()):
            if task.get_loop() is loop:
                self._datetimes_fixed = task
            return                      # another AsyncDB of the table did
        # In a context of its own: started inside a transaction() block, it is
        # no part of it, and its write waits for the block to end. Not through
        # an eager task factory, which would run it here.
        self._datetimes_fixed = asyncio.Task(
            self._fix_stored_values(), loop=loop, context=contextvars.Context(),
        )
        _dates_tasks[mark] = weakref.ref(self._datetimes_fixed)

    def _fixable_columns(self) -> "list[tuple[str, str]]":
        """The columns `_fix_stored_values` looks at, and how: "datetime" for
        values with an offset other than UTC, or else the kind of JSON an
        older esuls wrote (`_was_json_until_0_28`; not "str", whose values
        cannot tell)."""
        out = []
        for c in self._table.columns:
            if isinstance(c.type, _UTCDateTimeDecorator):
                out.append((c.name, "datetime"))
            elif c.info.get("esuls_was_json") not in (None, "str"):
                out.append((c.name, c.info["esuls_was_json"]))
        return out

    async def _fix_stored_values(self) -> int:
        """Rewrite the values an older esuls, or a process of one, stored
        otherwise: dates with an offset other than UTC, the JSON text of a
        NewType or alias (the audit of 0.27.0, V4).

        In the background, once per process and table: looking costs ~150 ms
        per million rows and column, too much to hold the write lock for at
        every start. The look is a read, in a thread; only values to rewrite,
        if any, take the lock. Returns how many were rewritten.
        """
        mark = (self._path_str, self.table_name)
        look = None
        try:
            fixable = self._fixable_columns()
            table = self.table_name

            def _wrong(c: str, kind: str) -> str:
                if kind == "datetime":
                    return f"(typeof(\"{c}\") = 'text' AND \"{c}\" NOT GLOB '{_UTC_TEXT_GLOB}')"
                return f"({_old_json_where(c, kind)})"

            look = _dates_looks.get(mark)
            if look is None:
                look = _dates_looks[mark] = _Look(self._path_str, [
                    ((c, kind), f'SELECT 1 FROM "{table}" WHERE {_wrong(c, kind)} LIMIT 1')
                    for c, kind in fixable
                ])
            # Without a wait if it is over: in a loop about to end there is
            # one step for this task, and the rewrite below finishes once begun.
            found = (look.found.result() if look.found.done()
                     else await asyncio.wrap_future(look.found))
            if look.stopped:            # closed: a rewrite would open it again
                return 0
            if not found:
                _dates_checked.add(mark)
                _dates_looks.pop(mark, None)
                return 0

            def _rewrite(conn) -> int:
                # In SQL, a row at a time: a value a UNIQUE index holds already
                # stopped the whole table at every start, and a column of the
                # user's named rowid got every row the same date (the audit of
                # 0.30.0).
                dbapi = conn.connection.dbapi_connection
                dbapi.create_function("esuls_utc", 1, lambda v: _in_utc_text(v) or v)
                done = 0
                with _keys_and_triggers_off(dbapi):
                    for c, kind in found:
                        if kind == "datetime":
                            done += conn.exec_driver_sql(
                                f'UPDATE OR IGNORE "{table}" SET "{c}" = esuls_utc("{c}") '
                                f'WHERE {_wrong(c, kind)} AND esuls_utc("{c}") IS NOT "{c}"'
                            ).rowcount
                    aliases = _aliases_of(self._table)
                    done += _convert_old_json(
                        conn, {(table.lower(), c.lower()): aliases[c]
                               for c, kind in found if kind != "datetime"})
                return done

            done = await self._locked_write(_rewrite, in_thread=True)
            if not look.stopped:
                _dates_checked.add(mark)
            _dates_looks.pop(mark, None)
            if done:
                logger.info(
                    f"{table}: {done} values were dates with an offset other than "
                    f"UTC, or stored as JSON by esuls up to 0.28, compared wrongly "
                    f"as text; rewritten"
                )
            return done
        except Exception as e:
            if look is not None and look.stopped:
                return 0
            _dates_checked.add(mark)            # not at every call
            _dates_looks.pop(mark, None)
            logger.warning(f"{self.table_name}: stored values not checked: {e}")
            return 0
        except BaseException:
            # Its loop ends: the next use, in another one, goes on from here.
            self._schema_ready = False
            raise

    async def _run_migrations(self) -> None:
        """Apply the pending migrations, before anything else and on their own.

        Before: the automatic changes ran first, so a migration adding or
        renaming a column the dataclass already had failed on it (B17), and
        an index dropped by a migration that rebuilt its table stayed missing
        until the next start (C8). On their own: never inside a caller's
        transaction, where a failed migration could be committed in half and
        run again (B19).

        With foreign keys OFF, set before BEGIN, since SQLite ignores the
        PRAGMA inside a transaction: rebuilding a table the way SQLite's own
        documentation does it (create, copy, DROP, rename) deleted the rows of
        every table referring to it with ON DELETE CASCADE (the 0.23.1 audit,
        A8). `PRAGMA foreign_key_check` runs before the COMMIT, so a migration
        that leaves a broken reference fails and is rolled back.
        """
        if not self.migrations_dir.is_dir():
            return
        migrations = _discover_migrations(self.migrations_dir)
        if not migrations:
            return
        writer, _ = _get_engines(self.db_path)
        dbapi = _writer_dbapi(writer)
        if dbapi.execute("PRAGMA user_version").fetchone()[0] >= migrations[-1].version:
            return
        if dbapi.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' LIMIT 1"
        ).fetchone() is None:
            return              # a new database: schema init makes it at the last version
        off = dbapi
        off.execute("PRAGMA foreign_keys=OFF")
        try:
            deadline = asyncio.get_running_loop().time() + _WRITE_LOCK_TIMEOUT
            writer, dbapi = await _open_write(self.db_path, deadline)
            _pre_begun.add(id(dbapi))
            try:
                with _guarded(dbapi), writer.begin() as conn:
                    if conn.execute(text("PRAGMA foreign_keys")).scalar():
                        raise RuntimeError("foreign keys still on: migrations not run")
                    # Broken references already in the file (written with
                    # foreign keys off, by the sqlite3 shell say) are not the
                    # migrations' doing: only new ones fail them.
                    # Nor is a key that refers to what cannot be referred to
                    # ("foreign key mismatch"): the check itself fails on it,
                    # and refused the very migration that repairs it (the
                    # audit of 0.30.0).
                    def _broken_keys() -> "Optional[set]":
                        try:
                            return set(conn.execute(text("PRAGMA foreign_key_check")).fetchall())
                        except sa_exc.OperationalError as e:
                            if "foreign key mismatch" not in str(e):
                                raise
                            logger.warning(f"{self.db_path}: foreign keys not checked: {e.orig}")
                            return None

                    before = _broken_keys()
                    if before:
                        logger.warning(
                            f"{self.db_path}: {len(before)} broken foreign key "
                            f"reference(s) already in the file, e.g. table "
                            f"{next(iter(before))[0]!r}"
                        )
                    # SQLite itself refuses BEGIN/COMMIT/ROLLBACK meanwhile:
                    # `executescript()` and the sqlite3 connection's `commit()`
                    # ended the transaction where `_MigrationConn` could not
                    # see, and the migration then ran again at every start
                    # (found re-running the audit on 0.27.0).
                    dbapi.set_authorizer(_no_transaction_end)
                    token = _migrating.set(self._path_str)
                    try:
                        applied = await _apply_pending_migrations(conn, self.migrations_dir)
                    finally:
                        _migrating.reset(token)
                        dbapi.set_authorizer(None)
                    after = _broken_keys()
                    if after is None and before is not None:
                        raise RuntimeError(
                            f"migrations {applied} leave a foreign key that refers to no "
                            f"unique column (foreign key mismatch): rolled back"
                        )
                    if before is None and after:
                        # Hidden until now: whose doing they are, nobody can say.
                        logger.warning(
                            f"{self.db_path}: {len(after)} broken foreign key reference(s), "
                            f"e.g. table {next(iter(after))[0]!r}, seen now that the check runs")
                    broken = [r for r in after or () if before is not None and r not in before]
                    if broken:
                        raise RuntimeError(
                            f"migrations {applied} leave {len(broken)} broken foreign "
                            f"key reference(s), e.g. table {broken[0][0]!r} row "
                            f"{broken[0][1]} -> {broken[0][2]!r}: rolled back"
                        )
                    _still_open(dbapi, writer.dialect)
            finally:
                _pre_begun.discard(id(dbapi))
                if _in_transaction(dbapi):
                    _rollback_quietly(dbapi)
        finally:
            with contextlib.suppress(sqlite3.Error):
                off.execute("PRAGMA foreign_keys=ON")
        if applied:
            # The other tables of the file look at themselves again, those
            # already in use too: an index a rebuild dropped stayed missing
            # (found re-running the audit on 0.27.0).
            with _db_state_guard:
                for db in list(_users_by_path.get(self._path_str, ())):
                    if db is not self:
                        db._schema_ready = False
                prefix = f"{self.db_path}:"
                for k in [k for k in _initialized_dbs if k.startswith(prefix)]:
                    _initialized_dbs.discard(k)

    async def _init_schema_in_own_transaction(self) -> None:
        deadline = asyncio.get_running_loop().time() + _WRITE_LOCK_TIMEOUT
        writer, dbapi = await _open_write(self.db_path, deadline)
        _pre_begun.add(id(dbapi))
        try:
            with _guarded(dbapi), writer.connect() as own_conn:
                trans = own_conn.begin()                # takes over the transaction
                try:
                    await self._init_or_migrate_schema(own_conn)
                    _still_open(dbapi, writer.dialect)
                    # In a thread: the first commit of a new file creates its
                    # WAL and fsyncs it and the directory, on the loop 0.17 s
                    # with a 100 ms fsync (the audit of 0.27.0, L10).
                    await _own_thread_to_the_end(_timed_fsync, self._path_str, trans.commit)
                except BaseException:
                    if trans.is_active:
                        trans.rollback()
                    raise
        finally:
            _pre_begun.discard(id(dbapi))
            if _in_transaction(dbapi):            # never taken over, or a COMMIT refused
                _rollback_quietly(dbapi)

    async def _init_or_migrate_schema(self, conn: Connection) -> None:
        """Create-on-first-run or add missing columns on schema drift.

        Order is load-bearing: ALTER TABLE ADD COLUMN must run BEFORE the
        idempotent `metadata.create_all`, because indexes referencing new
        columns would otherwise fail to create.

        After the retrofit, we diff the live schema against the dataclass
        and surface mismatches (type drift, NOT NULL violated by retrofit,
        orphan columns) as warnings — or as `RuntimeError` when
        `strict_schema=True`.
        """
        result = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' "
                 "AND name=:n COLLATE NOCASE"),        # as SQLite looks it up
            {"n": self.table_name},
        )
        table_exists = result.fetchone() is not None

        # Whether the DATABASE is new, which is a different question from
        # whether this TABLE is new — and the distinction decides whether the
        # migration pointer may be leap-frogged below. Read BEFORE create_all,
        # because create_all is what stops it from being empty.
        db_is_empty = not table_exists and conn.execute(text(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' LIMIT 1"
        )).fetchone() is None

        if not table_exists:
            # Fresh table — create_all handles columns and indexes in one shot.
            #
            # It runs over the WHOLE shared MetaData (every table declared on
            # this file), not just this one, and that is deliberate: SQLAlchemy
            # emits CREATE TABLE in foreign-key dependency order, so a child
            # declared before its parent still lands after it. Restricting it to
            # `tables=[self._table]` would create a child whose parent table does
            # not exist yet, and with `foreign_keys=ON` the failure would surface
            # much later, as "no such table" on the first INSERT.
            #
            # `checkfirst` (the default) makes the sibling creations no-ops once
            # they exist, so this stays idempotent.
            self._own_the_declaration()
            _unclash_index_names(conn, self._metadata)
            new = [t for t in self._tables_needed() if conn.exec_driver_sql(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (t.name,)
            ).first() is None]
            listed = _has_old_json_list(conn)
            if not listed and any(_aliases_of(t) for t in new):
                _list_old_json(conn)        # before they are there: they hold no JSON
            elif listed:
                conn.exec_driver_sql(
                    f'DELETE FROM "{_OLD_JSON}" WHERE tbl = ?', [(t.name,) for t in new])
            try:
                # This table and those it refers to, parents first; not every
                # table of the file: a sibling was made from whatever
                # declaration of it was constructed last, a read model without
                # the model's CHECK and UNIQUE (found re-running the audit on
                # 0.27.0). Each table is made at its own first use.
                self._metadata.create_all(conn, tables=self._tables_needed())
            except sa_exc.NoReferencedTableError as e:
                raise sa_exc.NoReferencedTableError(
                    f"{e.args[0] if e.args else e}\n\n"
                    f"esuls: {self.table_name!r} declares a foreign key to a table "
                    f"that has no AsyncDB on {self.db_path}. A FK is resolved "
                    f"against the other AsyncDBs declared for the SAME file, so "
                    f"the module defining the referenced model must be imported "
                    f"before this one is first used — and both must point at "
                    f"{self.db_path}, since SQLite cannot reference across files.",
                    e.table_name,
                ) from e
            if db_is_empty:
                # Fresh DATABASE: the dataclass-driven schema is by definition
                # "at the latest version", so leap-frog `PRAGMA user_version` to
                # the max declared migration. Otherwise the next start would try
                # to re-apply migrations that already match the live schema
                # (typically ALTER ADD COLUMN of a column the dataclass already
                # declared).
                if self.migrations_dir.is_dir():
                    migs = _discover_migrations(self.migrations_dir)
                    if migs:
                        max_version = migs[-1].version
                        conn.execute(
                            text(f"PRAGMA user_version = {int(max_version)}")
                        )
                return

            # A NEW TABLE in an EXISTING database, which must NOT leap-frog.
            # `user_version` is a property of the DATABASE while "is it new?" was
            # asked about one TABLE, so leap-frogging here would burn the pending
            # migrations of every OTHER table in the file — and burn them
            # silently: nothing fails, the migration simply never runs and
            # `user_version` is already past it, so it never runs again either.
            # Adding a table to a live schema is one of the most ordinary things
            # a project does, which is what made this quiet.
            #
            # The pending ones have run already, before this init and in a
            # transaction of their own (`_run_migrations`).
            return

        # Existing table — retrofit missing columns. SQLite's ADD COLUMN
        # cannot enforce NOT NULL retroactively, so all retrofits are
        # NULL-able regardless of `required=True` on the dataclass.
        info = conn.execute(
            text(f'PRAGMA table_info("{self.table_name}")')
        )
        columns = info.fetchall()
        existing = {row[1].lower() for row in columns}
        # Values of a NewType or alias an older esuls wrote as JSON (the audit
        # of 0.27.0, V4). Before the new columns: those hold none. In a
        # thread: the first time it reads the column, the whole of it.
        with _db_state_guard:
            declared = list(self._metadata.tables.values())
        await _own_thread_to_the_end(_settle_old_json, conn, self._table, declared)
        self._settle_json_defaults(conn, {row[1].lower(): row[4] for row in columns})
        retrofit_names: set[str] = set()
        for col in self._table.columns:
            if col.name.lower() in existing:        # as SQLite compares them
                continue
            type_ddl = col.type.compile(dialect=conn.dialect)
            # Not through text(): a default with ":name" in it was a missing
            # parameter, and the table could not be opened (the audit of 0.30.0).
            conn.exec_driver_sql(
                f'ALTER TABLE "{self.table_name}" '
                f'ADD COLUMN "{col.name}" {type_ddl}{self._default_sql(col, conn.dialect)}'
            )
            retrofit_names.add(col.name)
        # Pick up any index declared since the table was created. NOT
        # `metadata.create_all`: with checkfirst it skips an existing table
        # WHOLESALE, indexes included, so a `metadata={"unique": True}` added to
        # a live table was silently never enforced.
        left_out = await self._ensure_indexes(conn)
        if left_out and self.strict_schema:
            raise RuntimeError(
                f"strict_schema=True: UNIQUE on {self.table_name} ({', '.join(left_out)}) "
                f"not enforced: the table holds duplicates. See the error above."
            )

        # Drift detection: surface mismatches the retrofit cannot fix.
        await self._check_schema_drift(conn, retrofit_names, await self._ensure_checks(conn))

    def _ready_on(self, conn: "ConnLike"):
        """`_ensure_schema_initialized(conn)`, as an awaitable that costs
        nothing in the usual case: an esuls transaction on this file, with
        the table ready. A coroutine made and awaited at every write of a
        transaction is a good part of what esuls adds to SQLite there."""
        if (self._schema_ready and conn.__class__ is _TransactionConn
                and conn.path == self._path_str):
            if conn._keeping is not None and conn._keeping.locked():
                return conn.free()
            if monotonic() - _yielded.t <= _YIELD_EVERY:
                return _DONE
            # A step for the loop every `_YIELD_EVERY`, as `_ensure_engines`
            # gives one: 10,000 save(conn=) held it 185 ms (found re-running
            # the audit on 0.27.0). Nothing else writes meanwhile: the block
            # holds the lock.
            return _a_step(conn)
        return self._ensure_schema_initialized(conn)

    def _check_same_file(self, conn: "ConnLike") -> None:
        """`conn=` must be a connection to this AsyncDB's file. One of another
        file wrote this table, and its schema and migrations, into that file
        (the 0.23.1 audit, B19): SQLite cannot make two files one transaction."""
        if conn.__class__ is _TransactionConn:
            if conn.path == self._path_str:
                return
            path = conn.path
        else:
            database = getattr(getattr(_raw_conn(conn), "engine", None), "url", None)
            database = getattr(database, "database", None)
            if not database or database == ":memory:":
                return
            path = str(Path(database).resolve())
        if path != self._path_str:
            raise ValueError(
                f"conn= is a connection to {path}, and this AsyncDB is on "
                f"{self.db_path}: SQLite cannot write two files in one transaction"
            )

    def _tables_needed(self) -> list:
        """This table and, recursively, those its foreign keys refer to."""
        needed, todo = {}, [self._table]
        while todo:
            table = todo.pop()
            if table.name in needed:
                continue
            needed[table.name] = table
            for col in table.columns:
                for fk in col.foreign_keys:
                    parent = self._metadata.tables.get(fk.target_fullname.rpartition(".")[0])
                    if parent is not None:
                        todo.append(parent)
        return list(needed.values())

    def _own_the_declaration(self) -> None:
        """Make this instance's Table the one the file's MetaData holds.

        Two AsyncDBs declaring one table differently (a model and a slimmer
        read model) replace each other in the shared MetaData, and the table
        was created from whichever came last: the UNIQUE index and the foreign
        key of the other never existed (the 0.23.1 audit, B15). The instance
        creating the table creates its own; `_ensure_indexes` adds the
        indexes of every other declaration at its first use.
        """
        with _db_state_guard:
            current = self._metadata.tables.get(self.table_name)
            if current is not self._table:
                if current is not None:
                    self._metadata.remove(current)
                self._metadata._add_table(self._table.name, self._table.schema, self._table)
                _table_owners[(self._path_str, self.table_name)] = self.schema_class

    def _unique_alone(self, name: str) -> bool:
        col = self._table.c[name]
        if col.unique or col.primary_key:
            return True
        return any(ix.unique and [c.name for c in ix.columns] == [name]
                   for ix in self._table.indexes)

    def _default_sql(self, col: Column, dialect) -> str:
        """` DEFAULT <value>` for a column added to an existing table, or "".

        The rows already there get the dataclass's default, as SQLite does for
        a column added with one: without it they read None where the dataclass
        promised a value, and a filter on that value missed them (the 0.23.1
        audit, B13). Only a constant default: a plain value, or an empty
        container from a factory; a `default_factory` like `utcnow` gives no
        single value for every row.
        """
        f = next((f for f in fields(self.schema_class) if f.name == col.name), None)
        if f is None or self._unique_alone(col.name):
            # A unique column keeps NULL in the rows already there: one
            # default for all of them made its UNIQUE index impossible (found
            # re-running the audit on 0.27.0).
            return ""
        if f.default is not dataclasses.MISSING:
            value = f.default
        elif f.default_factory in (list, dict, set, frozenset, tuple):
            value = f.default_factory()
        else:
            return ""
        if value is None:
            return ""
        processor = col.type.dialect_impl(dialect).bind_processor(dialect)
        literal = _sql_literal(processor(value) if processor else value)
        return f" DEFAULT {literal}" if literal else ""

    def _settle_json_defaults(self, conn: Connection, defaults: "dict[str, str]") -> None:
        """A column esuls up to 0.28 added with its default has the JSON of it in
        the table, `DEFAULT '"EUR"'`: a process of an older version of the
        application, which does not know the column, still wrote it, and it was
        read with its quotes (the audit of 0.30.0)."""
        dbapi = conn.connection.dbapi_connection
        for col in self._table.columns:
            kind, old = col.info.get("esuls_was_json"), defaults.get(col.name.lower())
            if not kind or not old or old[0] != "'":        # a string, as esuls wrote it
                continue
            (value,) = dbapi.execute(f"SELECT {old}").fetchone()
            new = _from_old_json(kind, col.type, conn.dialect)(value)
            literal = _sql_literal(new)
            if new == value or not literal:
                continue
            if kind == "str" and self._default_sql(col, conn.dialect) != f" DEFAULT {literal}":
                continue                # quotes of its own, for all we know
            _change_default(dbapi, self.table_name, col.name, old, literal)

    async def _ensure_checks(self, conn: Connection) -> list[str]:
        """Add the CHECKs declared since the table was made: they were never
        enforced, and nothing said so. Returns what cannot be, for the drift."""
        declared = [c for c in self._table.constraints if isinstance(c, CheckConstraint)]
        if not declared:
            return []
        (ddl,) = conn.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ? COLLATE NOCASE",
            (self.table_name,)).fetchone()
        live = _checks_in(ddl)
        issues = []
        for check in declared:
            sql = str(check.sqltext.compile(
                dialect=conn.dialect, compile_kwargs={"literal_binds": True}))
            tokens = _sql_tokens(sql)
            if tokens in live or _or_null(tokens) in live:
                continue
            ours = [_sql_tokens(str(c.sqltext)) for c in declared]
            others = [" ".join(t) for t in live
                      if t not in ours and t not in [_or_null(o) for o in ours]]
            also = f" The table has CHECK ({'), CHECK ('.join(others)}) too." if others else ""
            if sqlite3.sqlite_version_info < (3, 53):
                issues.append(
                    f"table {self.table_name}: CHECK ({sql}) declared but not in the table, so "
                    f"not enforced. SQLite before 3.53 adds it only by rebuilding the table, in "
                    f"a migration.{also}")
                continue
            named = f"CONSTRAINT {_quoted(check.name)} " if check.name else ""
            add = f"ALTER TABLE {_quoted(self.table_name)} ADD {named}CHECK "
            dbapi = conn.connection.dbapi_connection
            try:                        # it reads the whole table
                try:
                    await _own_thread_to_the_end(conn.exec_driver_sql, f"{add}({sql})")
                except sa_exc.DBAPIError:
                    if not _in_transaction(dbapi):
                        raise
                    # ADD CHECK refuses the rows for which it is NULL, that a
                    # CHECK made with the table accepts: `age >= 0` of no age.
                    await _own_thread_to_the_end(
                        conn.exec_driver_sql, f"{add}(({sql}) IS NOT FALSE)")
            except sa_exc.DBAPIError as e:
                if not _in_transaction(dbapi):
                    raise
                issues.append(
                    f"table {self.table_name}: CHECK ({sql}) declared but not enforced: "
                    f"{e.orig}. If rows of the table break it, correct them and restart.{also}")
            else:
                logger.info(f"{self.table_name}: added missing CHECK ({sql}).{also}")
        return issues

    async def _ensure_indexes(self, conn: Connection) -> list[str]:
        """Create every declared index the live table is missing.

        Needed because SQLAlchemy's `create_all(checkfirst=True)` emits NOTHING
        for a table it did not create — indexes included. So adding
        `metadata={"index": True}` (or `"unique": True`) to a dataclass whose
        table already exists used to add the column and silently never enforce
        the constraint. `CREATE [UNIQUE] INDEX IF NOT EXISTS` is the SQLite-
        native way to add one after the fact, and is idempotent.

        A UNIQUE index is pre-checked for existing duplicates: SQLite refuses to
        build it if any exist, and that error would abort schema init — i.e.
        boot — for every caller of a database that has been accumulating
        duplicates precisely BECAUSE the constraint was missing. Deduplicating
        is a decision for a human with the domain in mind, not for a startup
        path, so such an index is skipped and its column reported instead.

        Returns the columns left unenforced (empty when everything is in place).
        """
        # What the table has, by columns and uniqueness: the same index under
        # another name (one made before C9's names, by a migration, by hand)
        # is no reason for a second one.
        present: set = set()
        for row in conn.execute(text(f'PRAGMA index_list("{self.table_name}")')).fetchall():
            if row[4]:
                continue        # partial: it covers some of the rows (the audit of 0.30.0)
            cols = tuple(r[2] for r in conn.execute(
                text(f'PRAGMA index_info("{row[1]}")')).fetchall())
            present.add((cols, bool(row[2])))
        taken = dict(conn.execute(text(
            "SELECT name, tbl_name FROM sqlite_master WHERE type = 'index'"
        )).fetchall())

        skipped: list[str] = []
        # The declared indexes, and the UNIQUE constraints
        # (`__unique_together__`, `__table_constraints__`): made only with a
        # new table, they were never added to an existing one.
        wanted = [(index, [c.name for c in index.columns], bool(index.unique))
                  for index in self._table.indexes]
        for constraint in self._table.constraints:
            if isinstance(constraint, UniqueConstraint) and len(constraint.columns):
                wanted.append((None, [c.name for c in constraint.columns], True))
        for index, cols, unique in wanted:
            if (tuple(cols), unique) in present:
                continue
            name = index.name if index is not None else (
                f"uq_{self.table_name}_" + "_".join(cols))
            if name in taken:
                # Another table's, or this table's on other columns (a column
                # renamed by a migration keeps its index and the index its
                # name): IF NOT EXISTS then made nothing, and said it had
                # (found re-running the audit on 0.27.0).
                base = (_clash_free_name(index, self.table_name) if index is not None
                        else f"uq{len(self.table_name)}_{self.table_name}_" + "_".join(cols))
                name, n = base, 1
                while name in taken:
                    n += 1
                    name = f"{base}_{n}"
                if index is not None:
                    index.name = name
            taken[name] = self.table_name
            quoted = ", ".join(f'"{c}"' for c in cols)

            if unique:
                # NULLs are NOT duplicates: SQL treats them as distinct, so a
                # UNIQUE index permits any number of rows with a NULL in the
                # indexed column(s) — which is the whole reason a nullable
                # column can be unique at all. Excluding them matters in the
                # common case: an optional-but-unique column (a handle, a slug,
                # an external id) is mostly NULL early on, and counting those
                # NULLs as a conflict would refuse an index SQLite builds
                # happily. For a composite index the row is exempt if ANY of its
                # columns is NULL, matching SQLite's own rule.
                not_null = " AND ".join(f'"{c}" IS NOT NULL' for c in cols)
                dupes = await _own_thread_to_the_end(conn.execute, text(
                    f'SELECT COUNT(*) FROM (SELECT 1 FROM "{self.table_name}" '
                    f"WHERE {not_null} GROUP BY {quoted} HAVING COUNT(*) > 1)"
                ))
                if dupes.scalar():
                    skipped.extend(cols)
                    logger.error(
                        f"{self.table_name}: duplicate values in "
                        f"({', '.join(cols)}) — UNIQUE index {name!r} NOT "
                        "created. Deduplicate, then restart to enforce it."
                    )
                    continue

            unique_sql = "UNIQUE " if unique else ""
            # In a thread: it reads the whole table, 221 ms on the loop for
            # 300,000 rows (the audit of 0.27.0, L10).
            await _own_thread_to_the_end(conn.execute, text(
                f'CREATE {unique_sql}INDEX IF NOT EXISTS "{name}" '
                f'ON "{self.table_name}" ({quoted})'
            ))
            logger.info(
                f"{self.table_name}: created missing {unique_sql.lower()}index "
                f"{name!r} on ({', '.join(cols)})"
            )
        return skipped

    async def _check_schema_drift(
        self,
        conn: Connection,
        retrofit_names: set[str],
        issues: "Optional[list[str]]" = None,
    ) -> None:
        """Diff live schema against dataclass and surface issues.

        Three flavours of drift, all reported via the same channel:
          1. Type mismatch — column exists in both, but the declared SQL
             type is not equivalent under SQLite affinity rules to what
             the dataclass would produce (`_types_equivalent` handles the
             common BOOLEAN↔INTEGER, DATETIME↔TEXT, VARCHAR↔TEXT pairs).
          2. Retrofit NOT NULL violation — a `required=True` column had
             to be added via ALTER, which cannot enforce NOT NULL on
             pre-existing rows.
          3. Orphan column — exists in the DB but no longer declared on
             the dataclass.

        Each is `logger.warning` by default; with `strict_schema=True`,
        the first issue is raised as `RuntimeError` to stop the world.
        """
        issues = list(issues or ())

        info = conn.execute(
            text(f'PRAGMA table_info("{self.table_name}")')
        )
        live_by_name = {row[1].lower(): row for row in info.fetchall()}
        declared_by_name = {c.name: c for c in self._table.columns}
        # Dataclass field metadata is the source of truth for `required` —
        # SQLA Column doesn't carry that flag forward, so we look it up here.
        dataclass_field_meta = {
            f.name: f.metadata for f in fields(self.schema_class)
        }

        for name, col in declared_by_name.items():
            declared_ddl = col.type.compile(dialect=conn.dialect)
            live_row = live_by_name.get(name.lower())
            if live_row is None:
                continue  # should not happen post-retrofit
            live_type = (live_row[2] or "")
            live_text = _normalise_sql_type(live_type) == "TEXT"
            if name in retrofit_names and dataclass_field_meta.get(name, {}).get("required", False):
                issues.append(
                    f"column {self.table_name}.{name}: retrofitted via "
                    f"ALTER TABLE ADD COLUMN but declared required=True. "
                    f"SQLite cannot enforce NOT NULL on retrofitted columns; "
                    f"pre-existing rows will have NULL in this column."
                )
            if isinstance(col.type, (_FromJSONText, _EnumDecorator)) and live_text:
                # Made by esuls when it stored this annotation as JSON (up to
                # 0.23 for numbers, 0.28 for the rest), or as text. Compared by
                # number with a CAST, which no index serves; as text 10 < 9.
                col.type.live_text = True
                if isinstance(col.type, _EnumDecorator) and not col.type.numbers:
                    continue
                if isinstance(col.type, _FromJSONText) and isinstance(col.type._impl_type, Boolean):
                    continue        # true or false: no order to keep
                if not col.type.text_column:
                    col.type.text_column = True
                    logger.info(
                        f"column {self.table_name}.{name}: TEXT, made when esuls "
                        f"stored this annotation as JSON; compared as numbers by "
                        f"CAST, which no index serves. Rebuild the column as "
                        f"{declared_ddl} with a migration to use one."
                    )
                continue
            if col.info.get("esuls_was_json") and live_text:
                continue            # TEXT as esuls made it up to 0.28: holds the same
            if (
                isinstance(col.type, _DecimalDecorator) and live_type
                and _normalise_sql_type(live_type) != "TEXT"
                and not _types_equivalent(live_type, declared_ddl)
            ):
                issues.append(
                    f"column {self.table_name}.{name}: Decimal in a {live_type} "
                    f"column. SQLite stores a number there, not the text: past "
                    f"~15 significant digits Decimals come back changed "
                    f"(12345678901234567.89 reads 12345678901234568). Rebuild "
                    f"the column as TEXT with a migration to keep every digit."
                )
                continue
            if live_type and declared_ddl and not _types_equivalent(live_type, declared_ddl):
                issues.append(
                    f"column {self.table_name}.{name}: type drift "
                    f"(DB declared {live_type!r}, schema would declare {declared_ddl!r}). "
                    f"SQLite is dynamically typed so reads may still work, "
                    f"but writes can store values the schema can't decode."
                )

        live_pk = [r[1].lower() for r in sorted(live_by_name.values(), key=lambda r: r[5]) if r[5]]
        declared_pk = [c.name.lower() for c in self._table.primary_key]
        if sorted(live_pk) != sorted(declared_pk):
            issues.append(
                f"table {self.table_name}: primary key ({', '.join(declared_pk)}) declared, "
                f"({', '.join(live_pk) or 'none'}) in the table: save() needs it. SQLite "
                f"changes it only by rebuilding the table, in a migration."
            )

        # Constraints SQLite adds to an existing table only by rebuilding it:
        # declared since, they were never enforced, and nothing said so, not
        # even with strict_schema=True (the 0.23.1 audit, B14).
        rebuild = (
            "SQLite changes it only by rebuilding the table, in a migration "
            "(create the new table, copy, drop, rename: esuls turns foreign "
            "keys off while migrations run)"
        )
        live_fks = {
            (r[3], r[2], r[4], (r[6] or "NO ACTION").upper())
            for r in conn.execute(
                text(f'PRAGMA foreign_key_list("{self.table_name}")')).fetchall()
        }
        declared_fks = set()
        for col in self._table.columns:
            for fk in col.foreign_keys:
                target_table, _, target_col = fk.target_fullname.rpartition(".")
                declared_fks.add(
                    (col.name, target_table, target_col, (fk.ondelete or "NO ACTION").upper())
                )
        for col_name, target_table, target_col, on_delete in sorted(declared_fks - live_fks):
            issues.append(
                f"column {self.table_name}.{col_name}: foreign key to "
                f"{target_table}.{target_col} (ON DELETE {on_delete}) declared but "
                f"not in the table, so not enforced. {rebuild}."
            )
        for col_name, target_table, target_col, on_delete in sorted(live_fks - declared_fks):
            issues.append(
                f"column {self.table_name}.{col_name}: the table has a foreign key "
                f"to {target_table}.{target_col} (ON DELETE {on_delete}) the "
                f"dataclass does not declare. {rebuild}."
            )
        for name, col in declared_by_name.items():
            live_row = live_by_name.get(name.lower())
            if live_row is None or col.primary_key or name in retrofit_names:
                continue
            if live_row[3] and col.info.get("esuls_was_required"):
                logger.warning(
                    f"column {self.table_name}.{name}: declared by an alias that allows None; "
                    f"esuls up to 0.30.0 made it NOT NULL, so None is refused. {rebuild}."
                )
            elif bool(live_row[3]) != (not col.nullable):
                want = "NOT NULL" if not col.nullable else "nullable"
                issues.append(
                    f"column {self.table_name}.{name}: declared {want}, the table "
                    f"has it {'NOT NULL' if live_row[3] else 'nullable'}. {rebuild}."
                )

        known = {name.lower() for name in declared_by_name}
        for name in (row[1] for row in live_by_name.values()):
            if name.lower() not in known:
                issues.append(
                    f"column {self.table_name}.{name}: present in DB but not "
                    f"on {self.schema_class.__name__}. Either drop it via a "
                    f"migration or add the field to the dataclass."
                )

        for msg in issues:
            logger.warning(f"schema drift: {msg}")
        if issues and self.strict_schema:
            raise RuntimeError(
                f"strict_schema=True: {len(issues)} schema drift issue(s) "
                f"on {self.table_name}. See warnings above."
            )

    async def list_migrations(self) -> List[Dict[str, Any]]:
        """List all migrations next to this db with their applied status.

        Returns a list of dicts: ``{version, description, source, applied}``.
        Because the AsyncDB constructor (well, first-use of any method)
        applies any pending migrations automatically, in normal usage
        every entry comes back ``applied=True``. The method is most
        useful right after writing a new migration to verify it was
        picked up — or in a health-check endpoint that wants to log
        which schema version is live.

        For pre-apply discovery (e.g. CI dry-runs), call the
        module-level `discover_migrations(path)` instead.
        """
        if not self.migrations_dir.is_dir():
            return []
        migs = _discover_migrations(self.migrations_dir)
        if not migs:
            return []
        # A read: on the reader, so it neither takes nor waits for the write lock.
        _, reader = await self._ensure_engines()
        with reader.connect() as conn:
            current = (conn.execute(text("PRAGMA user_version"))).scalar() or 0
        return [
            {
                "version": m.version,
                "description": m.description,
                "source": m.source.name,
                "applied": m.version <= current,
            }
            for m in migs
        ]
