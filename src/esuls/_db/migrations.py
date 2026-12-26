"""Migrations: the files of `migrations/`, and running them.
"""
import importlib.util
import re
import sqlite3
from collections.abc import Awaitable, Callable, Generator, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

from loguru import logger
from sqlalchemy import text
from sqlalchemy.engine import Connection, CursorResult

from .block import ConnLike, _AwaitableConn, _read_at_once
from .connections import _BEFORE_SQL

# ─── file-based migrations ───────────────────────────────────────────────
#
# In `<db_path>.parent / "migrations"`, each applied if its `version` is over the live
# `PRAGMA user_version`:
#
#     # migrations/001_add_email.py
#     version = 1
#     description = "Add email column to users"
#
#     async def upgrade(conn):
#         await conn.execute(text("ALTER TABLE users ADD COLUMN email TEXT"))
#
# The versions start at 1, without gaps or duplicates, and match the file names. There
# is no `downgrade()`: data dropped by a migration does not come back with it. Restore a
# backup, or write a migration that undoes the change.

_MIGRATION_FILENAME = re.compile(r"^(\d+)_.+\.py$")
# A file that looks like a migration and is not one (a hyphen or a space in the
# name): refused, not skipped, or the ones after it would run without it.
_LOOKS_LIKE_MIGRATION = re.compile(r"^\d")


@dataclass(frozen=True)
class _Migration:
    version: int
    description: str
    upgrade: Callable[[ConnLike], Awaitable[None]]
    source: Path


# The modules already loaded, by absolute path and mtime: loaded once, however many
# AsyncDBs look at the folder, and again if the file changes.
_migration_module_cache: dict[tuple[str, int], Any] = {}


def _load_migration_module(fp: Path) -> Any:
    """The migration module at `fp`, loaded once (`_migration_module_cache`). Whatever
    it raises becomes a `RuntimeError` that names the file."""
    stat = fp.stat()
    key = (str(fp.resolve()), stat.st_mtime_ns)
    module = _migration_module_cache.get(key)
    if module is not None:
        return module
    # Include the mtime in the synthetic module name so a re-imported
    # edited file doesn't collide in sys.modules with its prior version.
    mod_name = f"_esuls_migration_{fp.stem}_{stat.st_mtime_ns}"
    spec = importlib.util.spec_from_file_location(mod_name, fp)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load migration spec: {fp.name}")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as e:
        raise RuntimeError(
            f"failed to load migration {fp.name}: {type(e).__name__}: {e}"
        ) from e
    _migration_module_cache[key] = module
    return module


def _discover_migrations(migrations_dir: Path) -> list[_Migration]:
    """The migrations in the folder, in order. `ValueError` for gaps, duplicate
    versions, or a module without what it needs. No files is no error."""
    candidates = sorted(
        p for p in migrations_dir.glob("*.py")
        if _MIGRATION_FILENAME.match(p.name)
    )
    strays = sorted(
        p.name for p in migrations_dir.glob("*.py")
        if _LOOKS_LIKE_MIGRATION.match(p.name) and not _MIGRATION_FILENAME.match(p.name)
    )
    if strays:
        raise ValueError(
            f"{migrations_dir}: {strays} look like migrations but are not named "
            f"NNN_name.py, so they would never run"
        )
    migrations: list[_Migration] = []
    for fp in candidates:
        module = _load_migration_module(fp)

        version = getattr(module, "version", None)
        if not isinstance(version, int) or version < 1:
            raise ValueError(
                f"{fp}: `version` must be a positive int, got {version!r}"
            )
        description = getattr(module, "description", "")
        upgrade = getattr(module, "upgrade", None)
        if not callable(upgrade):
            raise ValueError(f"{fp}: missing `async def upgrade(conn)`")
        # Any `downgrade` defined in the module is ignored — forward-only.
        migrations.append(_Migration(
            version=version,
            description=str(description),
            upgrade=upgrade,
            source=fp,
        ))

    migrations.sort(key=lambda m: m.version)
    seen: set[int] = set()
    for m in migrations:
        if m.version in seen:
            raise ValueError(
                f"duplicate migration version {m.version} in {migrations_dir}"
            )
        seen.add(m.version)
    if migrations:
        if migrations[0].version != 1:
            raise ValueError(
                f"migrations must start at version 1; first is {migrations[0].version}"
            )
        for prev, curr in zip(migrations, migrations[1:]):
            if curr.version != prev.version + 1:
                raise ValueError(
                    f"migration version gap: {prev.version} → {curr.version} "
                    f"(expected {prev.version + 1})"
                )
    return migrations


def discover_migrations(migrations_dir: Path) -> list[dict[str, Any]]:
    """The migrations in a folder, without opening a db: `version`, `description` and
    `source` of each. Which are applied: `await db.list_migrations()`."""
    return [
        {
            "version": m.version,
            "description": m.description,
            "source": m.source.name,
        }
        for m in _discover_migrations(migrations_dir)
    ]


class _Ran:
    """A statement already executed, which may still be awaited: in a migration
    `conn.execute(...)` runs at once, so a forgotten `await` does not skip it."""
    __slots__ = ("result",)

    def __init__(self, result: CursorResult[Any]) -> None:
        self.result = result

    def __await__(self) -> Generator[Any, None, CursorResult[Any]]:
        if False:
            yield
        return self.result

    def __iter__(self) -> Iterator[Any]:
        return iter(self.result)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.result, name)


_ENDS_TRANSACTION = re.compile(
    _BEFORE_SQL + r"(COMMIT|END|ROLLBACK(?!\s+(TRANSACTION\s+)?TO\b)|BEGIN)\b",
    re.IGNORECASE | re.DOTALL,
)


def _no_transaction_end(action: int, *_: Any) -> int:
    """SQLite authorizer for migrations: no BEGIN, COMMIT, END or ROLLBACK
    (savepoints, a ROLLBACK TO included, are another action and pass)."""
    return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_TRANSACTION else sqlite3.SQLITE_OK


class _MigrationConn(_AwaitableConn):
    """The connection `upgrade(conn)` gets: inside esuls's transaction, which
    it may not end. `await conn.commit()` committed half of the migration and
    left `user_version` behind, so the migration ran again at every request of
    the process."""

    __slots__ = ()

    @staticmethod
    def _refuse(what: str) -> NoReturn:
        raise RuntimeError(
            f"a migration runs inside esuls's transaction and may not {what}: "
            f"esuls commits it, with PRAGMA user_version, when upgrade() returns"
        )

    def _check(self, statement: Any) -> None:
        if (found := _ENDS_TRANSACTION.match(str(statement))) is not None:
            self._refuse(f"run {found[1].upper()}")

    def execute(self, statement: Any, *args: Any, **kwargs: Any) -> _Ran:
        self._check(statement)
        return _Ran(_read_at_once(self._conn.execute(statement, *args, **kwargs)))

    def exec_driver_sql(self, statement: Any, *args: Any, **kwargs: Any) -> _Ran:
        self._check(statement)
        return _Ran(_read_at_once(self._conn.exec_driver_sql(statement, *args, **kwargs)))

    def commit(self) -> NoReturn:
        self._refuse("commit")

    def rollback(self) -> NoReturn:
        self._refuse("roll back")

    def begin(self) -> NoReturn:
        self._refuse("begin a transaction")

    def close(self) -> NoReturn:
        self._refuse("close the connection")


async def _apply_pending_migrations(
    conn: Connection, migrations_dir: Path
) -> list[int]:
    """Apply the pending migrations, inside the caller's transaction: if one fails,
    nothing of them stays. Returns the versions applied."""
    if not migrations_dir.is_dir():
        return []
    migrations = _discover_migrations(migrations_dir)
    if not migrations:
        return []
    current = (conn.execute(text("PRAGMA user_version"))).scalar() or 0
    applied: list[int] = []
    for m in migrations:
        if m.version <= current:
            continue
        logger.info(
            f"applying migration {m.version}: {m.description} ({m.source.name})"
        )
        # Written `await conn.execute(...)`, in files of other repositories.
        await m.upgrade(_MigrationConn(conn))
        # PRAGMA user_version doesn't accept bound parameters; embed an
        # already-validated int directly.
        conn.execute(text(f"PRAGMA user_version = {int(m.version)}"))
        applied.append(m.version)
    return applied
