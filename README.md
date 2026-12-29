# esuls

A Python utility library for async database operations, HTTP requests, and parallel execution utilities.

## Features

- **AsyncDB** - Type-safe async SQLite with dataclass schemas
- **Async HTTP client** - High-performance HTTP client with retry logic and connection pooling
- **Parallel utilities** - Async parallel execution with concurrency control
- **Browser TLS fingerprint** - `make_request_cffi` (curl-cffi) sends requests with the TLS fingerprint of a browser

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

### Database (AsyncDB)

A dataclass is a table of an SQLite file, and its objects are the rows.

```python
import asyncio
from dataclasses import dataclass, field
from esuls import AsyncDB, BaseModel

@dataclass
class User(BaseModel):                          # id, created_at, updated_at
    name: str = ""
    email: str = field(default="", metadata={"unique": True})
    age: int = 0

async def main():
    async with AsyncDB("app.db", "users", User) as db:
        alice = User(name="Alice", email="alice@example.com", age=30)
        await db.save(alice, on_conflict="email")       # replaces the row with that email
        print(await db.find(age__gte=18, order_by="-age", limit=10))

        async with db.transaction() as conn:            # all of it, or nothing
            await db.update_fields(alice.id, age=31, conn=conn)
            await db.save(User(name="Bob", email="bob@example.com"), on_conflict="email", conn=conn)

asyncio.run(main())
```

Tables and types, every method and what it does on an error, transactions, threads and
processes, what a power cut can undo, migrations, and what changed since the version you have:
[docs/db.md](https://github.com/IperGiove/essential/blob/v0.40.0/docs/db.md).

### HTTP Request Client

```python
import asyncio
from esuls import make_request

async def main():
    response = await make_request("https://api.example.com/users/1")
    if response is not None:    # None: the request failed
        print(response.json())

asyncio.run(main())
```

Which client to use (httpx2, curl_cffi with a browser's TLS fingerprint, Playwright),
`Client` to know why a request failed and to share a login, a proxy or a browser,
retries, cookies, limits and all the parameters:
[docs/requests.md](https://github.com/IperGiove/essential/blob/v0.40.0/docs/requests.md).

## Probe (`esuls-probe`)

A self-assessment web probe: point it at **your own** sites to see what is
exposed and which defenses never trigger. Only scan systems you own or are
authorised to test.

```bash
pip install 'esuls[probe]'

esuls-probe headers https://example.com
esuls-probe full    https://example.com --skip auth --json -o report.json
```

What each check does and sends, the options, how to read a report and the use
from Python:
[docs/probe.md](https://github.com/IperGiove/essential/blob/v0.40.0/docs/probe.md).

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
        └── request_cli/      # HTTP clients: httpx2, curl_cffi, Playwright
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

## License

MIT License
