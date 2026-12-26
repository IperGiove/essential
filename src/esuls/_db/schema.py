"""`AsyncDB`: the table is made, migrated and checked before its first use.
"""
import asyncio
import contextlib
import functools
import sqlite3
from collections.abc import Awaitable
from pathlib import Path
from time import monotonic

import sqlalchemy.exc as sa_exc
from loguru import logger
from sqlalchemy import text
from sqlalchemy.engine import Connection

from .block import ConnLike, _guarded, _raw_conn, _still_open, _TransactionConn
from .common import _DONE
from .connections import _WRITE_LOCK_TIMEOUT, _dbapi_of, _Writer, _WriterConnection
from .drift import _Drift
from .fsync import _timed_fsync
from .locks import _transaction_here, _TransactionToTakeOver, _WriteLock
from .migrations import _apply_pending_migrations, _discover_migrations, _no_transaction_end
from .models import SchemaType
from .moves import _forget_moves
from .old_json import _OLD_JSON, _aliases_of, _has_old_json_list, _list_old_json, _settle_old_json
from .state import _db_state_guard, _migrating
from .stored import _StoredValues
from .tables import _unclash_index_names
from .threads import _YIELD_EVERY, _a_step, _own_thread_to_the_end, _yielded


class _Schema(_StoredValues[SchemaType], _Drift[SchemaType]):
    """An `AsyncDB`'s table: made, migrated and checked before its first use."""

    async def _ensure_schema_initialized(
        self, conn: ConnLike | None = None,
    ) -> None:
        """Run schema init + pending migrations once per (instance, process).

        With `conn` (`save(conn=...)`) in the caller's transaction, to be rolled back
        with it: so it counts as done only once that commits. Running it again is
        safe: it makes only what is missing.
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
            # First use from inside a write `transaction()` on this file, or a task
            # it started, typically a read of another table. A transaction of its
            # own would wait for the write lock the block holds.
            conn = _transaction_here(self._path_str)
        if conn is not None:
            # In the caller's transaction. Without the init lock: the caller holds
            # the write lock, and the normal path takes the two in the other order,
            # init then write.
            if not isinstance(conn, _TransactionConn):
                await self._init_or_migrate_schema(_raw_conn(conn))
                return
            await conn.free()
            raw = _raw_conn(conn)
            async with conn.alone():        # part of it runs in a thread
                await self._init_or_migrate_schema(raw)
            dbapi = _dbapi_of(raw)
            conn.on_commit.append(functools.partial(
                self._ready_after, dbapi, self._schema_now(dbapi)))
            return
        here, key = self._file.here(), self._path_str
        if (here.init_owner is asyncio.current_task()
                or _migrating.get() == key):
            # From inside a migration: it would wait for the migration it is
            # part of, forever.
            raise RuntimeError(
                f"{self.table_name}: an AsyncDB of {key} used by a migration of the "
                f"same file would wait for the migration to end: in upgrade(conn) "
                f"use conn.execute(...), or this AsyncDB's writes with conn=conn"
            )
        deadline = asyncio.get_running_loop().time() + _WRITE_LOCK_TIMEOUT
        # One per file: with one per loop, a first use on another file inside a
        # transaction() waited for an init that waited for that transaction,
        # for good.
        async with here.init_lock:
            if self._db_key in self._file.opened.ready:
                self._schema_ready = True
                return
            # The write lock too: the writer connection may be in use by a
            # thread that holds it (a batch, a durable COMMIT).
            await here.lock.acquire_from_block()
            try:
                here.init_owner = here.owner = asyncio.current_task()
                if await self._run_migrations(here.lock, deadline):
                    # They may take longer than any wait.
                    deadline = asyncio.get_running_loop().time() + _WRITE_LOCK_TIMEOUT
                await self._init_schema_in_own_transaction(here.lock, deadline)
            finally:
                here.init_owner = here.owner = None
                here.lock.release()
            self._file.opened.ready.add(self._db_key)
            self._schema_ready = True
            _forget_moves(self._file)
            self._check_dates_once()

    def _schema_now(self, dbapi: sqlite3.Connection) -> tuple:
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

    def _ready_after(self, dbapi: sqlite3.Connection, made: tuple) -> None:
        """Once the transaction the table was first used in has ended. The block
        may have undone it and ended well: `conn.rollback()`, a savepoint rolled
        back. Marked as ready all the same, the table did not exist for the rest
        of the process."""
        _forget_moves(self._file)
        if self._schema_now(dbapi) == made:
            self._file.opened.ready.add(self._db_key)
            self._check_dates_once()

    async def _run_migrations(self, lock: _WriteLock, deadline: float) -> bool:
        """Apply the pending migrations, before the automatic changes and on their own.
        Whether there were any.

        Before: one that adds a column the dataclass already has would find it there.
        On their own: in a caller's transaction, a failed one could be committed in
        half.

        With foreign keys OFF, set before BEGIN since SQLite ignores the PRAGMA in a
        transaction: rebuilding a table as SQLite's documentation does (create, copy,
        DROP, rename) would delete the rows of every table that refers to it with ON
        DELETE CASCADE. `PRAGMA foreign_key_check` runs before the COMMIT: a migration
        that leaves a broken reference is rolled back.
        """
        if not self.migrations_dir.is_dir():
            return False
        migrations = _discover_migrations(self.migrations_dir)
        if not migrations:
            return False
        dbapi = lock.writer().dbapi
        if dbapi.execute("PRAGMA user_version").fetchone()[0] >= migrations[-1].version:
            return False
        if dbapi.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' LIMIT 1"
        ).fetchone() is None:
            return False        # a new database: schema init makes it at the last version
        off = dbapi
        off.execute("PRAGMA foreign_keys=OFF")
        try:
            async with _TransactionToTakeOver(lock, deadline) as (writer, dbapi):
                if dbapi is off:
                    applied = await self._migrate(writer, dbapi)
        finally:
            with contextlib.suppress(sqlite3.Error):
                off.execute("PRAGMA foreign_keys=ON")
        if dbapi is not off:
            # Another loop has closed the file as this one, stopped, waited to begin
            # (`_open_write`): the new connection has its foreign keys on.
            return await self._run_migrations(lock, deadline)
        if applied:
            # The other tables of the file look at themselves again, those
            # already in use too: an index a rebuild dropped stayed missing.
            with _db_state_guard:
                for db in list(self._file.users):
                    if db is not self:
                        db._schema_ready = False
                self._file.opened.ready.clear()
        return bool(applied)

    async def _migrate(self, writer: _Writer, dbapi: _WriterConnection) -> list[int]:
        """The versions applied, in the transaction that is open."""
        with _guarded(dbapi), writer.engine.begin() as conn:
            if conn.execute(text("PRAGMA foreign_keys")).scalar():
                raise RuntimeError("foreign keys still on: migrations not run")
            # Only new broken references fail the migrations, not those already
            # in the file. Nor does a key that refers to what cannot be referred
            # to ("foreign key mismatch"): a migration may be there to repair it.

            def _broken_keys() -> set | None:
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
            # SQLite itself refuses BEGIN/COMMIT/ROLLBACK meanwhile: through
            # `executescript()`, or the sqlite3 connection, a migration could
            # end the transaction, and run again at every start.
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
        return applied

    async def _init_schema_in_own_transaction(
        self, lock: _WriteLock, deadline: float,
    ) -> None:
        async with _TransactionToTakeOver(lock, deadline) as (writer, dbapi):
            with _guarded(dbapi), writer.connect() as own_conn:
                trans = own_conn.begin()
                try:
                    await self._init_or_migrate_schema(own_conn)
                    _still_open(dbapi, writer.dialect)
                    # In a thread: the first commit of a new file creates its WAL, and
                    # fsyncs it and the directory.
                    await _own_thread_to_the_end(_timed_fsync, self._file, trans.commit)
                except BaseException:
                    if trans.is_active:
                        trans.rollback()
                    raise

    async def _init_or_migrate_schema(self, conn: Connection) -> None:
        """Create the table, or add to it what the dataclass has gained; then report
        what still differs (`_check_schema_drift`).

        The columns before the indexes, which may refer to them.
        """
        table_exists = conn.execute(
            text("SELECT name FROM sqlite_master WHERE type='table' "
                 "AND name=:n COLLATE NOCASE"),        # as SQLite looks it up
            {"n": self.table_name},
        ).fetchone() is not None
        if not table_exists:
            # Read before the table is made, which is what ends it.
            db_is_empty = conn.execute(text(
                "SELECT 1 FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' LIMIT 1"
            )).fetchone() is None
            self._create_table(conn)
            if db_is_empty:
                self._leap_frog_migrations(conn)
            # Not for a new TABLE in an existing database: `user_version` is the
            # file's, and the other tables' migrations would never run.
            return

        # Existing table — retrofit missing columns. SQLite's ADD COLUMN
        # cannot enforce NOT NULL retroactively, so all retrofits are
        # NULL-able regardless of `required=True` on the dataclass.
        info = conn.execute(            # xinfo: the generated columns too
            text(f'PRAGMA table_xinfo("{self.table_name}")')
        )
        columns = info.fetchall()
        existing = {row[1].lower() for row in columns}
        # Values of a NewType or alias an older esuls wrote as JSON. Before the
        # new columns: those hold none. In a thread: the first time it reads
        # the column, the whole of it.
        with _db_state_guard:
            declared = list(self._metadata.tables.values())
        await _own_thread_to_the_end(_settle_old_json, conn, self._table, declared)
        self._settle_json_defaults(conn, {row[1].lower(): row[4] for row in columns})
        retrofit_names = self._add_missing_columns(conn, existing)
        # `create_all` skips a table that exists, its new indexes included.
        left_out = await self._ensure_indexes(conn)
        if left_out and self.strict_schema:
            raise RuntimeError(
                f"strict_schema=True: UNIQUE on {self.table_name} ({', '.join(left_out)}) "
                f"not enforced: the table holds duplicates. See the error above."
            )

        # Drift detection: surface mismatches the retrofit cannot fix.
        await self._check_schema_drift(conn, retrofit_names, await self._ensure_checks(conn))

    def _create_table(self, conn: Connection) -> None:
        """The table with its indexes, and those it refers to, parents first
        (`create_all` orders them, and leaves alone the ones already there): of a
        child made without its parent the first INSERT said "no such table"."""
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
            # Not every table of the file: another may be declared twice, and what
            # is here is the last declaration, perhaps without its constraints.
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

    def _leap_frog_migrations(self, conn: Connection) -> None:
        """In a new database the schema is at the latest version already:
        `user_version` says so, or the next start would apply migrations that
        match it (typically ADD COLUMN of a column the dataclass declares)."""
        if self.migrations_dir.is_dir():
            migs = _discover_migrations(self.migrations_dir)
            if migs:
                conn.execute(text(f"PRAGMA user_version = {int(migs[-1].version)}"))

    def _add_missing_columns(self, conn: Connection, existing: set[str]) -> set[str]:
        """The columns added: those declared and not among `existing`."""
        added = set()
        for col in self._table.columns:
            if col.name.lower() in existing:        # as SQLite compares them
                continue
            type_ddl = col.type.compile(dialect=conn.dialect)
            # Not through text(): a default with ":name" in it was a missing
            # parameter, and the table could not be opened.
            conn.exec_driver_sql(
                f'ALTER TABLE "{self.table_name}" '
                f'ADD COLUMN "{col.name}" {type_ddl}{self._default_sql(col, conn.dialect)}'
            )
            added.add(col.name)
        return added

    def _ready_on(self, conn: ConnLike, turn: bool = True) -> Awaitable[None]:
        """`_ensure_schema_initialized(conn)`, as an awaitable that costs
        nothing in the usual case: an esuls transaction on this file, with
        the table ready. A coroutine made and awaited at every write of a
        transaction is a good part of what esuls adds to SQLite there.

        With `turn`, nobody else uses the connection until the caller's next `await`;
        without, it is for `_on_conn` to wait."""
        if (self._schema_ready and conn.__class__ is _TransactionConn
                and conn.path == self._path_str):
            if not turn:
                return _DONE
            if conn.awaited:
                return conn.free()
            if monotonic() - _yielded.t <= _YIELD_EVERY:
                return _DONE
            # A step for the loop every `_YIELD_EVERY`, as `_ensure_open`
            # gives one: 10,000 save(conn=) held it 185 ms. Nothing else writes
            # meanwhile: the block holds the lock.
            return _a_step(conn)
        return self._ensure_schema_initialized(conn)

    def _check_same_file(self, conn: ConnLike) -> None:
        """`conn=` must be a connection to this AsyncDB's file. One of another
        file wrote this table, and its schema and migrations, into that file:
        SQLite cannot make two files one transaction."""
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

        Two AsyncDBs that declare one table differently (a model and a slimmer read
        model) replace each other in it. The instance that creates the table creates
        its own; `_ensure_indexes` adds the indexes of the others at their first use.
        """
        with _db_state_guard:
            current = self._metadata.tables.get(self.table_name)
            if current is not self._table:
                if current is not None:
                    self._metadata.remove(current)
                self._metadata._add_table(self._table.name, self._table.schema, self._table)
                self._file.owners[self.table_name] = self.schema_class
