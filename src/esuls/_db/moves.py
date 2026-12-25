"""What writing a row does to the tables that refer to its own: whether it may take
long.
"""
import sqlite3
from collections.abc import Callable
from typing import TYPE_CHECKING

from .common import _quoted

if TYPE_CHECKING:
    from .files import _File


# A row deleted with more children than this goes in a thread.
_FEW_CHILDREN = 100


class _Moves:
    """What writing one row of a table does to the tables that refer to it:
    100,000 children gone by CASCADE held the loop 230 ms.

    Only to choose where a write runs. The schema may have changed since, by
    another process or a `DROP TABLE` of the block's: whatever fails here means
    "in the thread", and the write itself says what is wrong, if anything is.
    In 0.32.0 every delete on the parent of a table since dropped failed."""
    __slots__ = ("deleting", "probes", "columns", "stale")

    def __init__(self, deleting: bool, probes: tuple[str, ...], columns: frozenset[str],
                 stale: bool = False) -> None:
        self.deleting = deleting        # deleting it may move many rows...
        self.probes = probes            # ...only if one of these finds a row
        self.columns = columns          # changing these may; "": the primary key
        self.stale = stale              # to be asked again

    def by_delete(self, dbapi: sqlite3.Connection, key: Callable[[], tuple]) -> bool:
        if not self.deleting:
            return False
        try:
            return not self.probes or any(
                dbapi.execute(probe, key()).fetchone() is not None for probe in self.probes)
        except Exception:
            self.stale = True
            return True


_UNKNOWN_MOVES = _Moves(True, (), frozenset(("?",)), stale=True)


def _forget_moves(file: _File) -> None:
    """The file's schema has changed, or nobody here uses it any more."""
    known = file.opened.moves
    for table in list(known):
        gone = known.pop(table, None)
        if gone is not None:
            gone.stale = True           # for the instances that hold it


def _moves(
    dbapi: sqlite3.Connection, file: _File, table: str, above: tuple[str, ...] = (),
) -> _Moves:
    name = table.lower()
    known = file.opened.moves.get(name)
    if known is not None and not known.stale:
        return known
    if name in above:           # refers to itself, or to one that refers to it
        return _UNKNOWN_MOVES
    try:
        known = _look_for_moves(dbapi, file, table, (*above, name))
    except sqlite3.Error:
        return _UNKNOWN_MOVES
    file.opened.moves[name] = known
    return known


def _look_for_moves(
    dbapi: sqlite3.Connection, file: _File, table: str, above: tuple[str, ...],
) -> _Moves:
    probes, columns = [], set()
    many = ("CASCADE", "SET NULL", "SET DEFAULT")
    blind = dbapi.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'trigger' AND tbl_name = ? "
        "COLLATE NOCASE AND sql LIKE '%DELETE%'", (table,)).fetchone() is not None
    for child, of, to, on_update, on_delete, width in dbapi.execute(
        'SELECT m.name, f."from", f."to", f.on_update, f.on_delete, '
        "(SELECT count(*) FROM pragma_foreign_key_list(m.name) g WHERE g.id = f.id) "
        "FROM sqlite_master m, pragma_foreign_key_list(m.name) f "
        "WHERE m.type = 'table' AND f.\"table\" = ? COLLATE NOCASE", (table,)
    ).fetchall():
        # With no action one child is looked for: a scan, if by no index.
        scan = dbapi.execute(
            "SELECT 1 FROM pragma_index_list(?1) l, pragma_index_info(l.name) i "
            "WHERE i.seqno = 0 AND i.name = ?2 COLLATE NOCASE UNION ALL "
            "SELECT 1 FROM pragma_table_info(?1) WHERE pk = 1 AND name = ?2 COLLATE NOCASE",
            (child, of)).fetchone() is None
        if scan or on_update in many:
            columns.add((to or "").lower())
        if scan or on_delete in many:
            probes.append(f"SELECT 1 FROM {_quoted(child)} WHERE {_quoted(of)} = ? "
                          f"LIMIT 1 OFFSET {_FEW_CHILDREN}")
            # Countable: children found by an index, by the key of the row
            # deleted, that take none with them.
            blind = (blind or scan or width > 1 or not _is_key(dbapi, table, to)
                     or on_delete == "CASCADE" and _moves(dbapi, file, child, above).deleting)
    return _Moves(blind or bool(probes), () if blind else tuple(probes), frozenset(columns))


def _is_key(dbapi: sqlite3.Connection, table: str, column: str | None) -> bool:
    keys = [r[1].lower() for r in dbapi.execute(f"PRAGMA table_info({_quoted(table)})") if r[5]]
    return len(keys) == 1 and (column is None or column.lower() == keys[0])
