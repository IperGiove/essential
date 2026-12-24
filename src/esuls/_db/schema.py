"""`AsyncDB`: the table is made, migrated and checked before its first use.
"""
import asyncio
import contextlib
import functools
import sqlite3
from pathlib import Path
from time import monotonic
from typing import Any, Dict, List, Optional, TYPE_CHECKING

from loguru import logger
from sqlalchemy import text
from sqlalchemy.engine import Connection
import sqlalchemy.exc as sa_exc

from .common import _DONE
from .errors import _in_transaction
from .threads import _YIELD_EVERY, _a_step, _own_thread_to_the_end, _yielded
from .state import _db_state_guard, _migrating
from .tables import _unclash_index_names
from .connections import _WRITE_LOCK_TIMEOUT, _get_engines, _rollback_quietly
from .old_json import (
    _OLD_JSON, _aliases_of, _has_old_json_list, _list_old_json, _settle_old_json,
)
from .fsync import _timed_fsync
from .locks import _open_write, _transaction_here
from .block import _TransactionConn, _guarded, _raw_conn, _still_open
from .moves import _forget_moves
from .migrations import _apply_pending_migrations, _discover_migrations, _no_transaction_end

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
        caches the result in `_Opened.ready` so subsequent calls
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
        if self._db_key in self._file.opened.ready:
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
        here, key = self._file.here(), self._path_str
        if (here.init_owner is asyncio.current_task()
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
        async with here.init_lock:
            if self._db_key in self._file.opened.ready:
                self._schema_ready = True
                return
            # The write lock too: the writer connection may be in use by a
            # thread that holds it (a batch, a durable COMMIT).
            async with here.lock:
                here.init_owner = here.owner = asyncio.current_task()
                try:
                    await self._run_migrations()
                    await self._init_schema_in_own_transaction()
                finally:
                    here.init_owner = here.owner = None
            self._file.opened.ready.add(self._db_key)
            self._schema_ready = True
            _forget_moves(self._file)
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
        _forget_moves(self._file)
        if self._schema_now(dbapi) == made:
            self._file.opened.ready.add(self._db_key)
            self._check_dates_once()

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
        writer, _ = _get_engines(self._file)
        dbapi = writer.dbapi()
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
            writer, dbapi = await _open_write(self._file, deadline)
            dbapi.begun = True
            try:
                with _guarded(dbapi), writer.engine.begin() as conn:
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
                dbapi.begun = False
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
                for db in list(self._file.users):
                    if db is not self:
                        db._schema_ready = False
                self._file.opened.ready.clear()

    async def _init_schema_in_own_transaction(self) -> None:
        deadline = asyncio.get_running_loop().time() + _WRITE_LOCK_TIMEOUT
        writer, dbapi = await _open_write(self._file, deadline)
        dbapi.begun = True
        try:
            with _guarded(dbapi), writer.connect() as own_conn:
                trans = own_conn.begin()                # takes over the transaction
                try:
                    await self._init_or_migrate_schema(own_conn)
                    _still_open(dbapi, writer.dialect)
                    # In a thread: the first commit of a new file creates its
                    # WAL and fsyncs it and the directory, on the loop 0.17 s
                    # with a 100 ms fsync (the audit of 0.27.0, L10).
                    await _own_thread_to_the_end(_timed_fsync, self._file, trans.commit)
                except BaseException:
                    if trans.is_active:
                        trans.rollback()
                    raise
        finally:
            dbapi.begun = False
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
                self._file.owners[self.table_name] = self.schema_class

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
