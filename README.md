# esuls

A Python utility library for async database operations, HTTP requests, and parallel execution utilities.

## Features

- **AsyncDB** - Type-safe async SQLite with dataclass schemas
- **Async HTTP client** - High-performance HTTP client with retry logic and connection pooling
- **Parallel utilities** - Async parallel execution with concurrency control
- **CloudFlare bypass** - curl-cffi integration for bypassing protections

## Installation

```bash
# With pip
pip install esuls

# With uv
uv pip install esuls
```

Python 3.14.7 or later. Prefer uv's own builds (`uv venv --python 3.14.7
--managed-python`): they carry SQLite 3.53.1 with them, while a distribution's
Python uses the system's SQLite, and up to 3.51.2 that one can, very rarely,
corrupt a database ([the WAL-reset bug](https://sqlite.org/wal.html#walresetbug)).
Check with `python -c "import sqlite3; print(sqlite3.sqlite_version)"`.

## Usage

### Parallel Execution

```python
import asyncio
from esuls import run_parallel

async def fetch_data(id):
    await asyncio.sleep(1)
    return f"Data {id}"

async def main():
    # Run multiple async functions in parallel with concurrency limit
    results = await run_parallel(
        lambda: fetch_data(1),
        lambda: fetch_data(2),
        lambda: fetch_data(3),
        limit=20  # Max concurrent tasks
    )
    print(results)

asyncio.run(main())
```

Each task is a coroutine (`fetch_data(1)`) or a function without arguments that
returns one (`lambda: fetch_data(1)`). A function is called only when its task
gets a place, so with `limit=20` only 20 coroutines exist at a time, however
many tasks there are. Results come back in the order of the tasks; an
exception comes back in its place, unless `return_exceptions=False`: then the
first one is raised at once, and no other task starts.

### Database Client (AsyncDB)

Built on SQLAlchemy 2.0 Core async. Dataclass-as-schema ergonomics; SQLite
behind the scenes with a tuned PRAGMA set (WAL, foreign_keys=ON, mmap_size,
temp_store=MEMORY, wal_autocheckpoint). Per file, a 4-connection reader pool
for concurrent WAL reads, and one writer connection for each event loop, whose
tasks take turns on it.

```python
import asyncio
from dataclasses import dataclass, field
from esuls import AsyncDB, BaseModel

@dataclass
class User(BaseModel):                          # id + created_at + updated_at, all UTC
    name: str = field(default="", metadata={"index": True})
    email: str = field(default="", metadata={"unique": True})
    age: int = 0

async def main():
    db = AsyncDB("users.db", "users", User)

    # Single upsert: by primary key, or by a unique column with on_conflict.
    # A database error returns False and is logged; skip_errors=False raises it.
    await db.save(User(name="Alice", email="alice@example.com", age=30), on_conflict="email")

    # Both or neither: inside a transaction, write with conn=; an error
    # leaves the block and rolls everything back.
    async with db.transaction() as conn:
        await db.save(User(name="Dana", email="dana@example.com"), conn=conn, on_conflict="email")
        await db.update_fields("some-uuid", age=31, conn=conn)

    # Atomic batch — one round-trip, fail-fast on any bad item.
    await db.save_batch([
        User(name="Bob",     email="bob@example.com",     age=25),
        User(name="Charlie", email="charlie@example.com", age=35),
    ], on_conflict="email")

    # Best-effort batch — per-item loop, log+skip rotten items.
    await db.save_each([User(name="x", email=""), User(name="y", email="z@e.com")])

    # Queries.
    results = await db.find(name="Alice")
    adults  = await db.find(age__gte=18, order_by="-age")
    count   = await db.count(age__gte=18)
    user    = await db.get_by_id("some-uuid")

    # Bulk updates / deletes (both require at least one filter).
    n = await db.update_many({"age": 31}, email="alice@example.com")
    n = await db.delete_many(age__lt=18)

    # Aggregations: count / count_distinct / sum / avg / min / max + GROUP BY + HAVING.
    by_age = await db.aggregate(
        group_by="age",
        count=True, count_distinct="email",
        having={"count__gte": 2},
        order_by="-count",
    )

    # Stream big result sets without materialising in memory.
    async for u in db.stream(order_by="created_at", batch_size=500):
        print(u.name)

    # Project specific columns (returns List[dict], not List[User]).
    rows = await db.find_columns(["id", "email"], age__gte=18)

    # Always close: PRAGMA optimize + wal_checkpoint(TRUNCATE) on exit.
    await db.close()

asyncio.run(main())
```

**Query operators** (suffix on filter kwargs, e.g. `age__gte=18`):
- `eq` (default), `neq`, `gt`, `gte`, `lt`, `lte`
- `like` — SQL `LIKE`
- `in`, `not_in` — pass any iterable
- `is_null=True/False`, `not_null=True/False`
- `between=(lo, hi)` — inclusive

`HAVING` in `aggregate()` accepts the same suffixes — but on alias names
(`count`, `count_distinct_<col>`, `sum_<col>`, …), not raw columns.

#### Schema base classes

Pick the base class that matches the table's needs:

| Base | Primary key | Timestamps | Use for |
|---|---|---|---|
| `IdModel` | `str` (UUID4) | — | Cache / lookup tables — no `created_at`/`updated_at` columns |
| `IntIdModel` | `int` autoincrement | — | High-throughput tables where UUID string PK fragments the B-tree |
| `TimestampedModel` | `str` (UUID4) | `created_at` + `updated_at` (UTC) | The default — same as `BaseModel` alias |
| `TimestampedIntModel` | `int` autoincrement | `created_at` + `updated_at` (UTC) | Combines int PK perf + auto-managed timestamps |

`BaseModel` is a backward-compat alias for `TimestampedModel`. Timestamps
use the public `utcnow()` clock (always timezone-aware UTC).

#### How values are stored and compared

- `Decimal` is stored as its text, so no digit is lost, and compared as a
  number: filters, `order_by`, `group_by`, min/max, `having` and
  `col("amount") + 1` work on the value (9.5 equals 9.50); a sum is exact, and
  so is an average whose quotient ends (one third is rounded). An index on a Decimal column cannot serve those comparisons: a filter
  on it reads the table, in a thread.
- `datetime` is stored in UTC, whatever zone the value or the filter is in, and
  read back in UTC. Rows an older version stored with another offset are
  rewritten in UTC once, in the background. A `time` with an offset is stored
  as it is, offset included, and compared by what the clock shows: right between
  times with the same offset, not between different ones.
- A `UUID` field takes a UUID or the text of one; other text is refused when
  written (`ValueError`). Text is stored as it is given: in capitals, or without its
  dashes, it is not equal to `str()` of the same UUID.
- An `Enum` stores its values; a value the enum does not have is refused when
  written (`ValueError`). One whose values are ints compares as numbers, also
  when it is not an `IntEnum`.
- `NewType` and `type X = ...` aliases are stored as the type they stand for;
  `int | float` as a number. Up to 0.28 an alias over anything but a number was
  JSON (`Money = NewType("Money", Decimal)` held `"9.50"`, compared as text):
  the first use of a table rewrites such columns, under the write lock (~7 s
  for 300,000 rows of three), in every table declared on the file and in the
  columns foreign keys tie to them. Which columns may still hold that JSON is
  kept in the file, in a small table named `_esuls_old_json`, so none is
  rewritten twice. A value the type cannot read stays, and reads as its text. A
  background check rewrites rows an older process writes afterwards — except
  for an alias over `str`, whose values cannot tell. Upgrade every process of a
  file together.
- Lists, dicts, tuples and dataclasses are JSON, and come back as their
  annotation says: `List[Decimal]` as Decimals, `Tuple[Decimal, date]` as a list
  of a Decimal and a date, a nested dataclass as itself, `Dict[date, int]` with
  dates for keys. `like` on a JSON column matches its text.
- `update_fields(id, n=db.col("n") + 1)` takes SQL expressions, as
  `update_many` does.
- A `float` NaN is stored as NULL, SQLite has none, and comes back as None; in a
  field with no default and not Optional, so NOT NULL, it is an error. Infinity
  is kept.
- `save(..., on_conflict="email")` updates the existing row and keeps its id.
- A column named like a keyword of the method (`max_retries`, `conn`, `limit`)
  is filtered with `name__eq=...`; the write methods take `max_retries=` and a
  `conn=` that is no connection as the column.

#### File-based migrations

Drop `NNN_*.py` scripts next to the db file under `migrations/`. Each
exports `version`, `description`, and `async def upgrade(conn)`:

```python
# my_app/migrations/001_add_email_index.py
from sqlalchemy import text

version = 1
description = "Index users.email for login lookup"

async def upgrade(conn):
    await conn.execute(text("CREATE INDEX idx_users_email ON users(email)"))
```

AsyncDB picks them up on the file's first use, before anything else, and
applies the pending ones in one transaction of their own, stamping
`PRAGMA user_version` with it. Foreign keys are off while they run (SQLite's
recipe for rebuilding a table: create the new one, copy, drop, rename) and
`PRAGMA foreign_key_check` runs before the COMMIT: a migration that leaves a
broken reference is rolled back. A migration may not commit, roll back or begin
a transaction itself; `conn.execute(...)` runs whether it is awaited or not.
Every `NNN_*.py` file is a migration, and a `.py` file starting with a digit that
is not named so is an error. Migrations never run inside a caller's
`transaction()`. Fresh databases leap-frog to the latest version (the
dataclass already represents the post-migration state). Migrations are
forward-only.

After the migrations, the table is checked against the dataclass: missing
columns are added (with the field's default, when it is a constant, for the
rows already there), missing indexes created, missing CHECKs added (with
SQLite 3.53 or newer, and if no row breaks them), and what only a rebuild can
change is reported — a type, a foreign key, NOT NULL, a CHECK elsewhere, a
column the dataclass no longer has. `strict_schema=True` makes those reports
errors.

```python
# Inspect without opening a db:
from esuls import discover_migrations
print(discover_migrations(Path("my_app/migrations")))

# Inspect with applied/pending status, in a coroutine:
print(await db.list_migrations())
```

#### Concurrency model

- Each event loop writes on a connection of its own, behind an `asyncio.Lock`.
  Two loops of one process, in two threads, are to each other what two processes
  are: they queue for the file in the same way, and nothing one leaves halfway
  touches the other. A loop that ends leaves its connection to the next one, so
  that an `asyncio.run()` per write does not open it each time; one that ends in
  the middle of a write is rolled back, and its connection closed, the next time
  the process uses esuls from another loop. Until then the file stays locked for
  other processes: end a loop with `asyncio.run()`, which cancels its tasks.
  It turns a Ctrl-C into a cancellation too. With `loop.run_until_complete()`
  Python raises it wherever the code is, and a lock of that loop may be left
  held: do not go on with the loop, close it.
- Inside `transaction()` every write to the same file goes through `conn=conn`.
  A write without it, from the block's own task, would wait for the block
  forever: it raises `RuntimeError` at once. A table used for the first time
  inside the block (a read of another table, say) prepares its schema in the
  block's transaction.
- The tasks of a block (`gather`, `create_task`) take turns on its connection, a
  statement at a time: beside a batch that runs in the thread, the others wait.
  `conn.commit()` meanwhile raises. The block's end waits for a statement under
  way; what a task has not started by then is refused. A savepoint
  (`conn.begin_nested()`) is of the connection, not of the task: what other tasks
  write before its rollback goes with it.
- Waiting for ANOTHER process's write lock (more uvicorn workers, a cron
  job) happens on the event loop, not inside SQLite: the worker keeps
  serving everything else meanwhile. The wait gives up 30 s after the call
  with "database is locked", however many writes of this process were
  queued before it.
- A process that has the turn, or the next place in line, and does not run
  (its loop busy, or the process stopped: Ctrl-Z, a paused container) cannot
  hand it over; the others find out in 20 ms (0.3 s if two are stopped, one with
  each), then queue without it. Stopped INSIDE a transaction it holds SQLite's own lock, and everybody waits.
- On 64-bit Linux the processes and loops writing to a file queue for it in order
  of arrival, asleep in the kernel until their turn (two locks on the `-wal`
  file). One that writes without a pause goes on for 4 ms, then lets the next one
  in: with N of them a write waits up to about N-1 times that. Elsewhere, and
  against programs that do not queue, such as the `sqlite3` shell, a writer tries
  again after a pause.
- Point writes — `save`, `update_fields`, `delete` — run a statement
  compiled once per shape on the raw sqlite3 connection (~10x less CPU than
  going through SQLAlchemy's compiler each time). Errors are still
  SQLAlchemy's (`IntegrityError`, `OperationalError`, `StatementError`);
  `save()` returns False for them instead, unless called with
  `skip_errors=False`.
  Inside `transaction()` they do the same with `conn=`, until the block uses
  the connection for anything else (`execute(text(...))`, a batch): then
  SQLAlchemy takes over the same transaction, at about twice the time.
- Group commit: a point write that finds the writer busy queues, and
  everything queued for the file meanwhile is committed as ONE transaction.
  Each write runs in its own SAVEPOINT, so a constraint violation fails that
  write alone; a failed COMMIT fails the whole group. A write returns only
  after its COMMIT. With the writer free nothing queues.
- `AsyncDB(..., synchronous="FULL")`: a write returns only once it is on
  disk, so a power cut cannot lose writes already reported committed (the
  default, `"NORMAL"`, can lose the last ones; both stay consistent). The
  commits do not fsync one by one: each caller waits for one fsync of the
  WAL, run in a thread after the write lock is released and shared by every
  commit that finished before it started. Transactions still commit one at
  a time, so what a transaction sees is unchanged; for the length of that
  fsync, readers can already see a commit that is not on disk yet. All
  AsyncDBs on one file must agree, before the file's first use.
- WAL checkpoints run in a thread, not inside a COMMIT on the event loop, each
  time the WAL reaches 4000 pages (~16 MB). Writers, of this and every other
  process, wait while one runs (~10-30 ms); reads and the event loop do not.
  Nobody writing meanwhile is what lets the WAL start over: it stays about
  that long however many processes write, unless some read is always under way:
  one left open, or short ones that overlap without a pause. `close()` runs its
  final checkpoint in a thread too.
- Under `"NORMAL"` the WAL is also fsynced every 1000 pages, in a thread and
  with nobody waiting. A power cut undoes what was committed after the last
  fsync: under full load up to a thousand or two `save()`s (5,000 measured from 64
  tasks at once, and more if the disk's fsync is slow), with little to write
  whatever Linux had not flushed by itself yet (~30 s by default). A process
  that dies, `kill -9` included, loses nothing in either mode. Copying a
  database in use means copying its `-wal` too, or using SQLite's backup.
- What may read or write many rows runs in a thread, where the rows also
  become objects; the rest on the event loop. On the loop: an equality on a
  unique column or the primary key (`id=`, `email=`, an `__in` of up to 1000
  values), an equality on another index, with nothing else, and a LIMIT of up
  to 1000, `count` and `exists` with that one filter, and a LIMIT (plus OFFSET)
  of up to 1000 with nothing to test row by row and at most one ORDER BY column,
  indexed. In a thread: a range, a second filter or ORDER BY column, an
  unindexed one, a long LIMIT or OFFSET, batches,
  `update_many` / `delete_many` that may touch many rows, and inside
  `transaction()` a `conn=` batch of more than 1000 rows, `save_each` of more
  than 10, and a COMMIT after more than 1000 changed rows. Also a `delete` that
  takes more than 100 rows of other tables with it (`on_delete="CASCADE"`).
  `await conn.execute(...)` runs on the loop, whatever it reads, and does not
  suspend: for a long scan use `find`, `update_many` or `stream()`. In a block that
  writes, and in a migration, its rows are read there and then, so what the block does
  next does not change them; `execution_options={"yield_per": 1000}` reads them little by
  little. A long run of
  inline calls (`for x in xs: await db.save(x)`, with or without `conn=`)
  gives the loop a step every 10 ms.
- `get_by_id`, `find`, `find_one`, `count` and `exists` with plain
  comparisons, `like`, `between` or null tests run a SELECT compiled once per
  shape of the call on the raw sqlite3 connection, with SQLAlchemy's own type
  conversions: the same rows, at 1.5-1.9 times what the same SELECT costs in
  `sqlite3` (the rest is mostly making the objects). `__in`, `None` values,
  column comparisons go through SQLAlchemy as before.
- Reads keep 4 connections open — true concurrent reads under WAL — and open
  more when more `stream()`s or read-only transactions run at once, instead of
  waiting for one. `transaction(read_only=True)` reads one snapshot and
  refuses writes.
- Forking: SQLite cannot be used across a `fork()`. `close()` every AsyncDB
  before forking workers (gunicorn `--preload`, multiprocessing with
  "fork"), or start them with "spawn"; a child that finds a file the parent
  had open raises `RuntimeError` instead of losing what it writes. The same if the
  parent had it open with `sqlite3`, or a read was still running: one given up by a
  timeout, or a `stream()`, keeps the file open after `close()` until it ends.
  A child forked while another thread is inside SQLite, on any file and with any
  library, may find SQLite blocked for good: its first use of an AsyncDB raises
  `RuntimeError` after 30 s, and the next ones at once.
- A write cancelled while its COMMIT runs (`task.cancel()`, `asyncio.timeout`)
  raises `CancelledError` or `TimeoutError`, and may be in the file all the same:
  whole, never in part. As with `sqlite3` in a thread, only the file tells;
  before trying again, look, or make the write one that can be repeated (a key
  of your own, `on_conflict`).
- A cancellation that finds a write of a `transaction()` done, as the loop gets its
  step, is raised at the next write of the block, at the COMMIT, or where the task
  waits next. An `asyncio.timeout()` entered in between, and due at once, takes it
  for its own: the block goes on.
- `checkpoint()` waits for the write lock and holds it, as the background ones
  do. The modes other than PASSIVE wait for the readers too, and the writers for
  them: 10 s at most, and `busy` is then 1.
- After an fsync of the WAL fails, no write on that file is confirmed as
  durable (`synchronous="FULL"`) until it is closed and opened again: Linux
  may have dropped what the failed fsync was writing. The WAL is fsynced
  through one descriptor kept open from the first commit (closing is not
  enough while another process reads the file: `close()` says so in the log),
  so the error is seen even when another process, or a checkpoint, met it first; an I/O
  error in a checkpoint counts too. Failing to open the WAL (no descriptors
  left) fails that write's confirmation only. In either mode, the next checkpoint
  first writes the WAL again; if the disk refuses that too, the WAL stays as it is,
  `checkpoint()` raises, and `close()` says so in the log. A process that opens the file
  after the error cannot know of it: Linux tells those that had it open.
- Inside `transaction()`: SQL that ends the transaction (`COMMIT`, `END`,
  `ROLLBACK`) is refused, as the block commits when it ends; `conn.commit()`
  ends it early (under `synchronous="FULL"` what it commits is known to be on disk
  when the block ends without an error, not before). A write without `conn=`, a nested `transaction()` or
  `close()` of the file's last AsyncDB, from the block or a task it started
  (`gather`, `create_task`), raises instead of waiting for the block forever.
- `db_path` is a file name: `~` is expanded, `?`, `%` and `#` are part of the
  name, `":memory:"` is refused (every AsyncDB on a file shares its
  connections). A filter `name__in=[...]` takes any number of values.
- Cross-loop reuse is supported: the same `AsyncDB` instance survives
  multiple `asyncio.run()` calls, and may be used by several loops at once,
  because locks and writer connections are the running loop's. Each loop that writes
  keeps some 7 file descriptors on a file until it ends: a server with a loop in each of
  160 threads goes past the usual limit of 1024 (`ulimit -n`).
- `await db.close()` (or `async with AsyncDB(...)`) is required for
  clean fd release. Skipping it keeps the file's connections open until the
  process exits (a `ResourceWarning` then, with warnings enabled); the
  process never hangs on a missing close. What the process keeps for a
  file goes once no AsyncDB object of it is left and it is closed. The
  connections belong to the FILE: closing one AsyncDB while others on the same
  file are in use leaves them open, and the last one to close waits for the
  writes in flight, then closes them. Any event loop may close it: what the
  others keep of the file is closed too, and a loop that is inside a write is
  waited for, up to 30 s; past them a warning says that the file is still open,
  and a child forked then refuses it. A write that another loop starts, or has
  queued, meanwhile opens the file again: close once more after it.

### HTTP Request Client

```python
import asyncio
from esuls import AsyncRequest, make_request

# Using context manager (recommended for multiple requests)
async def example1():
    async with AsyncRequest() as client:
        response = await client.request(
            url="https://api.example.com/data",
            method="GET",
            add_user_agent=True,
            max_attempt=3,
            timeout_request=30
        )
        if response:
            data = response.json()
            print(data)

# Using standalone function (uses shared connection pool)
async def example2():
    response = await make_request(
        url="https://api.example.com/users",
        method="POST",
        json_data={"name": "Alice", "email": "alice@example.com"},
        headers={"Authorization": "Bearer token"},
        max_attempt=5,
        force_response=True  # Return response even on error
    )
    if response:
        print(response.status_code)
        print(response.text)

asyncio.run(example1())
```

**Request Parameters:**
- `url` - Request URL
- `method` - HTTP method (GET, POST, PUT, DELETE, etc.)
- `headers` - Request headers
- `cookies` - Cookies dict
- `params` - URL parameters
- `json_data` - JSON body
- `files` - Multipart file upload
- `proxy` - Proxy URL
- `timeout_request` - Timeout in seconds (default: 60)
- `max_attempt` - Max retry attempts (default: 10)
- `force_response` - Return response even on error (default: False)
- `json_response` - Validate JSON response (default: False)
- `json_response_check` - Check for key in JSON response
- `skip_response` - Skip if text contains pattern(s)
- `exception_sleep` - Delay between retries in seconds (default: 10)
- `add_user_agent` - Add random User-Agent header (default: False)

### CloudFlare Bypass

```python
import asyncio
from esuls import make_request_cffi

async def fetch_protected_page():
    html = await make_request_cffi("https://protected-site.com")
    if html:
        print(html)

asyncio.run(fetch_protected_page())
```

## Probe (`esuls-probe`)

A self-assessment web probe: point it at **your own** sites to see what is
exposed and which defenses never trigger (a mini dirsearch plus basic security
checks). Only scan systems you own or are authorised to test.

```bash
pip install 'esuls[probe]'

esuls-probe headers   https://example.com             # security headers, cookie flags, http->https
esuls-probe exposed   https://example.com             # .git, .env, dumps, backups ... (content-validated)
esuls-probe paths     https://example.com -e php,bak --recursive --depth 2
esuls-probe paths     https://example.com -w my-words.txt
esuls-probe cors      https://example.com             # reflected Origin, null, wildcard + credentials
esuls-probe ratelimit https://example.com/login --path /login --method POST --data 'u=a&p=b' -n 100
esuls-probe full      https://example.com --json -o report.json
```

Outside-view checks for a VM or domain (HOST or URL accepted):

```bash
esuls-probe ports example.com --ports 22,80,443,8000-8010   # TCP connect scan (default ~40 ports)
esuls-probe tls   example.com                               # cert expiry/SAN/trust, TLS 1.0/1.1
esuls-probe email example.com --selector default            # SPF / DMARC / DKIM / MX (dnspython)
esuls-probe auth  https://example.com --auth-path /login --max-attempts 25
```

`ports` also fingerprints known service ports read-only (on by default, `--no-banner`
disables): FTP 21, SMTP 25/587, POP3 110, IMAP 143 and SSH 22 get banner + one
capability command (`FEAT`/`EHLO`/`CAPA`/`CAPABILITY`) + quit, no authentication; a
server with no `AUTH TLS`/`STARTTLS`/`STLS` is a medium "plaintext" finding, the banner
goes in the detail. Implicit-TLS ports 465/993/995 get a permissive TLS connect and an
info finding. The opt-in `--check-plaintext-auth` (more invasive, not used by `full`)
sends one non-credential login step to see whether TLS is enforced first; no password is
ever sent.

`ports` flags dangerous exposures (databases, Caddy admin :2019, RabbitMQ, VNC,
Prometheus) as medium and a Redis that answers `PING` without AUTH as high; it
sends nothing else. `auth` sends wrong credentials until the first defense
(429/503/403/lockout message) fires and then stops; if the cap is reached it
reports no lockout. **It triggers real bans (fail2ban, WAF) and can lock your
own IP: only run it on systems you own**; skip it in `full` with `--skip auth`.
Like `ratelimit`, loopback targets are reported as info unless you pass
`-H 'X-Forwarded-For: 203.0.113.7'`. `full` runs every HTTP check under its own simulated client IP (`X-Forwarded-For`
from 203.0.113.0/24, one per check) so the checks do not share a rate-limit bucket and a
ban from `paths` cannot make `ratelimit`/`auth` look locked at request #1. A user-supplied
`-H 'X-Forwarded-For: A.B.C.D'` is used as-is for the first HTTP check and the others vary
inside its /24. `full` also runs `ports`, `tls`, `email`
and `auth`; `tls` is skipped on plain `http://` targets and `email` on IPs.

More checks (all read-only unless stated):

```bash
esuls-probe dns        example.com          # open resolver, AXFR, DNSSEC per authoritative NS
esuls-probe email      example.com --check-open-relay   # opt-in: EHLO/MAIL/RCPT to the MX, never DATA
esuls-probe methods    https://example.com  # OPTIONS Allow + TRACE
```

`dns` sends one recursive query for an external name and one AXFR attempt to each
authoritative nameserver (answered/allowed is high). `email` lists the SPF `include:`/`ip4:`/
`ip6:` mechanisms so a stale sender is easy to spot; `--check-open-relay` (more invasive,
never in `full`) tries `RCPT TO` an external address and stops before `DATA`. `methods`
reports advertised `PUT/DELETE/CONNECT/PATCH/TRACE` (advertised, not confirmed; no write
request is sent) and a TRACE echo. `paths` flags autoindex pages as "directory listing
enabled" and `exposed` notes a `security.txt`. `full` runs `dns` and `methods`
too (domain checks skip IP/loopback targets).

Shared options: `-c/--concurrency` (10), `--timeout` (10s), `--delay`, `-H 'Name: value'`,
`--cookie`, `--user-agent`, `--insecure`, `--json`, `-o FILE`. Exit codes:
`0` nothing above info, `1` findings low or higher, `3` error.
`ratelimit` caveats: many frameworks exempt loopback clients from rate limiting
on purpose (hlweb's `Limiter` does), so probing `http://127.0.0.1:PORT` without
a forwarding header only yields an info note; add `-H 'X-Forwarded-For: 203.0.113.7'`
to simulate a remote client. A burst where every answer is an error (403, 422, ...)
is reported as "could not be assessed" (check `--data`, `--method`, headers).
Path discovery drops soft-404s (a random-path baseline), and sensitive files are
only reported when their content validates; secrets are never echoed in evidence.

```python
import asyncio
from esuls.probe import ProbeOptions, run_full_probe

report = asyncio.run(run_full_probe("https://example.com", ProbeOptions(concurrency=5)))
print(report.render_text())      # or report.to_dict()
raise SystemExit(report.exit_code)
```

## Development

### Project Structure

```
utils/
├── pyproject.toml
├── README.md
├── LICENSE
└── src/
    └── esuls/
        ├── __init__.py
        ├── utils.py          # Parallel execution utilities
        ├── db_cli.py         # AsyncDB with dataclass schemas
        └── request_cli.py    # Async HTTP client
```

### Local Development Installation

```bash
# Navigate to the project
cd utils

# Install in editable mode with uv
uv pip install -e .

# Or with pip
pip install -e .
```

### Building and Publishing

```bash
# With uv
uv build && twine upload dist/*

# Or with traditional tools
pip install build twine
python -m build
twine upload dist/*
```

## Advanced Features

### AsyncDB Schema Definition

```python
from dataclasses import dataclass, field
from esuls import BaseModel
from datetime import datetime
from typing import Optional, List
import enum

class Status(enum.Enum):
    ACTIVE = "active"
    INACTIVE = "inactive"

@dataclass
class User(BaseModel):
    # BaseModel provides: id, created_at, updated_at

    # Indexed field
    email: str = field(default="", metadata={"index": True, "unique": True})

    # Simple fields
    name: str = ""
    age: int = 0

    # Enum support
    status: Status = Status.ACTIVE

    # JSON-serialized complex types
    tags: List[str] = field(default_factory=list)

    # Optional fields
    phone: Optional[str] = None

    # Table constraints (optional)
    __table_constraints__ = [
        "CHECK (age >= 0)"
    ]
```

### Connection Pooling & Performance

The HTTP client uses:
- Shared connection pool (prevents "too many open files" errors)
- Automatic retry with exponential backoff
- SSL optimization
- Random User-Agent rotation
- Cookie and header persistence

## License

MIT License
