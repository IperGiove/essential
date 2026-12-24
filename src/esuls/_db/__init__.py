"""The parts of `esuls.db_cli`, which is what programs import.

Lowest first: a part uses only the ones above it.

  common        types and names: unions, aliases, identifiers, `utcnow`
  errors        which of SQLite's errors are transient, and how they are wrapped
  threads       the writer thread, waiting for a thread to its end, steps for the loop
  state         the event loops, and what the running code is part of
  values        column types: Decimal, dates, Enum, UUID, JSON
  tables        a dataclass as a table; the CHECKs and defaults of an existing one
  connections   the two engines of a file, their PRAGMAs, BEGIN and ROLLBACK
  old_json      values written by older versions, and their conversion
  fsync         durable commits, slow disks
  turns         the queue among processes
  locks         the turn among event loops, and the wait for the file
  checkpoints   the WAL copied back into the file, in a thread
  block         the connection of a `transaction()`
  moves         what a write does to the tables that refer to its own
  writes        statements compiled once, writes committed in groups
  files         what the process, and each event loop, keeps of a file
  fork          what a forked child must not touch
  migrations    the files of `migrations/`
  models        `BaseModel`, `IdModel` and the others

and `AsyncDB`, by what its methods are for:

  filters, schema, lifecycle, transactions, reading, writing, asyncdb
"""
from . import (
    common, errors, threads, state, values, tables, connections, old_json, fsync, turns,
    locks, checkpoints, block, moves, writes, files, fork, migrations, models,
    filters, schema, lifecycle, transactions, reading, writing, asyncdb,
)

PARTS = (
    common, errors, threads, state, values, tables, connections, old_json, fsync, turns,
    locks, checkpoints, block, moves, writes, files, fork, migrations, models,
    filters, schema, lifecycle, transactions, reading, writing, asyncdb,
)
