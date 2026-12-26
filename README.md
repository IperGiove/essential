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
        await db.save(alice, on_conflict="email")       # False if it cannot, with a warning
        print(await db.find(age__gte=18, order_by="-age", limit=10))

        async with db.transaction() as conn:            # all of it, or nothing
            await db.update_fields(alice.id, age=31, conn=conn)
            await db.save(User(name="Bob", email="bob@example.com"), on_conflict="email", conn=conn)

asyncio.run(main())
```

Tables and types, every method and what it does on an error, transactions, threads and
processes, what a power cut can undo, migrations, and what changed since the version you have:
[docs/db.md](https://github.com/IperGiove/essential/blob/v0.34.0/docs/db.md).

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

Which client to use (httpx, curl_cffi with a browser's TLS fingerprint, Playwright),
`Client` to know why a request failed and to share a login, a proxy or a browser,
retries, cookies, limits and all the parameters:
[docs/requests.md](https://github.com/IperGiove/essential/blob/v0.34.0/docs/requests.md).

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
        └── request_cli/      # HTTP clients: httpx, curl_cffi, Playwright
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
