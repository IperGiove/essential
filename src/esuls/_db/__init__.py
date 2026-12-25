"""The parts of `esuls.db_cli`, which is what programs import.

Lowest first: a part uses only the ones above it.

  common        types and names: unions, aliases, identifiers, `utcnow`
  errors        which of SQLite's errors are transient, and how they are wrapped
  threads       the writer thread, waiting for a thread to its end, steps for the loop
  state         the event loops, and what the running code is part of
  values        column types: dates, Enum, UUID, bytes
  decimals      Decimal: stored as text, compared and computed as numbers
  json_values   lists, dicts and dataclasses, stored as JSON
  tables        a dataclass as a table; the CHECKs and defaults of an existing one
  connections   the readers of a file, an event loop's writer, their PRAGMAs, BEGIN
  old_json      values written by older versions, and their conversion
  fsync         durable commits, slow disks
  turns         the queue among event loops and processes
  locks         an event loop's lock and writer, and the wait for the file
  checkpoints   the WAL copied back into the file, in a thread
  block         the connection of a `transaction()`
  moves         what a write does to the tables that refer to its own
  statements    statements compiled once per shape
  writes        point writes, run at once or committed in groups
  files         what the process, and each event loop, keeps of a file
  fork          what a forked child must not touch
  migrations    the files of `migrations/`
  models        `BaseModel`, `IdModel` and the others

and `AsyncDB`, by what its methods are for, each part a class that inherits those
it uses:

  core          the constructor, and the state all of them work on
  filters       column names, operators, WHERE
  locked        write transactions, once the lock and the file are had
  stored        values written by older versions, rewritten in the background
  drift         CHECKs, indexes, defaults and columns of an existing table
  schema        the table made and migrated before its first use
  lifecycle     opening and closing the file, checkpoints asked for
  transactions  `transaction()`
  reading       get, find, count, aggregate, stream
  writing       save, update, delete, one row or many
  asyncdb       the class programs use
"""
from . import (
    asyncdb,
    block,
    checkpoints,
    common,
    connections,
    core,
    decimals,
    drift,
    errors,
    files,
    filters,
    fork,
    fsync,
    json_values,
    lifecycle,
    locked,
    locks,
    migrations,
    models,
    moves,
    old_json,
    reading,
    schema,
    state,
    statements,
    stored,
    tables,
    threads,
    transactions,
    turns,
    values,
    writes,
    writing,
)

PARTS = (
    common, errors, threads, state, values, decimals, json_values, tables, connections,
    old_json, fsync, turns, locks, checkpoints, block, moves, statements, writes, files, fork,
    migrations, models, core, filters, locked, stored, drift, schema, lifecycle,
    transactions, reading, writing, asyncdb,
)
