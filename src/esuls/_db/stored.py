"""`AsyncDB`: values an older esuls, or a process of one, stored otherwise.
"""
import asyncio
import contextvars
import weakref

import sqlalchemy.exc as sa_exc
from loguru import logger
from sqlalchemy.engine import Connection

from .connections import _dbapi_of
from .locked import _LockedWrites
from .models import SchemaType
from .old_json import _aliases_of, _convert_old_json, _keys_and_triggers_off, _Look, _old_json_where
from .values import _UTC_TEXT_GLOB, _in_utc_text, _UTCDateTimeDecorator

_HOW = "https://github.com/IperGiove/essential/blob/main/docs/db.md#from-0350"


class _StoredValues(_LockedWrites[SchemaType]):
    """A table's values, looked at once per process and rewritten if need be."""

    def _check_dates_once(self) -> None:
        """Start `_fix_stored_values`, once per process and table, from
        whichever path made the table ready: started only on the normal one, it
        never ran where a table's first use was inside a transaction."""
        opened, table = self._file.opened, self.table_name
        if self._reader is None or table in opened.dates_checked or not self._fixable_columns():
            return              # not open: `_opened` calls again
        loop = asyncio.get_running_loop()
        ref = opened.dates_tasks.get(table)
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
        opened.dates_tasks[table] = weakref.ref(self._datetimes_fixed)

    def _fixable_columns(self) -> list[tuple[str, str]]:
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
        """Rewrite the values an older esuls, or a process of one, stored otherwise:
        dates with an offset other than UTC, the JSON text of a NewType or alias.

        In the background, once per process and table: looking costs ~150 ms per
        million rows and column. The look is a read, in a thread; only values to
        rewrite, if any, take the write lock. Returns how many were rewritten.
        """
        opened, table = self._file.opened, self.table_name
        look = None
        try:
            fixable = self._fixable_columns()

            def _wrong(c: str, kind: str) -> str:
                if kind == "datetime":
                    return f"(typeof(\"{c}\") = 'text' AND \"{c}\" NOT GLOB '{_UTC_TEXT_GLOB}')"
                return f"({_old_json_where(c, kind)})"

            def _stale(where: str) -> str:
                # Whether an index has values that no row has: 0.32 to 0.35 changed a
                # default without the rows that read it. Seen if SQLite reads that index.
                count = f'(SELECT count(*) FROM "{table}" {{}} WHERE {where})'
                return f"SELECT {count.format('')} <> {count.format('NOT INDEXED')}"

            look = opened.dates_looks.get(table)
            if look is None:
                look = opened.dates_looks[table] = _Look(self._path_str, [
                    ((c, kind), f'SELECT 1 FROM "{table}" WHERE {_wrong(c, kind)} LIMIT 1',
                     _stale(_wrong(c, kind)))
                    for c, kind in fixable
                ])
            # Without a wait if it is over: in a loop about to end there is
            # one step for this task, and the rewrite below finishes once begun.
            found = (look.found.result() if look.found.done()
                     else await asyncio.wrap_future(look.found))
            if look.stopped:            # closed: a rewrite would open it again
                return 0
            if not found:
                opened.dates_checked.add(table)
                opened.dates_looks.pop(table, None)
                return 0

            def _rewrite(conn: Connection) -> int:
                # In SQL, a row at a time: a value a UNIQUE index holds already
                # stopped the whole table at every start, and a column of the
                # user's named rowid got every row the same date.
                dbapi = _dbapi_of(conn)
                dbapi.create_function("esuls_utc", 1, lambda v: _in_utc_text(v) or v)
                done = 0
                if any(stale for _, stale in found):
                    try:
                        conn.exec_driver_sql(f'REINDEX "{table}"')
                        logger.info(f"{table}: its indexes had values that no row has, after esuls "
                                    f"0.32 to 0.35 changed a default; made again")
                    except sa_exc.IntegrityError as e:
                        raise RuntimeError(
                            f"an index is not as its table, and REINDEX fails: {e.orig}. See "
                            f"{_HOW}") from e
                with _keys_and_triggers_off(dbapi):
                    for (c, kind), _ in found:
                        if kind == "datetime":
                            done += conn.exec_driver_sql(
                                f'UPDATE OR IGNORE "{table}" SET "{c}" = esuls_utc("{c}") '
                                f'WHERE {_wrong(c, kind)} AND esuls_utc("{c}") IS NOT "{c}"'
                            ).rowcount
                    aliases = _aliases_of(self._table)
                    done += _convert_old_json(
                        conn, {(table.lower(), c.lower()): aliases[c]
                               for (c, kind), _ in found if kind != "datetime"})
                return done

            done = await self._locked_write(_rewrite, in_thread=True)
            if not look.stopped:
                opened.dates_checked.add(table)
            opened.dates_looks.pop(table, None)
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
            opened.dates_checked.add(table)            # not at every call
            opened.dates_looks.pop(table, None)
            logger.warning(f"{self.table_name}: stored values not checked: {e}")
            return 0
        except BaseException:
            # Its loop ends: the next use, in another one, goes on from here.
            self._schema_ready = False
            raise
