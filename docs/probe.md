# Probe

`esuls-probe` checks a site of yours from the outside: what it exposes, and
which of its defences never react. The same checks are async functions in
`esuls.probe`, and each returns a `ProbeReport`.

```bash
pip install 'esuls[probe]'
esuls-probe headers https://example.com
esuls-probe full    https://example.com --json -o report.json
```

- [Before probing a host](#before-probing-a-host)
- [The checks](#the-checks)
- [Options](#options)
- [Times](#times)
- [Reading a report](#reading-a-report)
- [A full run](#a-full-run)
- [From Python](#from-python)
- [Upgrading from 0.40](#upgrading-from-040)
- [Upgrading from 0.37](#upgrading-from-037)
- [Upgrading from 0.35](#upgrading-from-035)

## Before probing a host

Probe only what you own, or what its owner has authorised you in writing to
test: which hosts, which checks and when. Scanning other people's systems is a
crime in many countries. A hosting provider or a CDN in front of your site may
have rules of its own.

Some checks do more than read pages:

- `auth` sends wrong passwords. It can ban your IP (fail2ban, a WAF), and with
  `--username` of a real account it can lock that account.
- `ratelimit` sends a burst, `paths` hundreds of requests, `exposed` about 50.
- `ports` connects to the ports of the host; `dns` asks its nameservers for a
  zone transfer.
- `--check-open-relay` asks the MX hosts to take a message for an outside
  address. It never sends `DATA`, so no mail is sent. It is off unless you ask,
  and never part of `full`.
- `--check-plaintext-auth` sends at most one login step to the FTP and mail
  servers that offer TLS, to see whether they insist on it. It never sends a password. It is
  off unless you ask, and `full` does not use it.

`full` runs `auth`, `ratelimit`, `ports` and `dns` too: leave one out with
`--skip auth`, one `--skip` for each check.

## The checks

TARGET is a URL or a host name; without `http://` or `https://`, `https://` is
assumed. Redirects are not followed. Counts are of one run with the defaults.

| Command | Looks for | Sends |
|---|---|---|
| `headers` | Missing HSTS, CSP, `nosniff`, clickjacking protection, Referrer-Policy, Permissions-Policy; a version in `Server`, `X-Powered-By`; cookies without Secure, HttpOnly, SameSite; no redirect from HTTP to HTTPS | 1 GET; for an `https://` target, 1 more over `http://` on port 80 |
| `exposed` | `.git`, `.env`, dumps, backups, private keys, `phpinfo`, `server-status` and similar; a debug page on a 404; `security.txt` | 52 GET, then 1 or 2 for paths that do not exist |
| `paths` | Paths that exist, from a word list; directory listings | 3 GET for paths that do not exist, then 1 for each word: 349 with the built-in list |
| `cors` | A reflected or `null` Origin, `*` with credentials | 2 GET and 1 OPTIONS |
| `methods` | PUT, DELETE, CONNECT, PATCH, TRACE advertised; TRACE answered | 1 OPTIONS and 1 TRACE. Nothing is written |
| `ratelimit` | Whether a burst is ever refused (429, 403, 503) | `-n` requests, 60 |
| `auth` | Whether wrong logins are ever refused | Up to `--max-attempts` (25) POSTs, one at a time |
| `ports` | Open ports; databases and admin APIs reachable; Redis without a password; FTP and mail without TLS | A TCP connection to 39 ports and to the one the URL names, or to those of `--ports`; a second to the open FTP, SSH and mail ports; one `PING` to an open Redis |
| `tls` | Certificate expiry, names and trust; TLS 1.0 and 1.1 | Up to 4 handshakes |
| `email` | MX, SPF, DMARC, DKIM | 3 DNS queries, and 1 for each `--selector` |
| `dns` | Open resolver, zone transfer, DNSSEC | DNS queries; to each nameserver address 1 recursive query and 1 zone transfer attempt; 1 recursive query to the host itself when it is not the domain |

Details that change how a result reads:

- `exposed` reports a path only when it answers 200 and its content is what the
  name calls for, so an ordinary page served with 200 for every path is not
  reported. The evidence gives key names, sizes and first bytes, not the values.
- `paths` counts 200, 201, 202, 204, 301, 302, 303, 307, 308, 401 and 403 as
  "exists", and drops an answer that looks like the one for a path that does not
  exist. With `-e php,bak` the words with `%EXT%` are tried too. With
  `--recursive` it goes into the found paths that have no dot in the last part,
  `--depth` levels (2). If all the 3 first requests fail, no word is tried.
- `auth` stops at the first defence: a 429, or, after a normal answer, a 403,
  503, 423 or a message such as "too many attempts". If 3 attempts time out and
  none was ever answered, it asks for the base URL once (not counted in the
  report): if no status and headers come from it either, it stops.
- `ratelimit` and `auth` report "could not be assessed" when requests are
  answered but none normally: check the path, the method and the data sent. When
  none is answered there is no finding, only the error.
- On a loopback target (`127.0.0.1`, `localhost`) a limit that never fires is
  only information, as servers often exempt local traffic. Add
  `-H 'X-Forwarded-For: 203.0.113.7'` to be seen as a remote client.
- `ports` connects to TCP ports; on 465, 993 and 995, if open, it makes a TLS
  connection and adds an `info` finding. `--no-banner` leaves out this and the
  reading of the service banners.
- `ports`, `tls`, `email` and `dns` do not use HTTP. `email` and `dns` are skipped
  for an IP address, `localhost` or a name without a dot.

## Options

Every command takes these. A check that does not use one ignores it.

| Option | Default | |
|---|---|---|
| `-c`, `--concurrency` | 10 | Requests at the same time, in one check. `headers`, `cors`, `methods`, `auth`, `tls` and `email` send one at a time |
| `--timeout` | 10 | Seconds, see [Times](#times) |
| `--delay` | 0 | Seconds waited before each HTTP request and each connection of the port scan. The connections for the banners and the Redis `PING` are not delayed |
| `-H 'Name: value'` | | One more request header; can be repeated |
| `--cookie` | | The `Cookie` header, as `sid=abc` |
| `--user-agent` | `esuls-probe/1 (self-assessment)` | |
| `--insecure` | off | Do not verify certificates |
| `--json` | off | The report as JSON |
| `-o FILE` | | Write the report to a file |

Options of one command (`full` has all those of `paths`, `ratelimit`, `auth`,
and `--ports`, `--no-banner`, `--selector`):

| Command | Options (default) |
|---|---|
| `paths` | `-w FILE` (built-in list), `-e` (none), `--recursive` (off), `--depth` (2) |
| `ratelimit` | `--path` (`/`), `--method` (`GET`), `--data`, `-n` (60) |
| `auth` | `--auth-path` (`/login`), `--auth-method` (`POST`), `--user-field` (`username`), `--pass-field` (`password`), `--username` (`esuls-probe@invalid.example`), `--content-type` `form` or `json` (`form`), `--max-attempts` (25) |
| `ports` | `--ports 22,80,8000-8010`, `--no-banner`, `--check-plaintext-auth` (never sends a password, not used by `full`) |
| `tls` | `--port` (the one in the URL, else 443) |
| `email` | `--selector` (none is guessed), `--check-open-relay` (never sends `DATA`, never in `full`), `--mx-port` (25) |
| `full` | `--skip CHECK` |

## Times

`--timeout` is for each step: a connection, a read, a write. A whole HTTP
request, its response included, gets 3 times that (30 s by default), so that a
server sending a byte now and then does not hold the run. `--delay` is not part
of it. A request that runs out of time is a failure.

For the other checks `--timeout` is for each connection, handshake or DNS query;
a zone transfer as a whole gets twice that, and each read of a service banner
waits 3 s at most.

Of a response the probe keeps the start: 256 KB at most, less for most checks.
It asks for `gzip` and `deflate`, and a body compressed once with one of them is
inflated only as far as it is kept; what follows the end of the compressed
stream is dropped. Any other `Content-Encoding` (`br`, `zstd`,
two codings one over the other) is kept as it arrived:
if it really is compressed, what a check looks for in that body is not found,
while statuses and headers are read as usual. Next to `gzip` or `deflate`, a name
that is no HTTP coding (`none`, `utf-8`, `identity`) is ignored. A `client` of your own that has already
read the body (an event hook, a mock transport) has decoded it with httpx2,
without this bound.

## Reading a report

A finding has a check, a severity (`info`, `low`, `medium`, `high`), a URL, a
title, a detail and sometimes evidence. `info` says what was seen; it is not a
fault.

The exit code of the command, and `report.exit_code`:

| Code | |
|---|---|
| 0 | Nothing above `info` |
| 1 | A finding `low` or higher |
| 3 | An error. The findings reported with it still hold |

A wrong option on the command line exits with 2.

No finding does not mean that all is well: look at the errors and the counts
first. For each check that ran, the report has `requests`, `failures` and
`duration_s`; a skipped check has none.

- A failure is a request with no usable response: refused, timed out, a
  certificate not verified, a body that cannot be decoded.
- `<check>: target unreachable (...)` in the errors means that every request of
  an HTTP check failed: it assessed nothing. The first failure is in the
  brackets.
- When some of its requests fail and not all, an HTTP check adds no error: it saw
  less than it should have. `email` adds an error for each query that fails.
- Other errors: `tls` that cannot connect, a DNS query of `email` that fails, a
  host `ports` cannot resolve, and a check that raised in a `full` run.

## A full run

`esuls-probe full TARGET` runs `headers`, `exposed`, `cors`, `methods`, `paths`,
`ratelimit`, `ports`, `tls`, `email`, `dns` and `auth`, one after another. `auth`
is last, as it may get you banned. `tls` is skipped for an `http://` target.

Each HTTP check runs under its own simulated client address, sent in
`X-Forwarded-For` (203.0.113.11, .12, ...), so that a limit reached by one check
is not counted against the next. A server that does not trust that header counts
them all together. With your own `-H 'X-Forwarded-For: A.B.C.D'` the first HTTP
check uses A.B.C.D, the second A.B.C.12, the third A.B.C.13 and so on, so one of
them can be A.B.C.D again. As the header is there, a
loopback target gets no exemption in a full run.

`headers`, `exposed`, `cors`, `methods` and `paths` share their connections,
with no cookie kept from one to the next; `ratelimit` and `auth` open their own.
A server that limits the requests on one connection can therefore answer 429 to
a later check, whose findings then differ from those of the command run alone.

## From Python

The examples probe a server of yours on port 8000.

```python
import asyncio
from esuls.probe import ProbeOptions, run_full_probe

async def main():
    report = await run_full_probe(
        "http://127.0.0.1:8000",
        ProbeOptions(concurrency=5, timeout=5),
        checks=("headers", "exposed", "cors"),
    )
    print(report.render_text())  # or report.to_dict()
    assert report.exit_code == 1
    assert "Exposed git repository (.git/HEAD)" in [f.title for f in report.findings]

asyncio.run(main())
```

One check:

```python
import asyncio
from esuls.probe import check_paths

async def main():
    report = await check_paths("http://127.0.0.1:8000", wordlist=["admin", "nothing"])
    assert [f.title for f in report.findings] == ["Found /admin [200]"]
    assert report.stats["paths"]["requests"] == 5

asyncio.run(main())
```

A target that does not answer:

```python
import asyncio
from esuls.probe import check_headers

async def main():
    report = await check_headers("http://127.0.0.1:1")
    assert report.findings == []
    assert "target unreachable" in report.errors[0]
    assert report.exit_code == 3

asyncio.run(main())
```

The functions are `check_` and the name of the command. Each takes the target,
`ProbeOptions` (the fields are `concurrency`, `timeout`, `delay`, `headers`,
`cookie`, `user_agent`, `insecure`) and these keyword arguments:

| Function | Keyword arguments |
|---|---|
| `check_headers`, `check_exposed`, `check_methods` | |
| `check_paths` | `wordlist` (words, not a file), `extensions`, `recursive`, `depth` |
| `check_cors` | `path` |
| `check_ratelimit` | `path`, `method`, `data`, `requests` |
| `check_auth` | `path`, `method`, `user_field`, `pass_field`, `username`, `content_type`, `max_attempts` |
| `check_ports` | `ports`, `banner`, `plaintext_auth` |
| `check_tls` | `port` |
| `check_email` | `selectors`, `check_open_relay`, `mx_port` |
| `check_dns` | |

The HTTP checks also take `client`, an `httpx2.AsyncClient` to use instead of
their own. `run_full_probe` takes `checks`, `client`, the arguments of
`check_ratelimit` with the prefix `ratelimit_` and those of `check_auth` with
`auth_` (`ratelimit_path`, `auth_max_attempts`, `auth_user_field`, ...),
`wordlist`, `extensions`, `recursive`, `depth`, `ports`, `banner`, `selectors`
and `tls_port` (the `port` of `check_tls`). It does not take the `path` of
`check_cors`, `plaintext_auth`, `check_open_relay` or `mx_port`.

## Upgrading from 0.40

| Before | Now | For the old behaviour |
|---|---|---|
| A proxy of the environment that is not a valid URL, as `http://host:80:user:password` in `HTTP_PROXY`: the report could show the password, in `errors` | It names the variable, and does not show what it has | |
| With a SOCKS proxy, the debug log `httpcore2.socks` had the user and the password | `auth=(...)`: see [requests](requests.md#upgrading-from-040) | |

## Upgrading from 0.37

The probe is on httpx2, that Pydantic goes on with: httpcore, which httpx is
built on, is no longer released.

| Before | Now | For the old behaviour |
|---|---|---|
| `client` was an `httpx.AsyncClient` | An `httpx2.AsyncClient`, that takes the same arguments | |
| The URLs were logged by `getLogger("httpx")` | By `getLogger("httpx2")`: silence that one too | |
| The certificates were checked against those of certifi | Against those of the system. A site that has one of your company's is no longer a failure, and `tls` already did so | `pip install certifi`, and `SSL_CERT_FILE` in the environment with the path that `python -m certifi` prints |
| Of `NO_PROXY`, `10.0.0.0/8`, `*.example.com` and `[::1]` were not understood | They are followed | Take them out of `NO_PROXY` |

## Upgrading from 0.35

| Before | Now | For the old behaviour |
|---|---|---|
| A response that kept arriving had no time limit | It ends after 3 times `--timeout` and is a failure | No switch: raise `--timeout` |
| `auth` sent all its attempts to a target that answered none | If they time out and the base URL sends no status and headers either: 3, and one request for the base URL. Attempts refused or closed at once are all still sent | No switch. The report said "target unreachable" then too |
| Each check of `full` opened its own connections | `headers`, `exposed`, `cors`, `methods`, `paths` share them | Run each check with its own command |
| A body was decoded from every coding httpx knows: `gzip`, `deflate`, several one over the other, and `br` and `zstd` with their packages installed, which were then asked for | One layer of `gzip` or `deflate`; another coding, or two, is kept as it arrived, and only these two are asked for | No switch |
| A `client` of your own chose `Accept-Encoding` | The probe sends `gzip, deflate` | `ProbeOptions(headers={"Accept-Encoding": ...})`, or `-H` |
