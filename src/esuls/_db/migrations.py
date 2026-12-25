"""Migrations: the files of `migrations/`, and running them.
"""
import importlib.util
import re
import sqlite3
from collections.abc import Awaitable, Callable, Generator, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

from loguru import logger
from sqlalchemy import text
from sqlalchemy.engine import Connection, CursorResult

from .block import _AwaitableConn

if TYPE_CHECKING:
    from .block import ConnLike


# ─── schema versioning (tier 2): file-based migrations ────────────────────
#
# Convention: AsyncDB probes `<db_path>.parent / "migrations"` and applies
# any script whose `version` exceeds the live `PRAGMA user_version`.
# Migrations are plain Python modules:
#
#     # migrations/001_add_email.py
#     version = 1
#     description = "Add email column to users"
#
#     async def upgrade(conn):
#         await conn.execute(text("ALTER TABLE users ADD COLUMN email TEXT"))
#
# Validation rules:
#   - filenames match `NNN_*.py` where NNN is the version (zero-padded ok)
#   - versions start at 1 and form a contiguous sequence (no gaps, no dupes)
#   - each module defines `version: int`, `description: str`,
#     `async def upgrade(conn)`.
#
# Forward-only by design. We deliberately do NOT support `downgrade()`:
# automated schema rollbacks are dangerous in practice and tempt users
# to write reversible migrations that aren't actually reversible (e.g.
# SQLite can't DROP COLUMN before 3.35; backfilled data is often lost
# on rollback). For ad-hoc rollback, restore from backup or write a
# forward migration that undoes the change.

_MIGRATION_FILENAME = re.compile(r"^(\d+)_.+\.py$")
# A file that looks like a migration and is not one: refused, not skipped. A
# hyphen or a space in the name used to make it invisible, and a migration that
# does not run while the ones after it do is worse than none.
_LOOKS_LIKE_MIGRATION = re.compile(r"^\d")


@dataclass(frozen=True)
class _Migration:
    version: int
    description: str
    upgrade: Callable[[ConnLike], Awaitable[None]]
    source: Path


# Process-wide cache for migration modules: key is (abs path, mtime_ns).
# A file edit invalidates the cache automatically; same-file re-imports
# are reused. Stops `_ensure_engines()` from re-executing every migration
# module on every (instance, loop) — important for test suites that
# create many short-lived AsyncDBs against a shared migrations dir.
_migration_module_cache: dict[tuple[str, int], Any] = {}


def _load_migration_module(fp: Path) -> Any:
    """Import (or return cached) the migration module at `fp`.

    Cache key is (resolved path, mtime_ns). Editing the file produces a
    new key; identical re-imports are free. Any error from the module's
    top-level execution (`SyntaxError`, `ImportError`, anything raised
    at import time) is wrapped in a `RuntimeError` that points to the
    migration file by name — otherwise the traceback shows the synthetic
    `_esuls_migration_*` module name and the user has to dig.
    """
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
    """Load + sort + validate migration scripts in `migrations_dir`.

    Raises `ValueError` on gaps, duplicate versions, or invalid module
    structure. Returns an empty list if the directory has no matching
    files (an empty `migrations/` is not an error).
    """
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
    """Public introspection of migration files without opening a db.

    Returns one dict per migration with `version`, `description`, and
    `source` (filename). For "applied vs pending" status against a real
    db, instantiate AsyncDB and call `await db.list_migrations()`.
    """
    return [
        {
            "version": m.version,
            "description": m.description,
            "source": m.source.name,
        }
        for m in _discover_migrations(migrations_dir)
    ]


class _Ran:
    """A statement already executed, which may still be awaited.

    `conn.execute(...)` in a migration runs at once, awaited or not: without
    the `await` the coroutine never ran, the migration was stamped as applied
    and never did anything.
    """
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
    r"(?:\s+|--[^\n]*(?:\n|$)|/\*.*?\*/)*"
    r"(COMMIT|END|ROLLBACK(?!\s+(TRANSACTION\s+)?TO\b)|BEGIN)\b",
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
        if _ENDS_TRANSACTION.match(str(statement)):
            self._refuse(f"run {str(statement).split()[0].upper()}")

    def execute(self, statement: Any, *args: Any, **kwargs: Any) -> _Ran:
        self._check(statement)
        return _Ran(self._conn.execute(statement, *args, **kwargs))

    def exec_driver_sql(self, statement: Any, *args: Any, **kwargs: Any) -> _Ran:
        self._check(statement)
        return _Ran(self._conn.exec_driver_sql(statement, *args, **kwargs))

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
    """Apply all migrations whose `version` > current `PRAGMA user_version`.

    Runs inside the caller's transaction (`writer.begin()`), so a
    migration failure rolls back everything: the user_version stays at
    its pre-migration value and the data is untouched. Returns the list
    of applied versions for callers that want to log / verify.
    """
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
        # Migration files live in the SITE's repo and are written
        # `async def upgrade(conn): await conn.execute(...)`. They must keep
        # working untouched, so they get the awaitable adapter, never the
        # bare connection.
        await m.upgrade(_MigrationConn(conn))
        # PRAGMA user_version doesn't accept bound parameters; embed an
        # already-validated int directly.
        conn.execute(text(f"PRAGMA user_version = {int(m.version)}"))
        applied.append(m.version)
    return applied
