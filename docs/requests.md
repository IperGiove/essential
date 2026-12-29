# Requests

`make_request`, `AsyncRequest`, `make_request_cffi` and `make_request_playwright`
are async and return a `Response`, or `None` when the request fails. `Client`
makes the same requests, and raises an exception that says why there is no
response. All take `http://` and `https://` URLs.

- [Which client](#which-client)
- [Client](#client)
- [When a request is repeated](#when-a-request-is-repeated)
- [When it fails](#when-it-fails)
- [Cookies and sessions](#cookies-and-sessions)
- [Limits](#limits)
- [Parameters](#parameters)
- [Upgrading from 0.40](#upgrading-from-040)
- [Upgrading from 0.39](#upgrading-from-039)
- [Upgrading from 0.37](#upgrading-from-037)
- [Upgrading from 0.35](#upgrading-from-035)
- [Upgrading from 0.34](#upgrading-from-034)
- [Upgrading from 0.33](#upgrading-from-033)

## Which client

| Client | Use it for | Install |
|---|---|---|
| `make_request` | Any request. Start here | `esuls[http]` |
| `AsyncRequest` | Many requests that share cookies: a site with a login | `esuls[http]` |
| `make_request_cffi` | A site that refuses `make_request` for its TLS fingerprint, as some behind Cloudflare or Akamai do: this one connects with Chrome's. It may not be enough | `esuls[scraping]` |
| `make_request_playwright` | A page that needs JavaScript. GET only | `esuls[scraping]`, then `playwright install chromium` |
| `Client` | Any of these, when you want to know why a request failed, or one proxy, login or browser for many. See [Client](#client) | By kind |

```python
import asyncio
from esuls import make_request
from esuls.request_cli import close_shared_client

async def main():
    response = await make_request("https://api.example.com/users/1")
    if response is None:
        raise RuntimeError("request failed")
    assert response.status_code == 200
    assert response.json()["name"] == "Alice"
    await close_shared_client()

asyncio.run(main())
```

A `Response` has `status_code`, `text`, `content` (bytes), `json()`, `headers`
(names in lowercase) and `url` (after redirects). `text` is made from `content`
when you first read it: for an image or a PDF, read only `content`.

`make_request` and `AsyncRequest` tell the site they are `python-httpx2`. With
`add_user_agent=True` they say Chrome, which is enough for a site that reads only
the `User-Agent`. The connection and the other headers stay those of Python: a
site that compares them sees that it is not Chrome. Then use `make_request_cffi`,
where all of them are Chrome's.

`AsyncRequest` is used with `async with`; `.request()` takes the URL and the
parameters of each call:

```python
import asyncio
from esuls import AsyncRequest

async def main():
    async with AsyncRequest() as client:
        await client.request("https://api.example.com/login", method="POST",
                             form_data={"user": "alice", "password": "secret"})
        account = await client.request("https://api.example.com/account")
        assert account.json()["user"] == "alice"

asyncio.run(main())
```

`make_request_cffi` is called like `make_request`, with fewer
[parameters](#parameters):

```python
import asyncio
from esuls import make_request_cffi
from esuls.request_cli import close_shared_client

async def main():
    response = await make_request_cffi("https://api.example.com/users/1")
    assert response.json()["name"] == "Alice"
    await close_shared_client()

asyncio.run(main())
```

With `make_request_playwright`, `text` is the HTML after the scripts have run.
It waits up to `wait_seconds` for the network to be quiet. The page and its
frames see the Chromium installed, with its version and system, in English
(`en-US`); they are not told that it has no window or that a program drives it.
A script that looks for that can still find out: from the plugins,
`window.chrome` or WebGL, or with a popup or a worker.

```python
import asyncio
from esuls import make_request_playwright
from esuls.request_cli import close_shared_client

async def main():
    response = await make_request_playwright("https://api.example.com/app")
    assert "Rendered by JavaScript" in response.text
    await close_shared_client()

asyncio.run(main())
```

## Client

`Client` makes the requests of any of the three functions. Use it when:

- you want to know why a request failed: it raises an exception that says it,
  and returns a 404 or a 403 like any other response;
- the requests share a login, a proxy or a browser, and all of it has to be
  closed at the end.

```python
import asyncio
from esuls import Client, NetworkError, Retry

async def main():
    async with Client(retry=Retry(attempts=5)) as client:
        await client.post("https://api.example.com/login",
                          form_data={"user": "alice", "password": "secret"})
        account = await client.get("https://api.example.com/account")
        assert account.json()["user"] == "alice"

        page = await client.get("https://api.example.com/missing")
        assert page.status_code == 404

        try:
            await client.get("http://127.0.0.1:1/", retry=Retry(attempts=1))
        except NetworkError as error:
            reason = error.__cause__    # the error of httpx2
    assert "ConnectError" in repr(reason)

asyncio.run(main())
```

The first parameter is the kind, the same until the end:

| `Client(...)` | Same as | Install |
|---|---|---|
| `"httpx"`, the default: the library is httpx2 | `make_request` | `esuls[http]` |
| `"cffi"` | `make_request_cffi` | `esuls[scraping]` |
| `"playwright"` | `make_request_playwright` | `esuls[scraping]`, then `playwright install chromium` |

`get(url)`, `post(url)` and `request(url, method="PUT")` take the options below.
The cookies received are always kept, and each client has its own. With `"cffi"`
those you pass in `cookies=` are kept too.

```python
import asyncio
from esuls import Client

async def main():
    async with Client("playwright") as browser:
        page = await browser.get("https://api.example.com/app", wait_seconds=1)
        assert "Rendered by JavaScript" in page.text

asyncio.run(main())
```

### Parameters of `Client`

All but the kind by name. Those marked can be given to a single request too, and
win over those of the client.

| Parameter | Default | One request | |
|---|---|---|---|
| `proxy` | | | URL of the proxy for every request, `http://user:password@host:port`. The user and the password can be written as they are: only a `%` followed by two hexadecimal digits has to be `%25`. No error shows the password: see [Proxy](#cookies-and-sessions). A wrong port, no host or a scheme that the kind does not have raises `ValueError` here |
| `verify_ssl` | `True` | | `False`: no certificate check, never with secrets |
| `http2` | `True` | | `"httpx"` only |
| `retry` | `Retry()` | x | What is repeated, below |
| `timeout_request` | 60, 30, 15 by kind | x | Seconds for one attempt, see [Limits](#limits) |
| `total_timeout` | 300 | x | Seconds for the whole request, or `None` |
| `max_body_bytes` | 100 MB | x | Or `None`. `"playwright"` checks it when the page is ready |
| `rate_limit` | `None` | | Requests per second to each site, see [Requests per second](#requests-per-second) |

`Retry` has `attempts` (3), `exception_sleep` (`None`), `jitter`,
`retry_status_codes`, `no_retry_status_codes`, `retry_post` and `skip_response`.
They mean what they do in the functions, where `attempts` is `max_attempt`: see
[When a request is repeated](#when-a-request-is-repeated).

Options of a request, with the meaning they have in [Parameters](#parameters):

- `"httpx"`: `headers`, `cookies`, `params`, `json_data`, `data`, `form_data`,
  `files`, `add_user_agent`, `follow_redirects`.
- `"cffi"`: `headers`, `cookies`, `params`, `json_data`, `data`.
- `"playwright"`: `wait_seconds`.

An option that the kind does not take raises `TypeError`.

### Exceptions

`get`, `post` and `request` return the response of the last attempt. When there
is none they raise one of these, all of them `RequestError`:

| Exception | Why |
|---|---|
| `NetworkError` | The last attempt failed: no connection or a lost one, `timeout_request`, a certificate that is not valid, an answer that cannot be read, a browser that crashes. `__cause__` is the error of the library |
| `TotalTimeoutError` | No attempt got a status, and `total_timeout` ran out or would before the next one: then it comes at once, without the wait |
| `BodyTooLargeError` | The body is larger than `max_body_bytes` |
| `InvalidURLError` | The URL cannot be requested, or it redirects in a loop. For a redirect to a URL that cannot be requested it is this or, after the attempts, `NetworkError`: it depends on the kind and on the URL |
| `ClientClosedError` | The client was closed, before the request or during it |

```python
import asyncio
from esuls import BodyTooLargeError, Client, InvalidURLError, RequestError

async def main():
    failed = {}
    async with Client(max_body_bytes=10) as client:
        for url in ("https://api.example.com/users/1", "ftp://api.example.com/", "https://api.example.com/missing"):
            try:
                await client.get(url)
            except RequestError as error:
                failed[url] = type(error)
    assert list(failed.values()) == [BodyTooLargeError, InvalidURLError]

asyncio.run(main())
```

A mistake in the call raises `TypeError` or `ValueError`, and a missing extra
`ModuleNotFoundError`, as in the functions.

### Closing

At the end of the `async with`, or with `await client.close()`, the requests
still going end with `ClientClosedError`; connections and browser are closed,
cookies forgotten. It gets to the end even if the task that asked for it is
cancelled. The client cannot be used again: make another one.

A client works in one event loop: do not use it in two `asyncio.run`.

## When a request is repeated

`max_attempt` (3) counts all the attempts, the first one included.

| What happens | Repeated |
|---|---|
| Network error or timeout; a browser that crashes or hangs | yes |
| 408, 429, any 5xx | yes |
| Any other status: 404, 403, a redirect not followed | no, unless in `retry_status_codes` |
| A status in `no_retry_status_codes` | no, even if it is 5xx |
| A failed status whose body contains `skip_response` | no |
| A 2xx without the JSON asked with `json_response` | no |
| A body larger than `max_body_bytes` | no |
| A URL that cannot be requested, a redirect loop | no |
| A redirect to a URL that cannot be requested | depends on the client and on the URL |

**POST and PATCH are sent once**, whatever happens: after a 500 or a lost
connection nobody knows whether the server did it, and a second one could do it
twice. When repeating is harmless (a search, a query), pass `retry_post=True`.

Between attempts it waits the time the server asks with `Retry-After`, seconds or
a date. If it does not, 2 s, then 4, 8, and 10 from there on. With
`exception_sleep=5` it waits 5 s, and after a 429 5 × 1, 2, 4 ... by attempt, up
to 120 s; or what `Retry-After` asks, if that is more. `jitter` (0.1) adds up to
10% at random.

A wait that does not fit in what is left of `total_timeout` is not started: the
call ends at once, with the last answer it had. With `total_timeout=None` it
waits what the server asks, hours too.

`download_icon` makes 3 attempts with these waits, and has no parameter for them:
if a site asks for it, one call can last the 300 s of `total_timeout`. To wait
less, put it in an `async with asyncio.timeout(30)`, that raises `TimeoutError`.

```python
import asyncio
from esuls import make_request
from esuls.request_cli import close_shared_client

async def main():
    # /flaky answers 503 once, then 200
    response = await make_request("https://api.example.com/flaky")
    assert response.status_code == 200

    # A search sent as a POST: safe to repeat. 403 is repeated too.
    response = await make_request(
        "https://api.example.com/search", method="POST", json_data={"q": "shoes"},
        retry_post=True, retry_status_codes=[403])
    assert response.json()["results"] == ["shoes"]
    await close_shared_client()

asyncio.run(main())
```

## When it fails

This is about the functions and `AsyncRequest`; for `Client` see
[Exceptions](#exceptions).

A failed request does not raise: the call returns `None`. The reason is only in
the log (loguru, mostly at DEBUG, with the start of the body of a failed
status).

A URL that cannot be requested gives `None` at once, with a warning in the log:
not `http://` or `https://` (`file://`, `data:`, `example.com` with no scheme),
no host, or not a URL. So a URL taken from a page needs no check first for
these.

`force_response=True` returns the `Response` of a failed status instead of
`None`. Check `status_code`: a `Response` is always true, a 404 too. You still
get `None` when there is no such response to give:

- the URL cannot be requested, or it redirects in a loop;
- the last attempt ended in a network error;
- no attempt got a status, and `total_timeout` ran out or would before the next;
- the body was larger than `max_body_bytes`;
- it was a 2xx without the JSON asked for.

`json_response=True` (`make_request`, `AsyncRequest`) returns `None` for a 2xx
whose body is not JSON. `json_response_check="key"` also wants a JSON object
with that key: a list, a string, a number or `null` give `None`. It works only
with `json_response=True`.

`skip_response` (a string or a list, `make_request` and `AsyncRequest`) is for a
failed status that will not change: if the body contains one of the strings, it
is not repeated. It does not look at a 2xx.

What does raise, in every client: a missing extra (`ModuleNotFoundError`), and
mistakes in the call, such as a `url` that is not a `str` (`TypeError`) or
`json_data` that cannot be JSON (`TypeError`; `ValueError` for NaN or a
circular one).

With `make_request`, `AsyncRequest` and `Client("httpx")`, of the wrong headers:

- A name or a value with a character that is not ASCII raises
  `UnicodeEncodeError`, a `ValueError`.
- Those that HTTP does not allow do not raise: the call fails as for a network
  error, attempts included, and they are not sent. They are an empty name, a space,
  a `:` or a control character (a tab, `\x01`, `\x7f`) in a name, and a line break or
  a `\0` in a value. The other calls on the connection go on.
- `TE`, if it is not `trailers`, is the same with HTTP/2; a site of HTTP/1.1 is
  sent it. HTTP/1.1 refuses some more characters, as `(` in a name.
- A `Content-Length` that is not a number is the same with both. With HTTP/2 one that
  is not that of the body is sent, and the site may close the connection for all the
  calls on it: leave it out, it is written for you.
- Spaces and line breaks at the two ends of a name or of a value are taken off with
  HTTP/2, but not of the name `Host`, and make the call fail with HTTP/1.1: `strip()`
  a token that you read from a file.

```python
import asyncio
from esuls import make_request
from esuls.request_cli import close_shared_client

async def main():
    url = "https://api.example.com/missing"
    assert await make_request(url) is None

    response = await make_request(url, force_response=True)
    assert response.status_code == 404

    # /users/1 is a 200 with JSON, but without the key "orders"
    response = await make_request(
        "https://api.example.com/users/1",
        json_response=True, json_response_check="orders")
    assert response is None
    await close_shared_client()

asyncio.run(main())
```

## Cookies and sessions

**Within a call**, the cookies a site sets are sent back after a redirect or a
retry; `make_request_playwright` sends them after a redirect only, as each
attempt starts with none. When the call ends they are forgotten, so two calls
never share a session by accident (`Client` and `AsyncRequest` are the
exceptions, below).
`make_request` and `AsyncRequest` ignore a cookie whose name or value is not
ASCII.

**Across calls** there are three ways:

- `Client` keeps them until it is closed.
- `AsyncRequest` keeps the cookies received until the end of its `async with`.
  Use one for each login.
- `keep_cookies=True` (`make_request`, `make_request_cffi`) keeps them for all
  the later calls of the same function that pass it too, until
  `close_shared_client`. `make_request` and `make_request_cffi` do not share
  them, and neither do `verify_ssl=True` and `False`.

A cookie that the site deletes is no longer sent.

The `cookies=` you pass:

| | `make_request`, `AsyncRequest` | `make_request_cffi` |
|---|---|---|
| Sent again after a redirect | no | yes, to the same site |
| Kept for the next calls | no | only with `keep_cookies=True` |

```python
import asyncio
from esuls import make_request
from esuls.request_cli import close_shared_client

async def main():
    await make_request("https://api.example.com/login", method="POST",
                       form_data={"user": "alice", "password": "secret"},
                       keep_cookies=True)
    account = await make_request("https://api.example.com/account", keep_cookies=True)
    assert account.json()["user"] == "alice"

    # Without keep_cookies the session is not sent.
    assert await make_request("https://api.example.com/account") is None
    await close_shared_client()

asyncio.run(main())
```

**Proxy** (`make_request`, `AsyncRequest`): pass `proxy=`. Each such call opens
its own connection and closes it. Cookies work as without a proxy. Without
`proxy=`, `make_request`, `AsyncRequest` and `make_request_cffi` use
`HTTP_PROXY`, `HTTPS_PROXY` and `ALL_PROXY` of the environment, or the same in
lowercase, that wins if there are both; of `HTTP_PROXY`, `make_request_cffi`
reads only `http_proxy`. Do not count on them with
`make_request_playwright`: Chromium ignores them in a GNOME session, where it
takes the proxy of the desktop, and uses them with no desktop, as on a server.

In a variable of the environment, unlike in `proxy=`, write `/`, `?` and `#` of the
password as `%2F`, `%3F` and `%23`, and for `make_request_cffi` a space as `%20`
and `@` as `%40`. If one is not a valid URL, `make_request` and `AsyncRequest`
raise an exception that names the variable, also for a request that would not use
that proxy, unless `NO_PROXY` is `*`. With `make_request_cffi` the request that
uses it fails, and where curl repeats the URL the error has `HTTP_PROXY=...`. In
all the errors of curl, the words that are the user or the password of a proxy of
the environment, or a part of them, are `...`: with `curl` for a user, that word too.

The password of a proxy is not in the errors, nor in the debug logs of esuls,
httpx2 and httpcore2: of a SOCKS proxy the log has `auth=(...)`. It can be in two
cases:

- a proxy of the environment where a part of the password is in the place of the
  host, and nothing tells it from one: what follows the last `@` in
  `http://host:80:user:pass@word`, or what comes before a `/`, `?` or `#` in
  `http://user:12/34@host`, that has no port at the end;
- loguru, unless `diagnose=False`, writes in a traceback the values of the
  variables: of your lines too, as the one with `proxy=proxy`.

```python
import asyncio
from esuls import make_request

async def main():
    response = await make_request("https://api.example.com/users/1",
                                  proxy="http://proxy.example.com:8080")
    assert response.json()["name"] == "Alice"

asyncio.run(main())
```

## Limits

**Time**

- `total_timeout` (300 s): the whole call, waits included. An attempt still
  running is cancelled, and a wait that would end later is not started. Raise it,
  or pass `None`, for a long download or many attempts.
- `timeout_request`: one attempt.
  - `make_request`, `AsyncRequest` (60 s): each connection, read or write, not
    the sum. A slow download can last longer.
  - `make_request_cffi` (30 s): the whole attempt.
  - `make_request_playwright` (15 s): each step of the browser. An attempt that
    hangs is cut after `2 × (timeout_request + wait_seconds) + 15` s.

After a Playwright call that hung, the next one can wait up to 5 s while the
browser is checked, and replaced if it no longer answers.

A 204 or a download is not a page: `make_request_playwright` repeats it, then
gives `None`, also with `force_response`.

Where Playwright is installed but Chromium is not (`playwright install
chromium`), its calls are repeated and give `None`: the reason is only in the
debug log.

**Size**: `max_body_bytes` (100 MB, `None` for no limit). A larger body gives
`None`. `make_request` and `AsyncRequest` stop the download;
`make_request_cffi` downloads it all first. `make_request_playwright` has no
limit.

**Calls at the same time**: more calls wait for their turn. A `Client`
has, for itself alone, the limits of `make_request`, `make_request_cffi` or
`make_request_playwright`, by its kind.

- `make_request`: 20 connections for each domain. A call that waits longer than
  `timeout_request` for one fails that attempt.
- `AsyncRequest`: 20 connections for each site, wherever its calls come from,
  redirects included, and 200 in all. Each `AsyncRequest` of the process that is
  not closed has 20 of these 200 for itself, used or not: with 5 others one can
  have 100, and from 10 on each has 20 in all. A program often cannot open
  more than 1024 files, and each connection is one. One that has more than its
  part, as the others came later, gives them back as its next calls end, when a
  site needs a new one, or when it is closed.
  - To a site of HTTP/2 there is one connection, for all the calls, and a new one
    when that fails or the site closes it. A call that fails alone, as for a
    wrong redirect or a [wrong header](#when-it-fails), leaves it to the others.
    A site that closes it every few requests while others are in progress can see
    some more than 20: they were 31 with 1000 calls at once.
  - When they are all taken, the calls to the other sites wait, in turn by site,
    and one that waits longer than `timeout_request` fails that attempt. So 10
    sites that hang, with 20 calls or more to each, stop the others, or 200 that
    hang in HTTP/2 or before they have said if they speak it. With 20
    connections in all it takes one, or 20. A site of HTTP/2 that always has calls
    in progress keeps its connection too, also if it answers.
  - A connection that is not used is closed when another site needs its place, as
    many as its calls can use, or at the first call after 30 s.
  - Through a proxy of the environment they all go to the proxy: up to 200, where
    `make_request` has 20 for each domain.
  - A call with `proxy=` has a connection of its own, out of all these limits:
    100 calls at once open 100.
- `make_request_cffi`: 10 requests with `verify_ssl=True`, and 10 more with
  `False`.
- `make_request_playwright`: no limit.
- With `rate_limit`, no more than 20 to a site, see
  [Requests per second](#requests-per-second).

```python
import asyncio
from esuls import make_request, run_parallel
from esuls.request_cli import close_shared_client

async def main():
    urls = [f"https://api.example.com/users/{i}" for i in range(1, 51)]
    responses = await run_parallel(
        *[lambda url=url: make_request(url, total_timeout=30, max_body_bytes=1_000_000)
          for url in urls],
        limit=20)
    assert [r.status_code for r in responses] == [200] * 50
    await close_shared_client()

asyncio.run(main())
```

**Closing**: `make_request` keeps a pool of clients, one for each domain, and
closes by itself those not used for 30 s or beyond the last 100. Call
`await close_shared_client()` (from `esuls.request_cli`) before your event loop
ends: it closes the clients, the sessions and the browser of that loop, and
forgets the cookies of `keep_cookies=True`. `AsyncRequest` closes itself.
`close_domain_client(url)` closes the pooled client of one domain. With either,
an attempt in progress ends as if its connection was lost, and is repeated like
after a network error (a POST is not, also if it had its connection and only waited for its distance
from the one before, with `rate_limit`); a call that waits between two attempts, or for its turn, goes on.

### Requests per second

`rate_limit=50` starts at most 50 requests per second to each site, one every 20 ms;
`0.2` is one every 5 s. It is an `int` or a `float`, more than 0. Without it many calls at once go
as fast as the site answers.
Pass it for a site that says how many it takes, or that answers 429: of 1000 calls at
once to one that takes 50 per second, half were lost after their 3 attempts; with
`rate_limit=45` none, in 23 s. Stay a little under what the site takes, as not all the
requests need the same time to get there.

It is a parameter of the three functions, and of `Client(rate_limit=)` and
`AsyncRequest(rate_limit=)`, not of their requests.

```python
import asyncio
import time
from esuls import Client

async def main():
    async with Client(rate_limit=50, total_timeout=None) as client:
        began = time.monotonic()
        pages = await asyncio.gather(
            *[client.get(f"https://api.example.com/users/{i}") for i in range(1, 21)])
        assert time.monotonic() - began >= 19 / 50    # the last one is 19 distances after the first
    assert [page.status_code for page in pages] == [200] * 20

asyncio.run(main())
```

- **Evenly**: never two start together, also after a time without requests. With httpx and
  HTTP/1.1 they are not sent together either: one that had to wait for its connection keeps its
  distance from the last one sent. For the others see "What can still arrive together", below.
  Those that wait go in the order in which they came; one that is cancelled leaves its place
  to the next.
- **A little fewer than asked**: from a server on the same computer, 44 per second for 45, about
  90 for 100 and 380 for 500. Fewer still if the site closes every connection and they do not
  take all the same time: with 0.2 to 0.4 s for each, 4 for 5 and 13 for 15.
- **What counts**: each attempt, the repeated ones too. A redirect is part of its attempt and
  goes at once, also to another site: if every page has one, the site gets twice as many. In a
  browser a page is one, whatever it loads.
- **A site** is the scheme, the host and the port: `https://example.com`, `http://example.com`,
  `https://www.example.com` and `https://example.com:8443` are four. `https://Example.com` and
  `https://user:password@example.com:443` are the first one. Write a name always in the same way:
  `münchen.de` and `xn--mnchen-3ya.de`, or `example.com` and `example.com.`, count as two.
- **Who shares it**: the calls of the same `Client` or `AsyncRequest`; of the functions, all
  the calls in the event loop that pass it, whichever the function. With a proxy or without. If
  they pass different values, that of a call says how long after the request before it goes; a
  site without requests for a minute, or for the longest distance asked for it, is forgotten,
  and one that then asks for a longer distance goes at once. There is one queue for the functions:
  a `make_request_cffi` that waits, as 10 are in progress, stops a `make_request` behind it too.
  Two clients, two event loops or two programs do not know of each other: to give a site
  50 per second, pass 25 to each.
- **`total_timeout`** (300 s) counts the wait too, `timeout_request` does not. A call whose turn
  would come after it ends at once, like one whose `Retry-After` does not fit. 1000 calls at
  once with `rate_limit=2` take 500 s, and 400 of them would end so: pass `total_timeout=None`,
  or 600.
- **20 at once**: with `rate_limit` at most 20 attempts to a site are in progress, 10 with
  `make_request_cffi` and `Client("cffi")`. The others wait, and a site that hangs and then
  answers again gets them at their distance, not all together. So a slow site gets less than
  you ask: with answers of 1 s 20 requests per second, whatever the `rate_limit`, with HTTP/2
  too. And of the calls to a site that never answers, 20 at a time fail after
  `timeout_request`, until `total_timeout` ends the others.
- **What can still arrive together**: with HTTP/2, curl_cffi and Playwright the distance is
  between the moments in which the requests start, and those that then wait for the same thing go
  when it is there: the first connection to a site of HTTP/2, 20 at most, a connection of
  curl_cffi, 10, or Chromium that is starting, 20. With `rate_limit=45` and 0.3 s to connect they
  were 20 with HTTP/2, and 10 with curl_cffi. If a site does not take them, `http2=False` with
  httpx keeps the distance from the first one.

## Parameters

Pass `url` first and everything else by name. **R** `make_request`,
**A** `AsyncRequest.request`, **C** `make_request_cffi`,
**P** `make_request_playwright`.

| Parameter | Default | R | A | C | P | |
|---|---|---|---|---|---|---|
| `url` | | x | x | x | x | |
| `method` | `"GET"` | x | x | x | | |
| `headers` | | x | x | x | | |
| `cookies` | | x | x | x | | Dict. See [Cookies](#cookies-and-sessions) |
| `params` | | x | x | x | | Added to the query, see below |
| `json_data` | | x | x | x | | JSON body |
| `data` | | x | x | x | | Raw body, `str` or `bytes` |
| `form_data` | | x | x | | | Form fields. Wins over `data` |
| `files` | | x | x | | | `{field: (filename, content, content_type)}` |
| `add_user_agent` | `False` | x | x | | | The `User-Agent` of a recent Chrome on Windows, always the same. It replaces yours |
| `follow_redirects` | `True` | x | x | | | The other two always follow |
| `proxy` | | x | x | | | Proxy URL. The user and the password can be written as they are: only a `%` followed by two hexadecimal digits has to be `%25` |
| `verify_ssl` | `True` | x | | x | | `False`: no certificate check, never with secrets. `AsyncRequest(verify_ssl=)` |
| `http2` | `True` | x | | | | `AsyncRequest(http2=)` |
| `keep_cookies` | `False` | x | | x | | |
| `timeout_request` | 60, 60, 30, 15 | x | x | x | x | Seconds, see [Limits](#limits) |
| `total_timeout` | 300 | x | x | x | x | Seconds, or `None` |
| `rate_limit` | `None` | x | | x | x | Requests per second to the site, see [Requests per second](#requests-per-second). `AsyncRequest(rate_limit=)` |
| `max_attempt` | 3 | x | x | x | x | |
| `exception_sleep` | `None` | x | x | x | x | Seconds between attempts, more after a 429. `None`: 2, 4, 8, then 10. See [When a request is repeated](#when-a-request-is-repeated) |
| `jitter` | 0.1 | x | x | x | x | |
| `retry_status_codes` | | x | x | x | x | More statuses to repeat |
| `no_retry_status_codes` | | x | x | x | x | Statuses not to repeat |
| `retry_post` | `False` | x | x | x | | Repeat POST and PATCH too |
| `force_response` | `False` | x | x | x | x | |
| `json_response` | `False` | x | x | | | |
| `json_response_check` | | x | x | | | |
| `skip_response` | | x | x | | | |
| `max_body_bytes` | 100 MB | x | x | x | | |
| `wait_seconds` | 2 | | | | x | |

### How `params` are sent

- Only `None` values are left out. `0`, `False` (as `false`) and `""` are sent.
- A list repeats the key (`tag=a&tag=b`), an empty one adds nothing; a dict is
  sent as JSON.
- The query already in `url` stays as written, so a signed URL stays valid. A
  key given again in `params` replaces it, also with an empty list, which so
  removes it; `None` does not.
- `make_request_cffi` may rewrite percent-encoding that is not needed (`%41`
  becomes `A`).

**Secrets**: the standard `logging` of httpx2, at INFO, prints the whole URL,
`params` included. Silence it with
`logging.getLogger("httpx2").setLevel(logging.WARNING)`, or send the key in a
header. esuls's own log lines print `url` as you wrote it, without `params`.

```python
import asyncio
import logging
from esuls import make_request
from esuls.request_cli import close_shared_client

logging.getLogger("httpx2").setLevel(logging.WARNING)

async def main():
    # /echo answers with the query it received
    response = await make_request(
        "https://api.example.com/echo?page=1&sort=name",
        params={"page": 2, "active": False, "q": "", "cursor": None})
    assert response.text == "sort=name&page=2&active=false&q="
    await close_shared_client()

asyncio.run(main())
```

## Upgrading from 0.40

| Before | Now | For the old behaviour |
|---|---|---|
| A proxy of the environment that is not a valid URL, as `http://host:80:user:password` in `HTTP_PROXY`: the error could show the password | It names the variable, and does not show what it has. In `make_request` and `AsyncRequest` the exceptions have the same types; in `make_request_cffi` the text of curl stays, with `...` for the URL and for the words that are a part of the user or of the password, also if the URL is valid | |
| A proxy of the environment whose password has digits and then `/`, `?` or `#`, as `http://user:12/34@host:80`: `make_request` and `AsyncRequest` looked for a proxy `user` at port 12, and failed | `httpx2.InvalidURL`, if the port is the end of the URL, also for a request that would not use that proxy, unless `NO_PROXY` is `*` | `%2F`, `%3F`, `%23` |
| With a SOCKS proxy, the debug log `httpcore2.socks` had the user and the password | `auth=(...)`, in the whole process: also for the httpx2 clients that are not of esuls | |
| The `name` that `download_icon` returns could have a path, `../` too, from a `%2F` in the URL or from `filename`, and characters that a file cannot have | It is one file name, of 255 bytes at most: of `../a.png` it is `a.png`. If nothing is left, as for `https://example.com/`, it is `icon.png`, that was `.png` | For a `filename` with a folder, add the folder to `name` |
| `download_icon` took the extension away from a type that it does not know: `a` for `a.bmp` | `a.bmp` | |

With HTTP/2, in `make_request`, `AsyncRequest` and `Client("httpx")`
(with HTTP/1.1 none of this changes):

| Before | Now | For the old behaviour |
|---|---|---|
| In `make_request` and `Client`, a header that is refused before it is sent, as `TE: gzip`, made its call fail, and could spoil the connection: the next calls on it, or those in progress, failed too | Only its call fails, with the same error | |
| A header with an empty name raised `IndexError` | The call fails as with HTTP/1.1: it returns `None`, or raises `NetworkError` in a `Client`. See [When it fails](#when-it-fails) | |
| A line break or a `\0` inside the value of a header, or a space, a `:` or a control character (a tab, `\x01`, `\x7f`) inside its name, or a `Content-Length` that is not a number, was sent: the site could close the connection, for all the calls on it | It is not sent, and only its call fails, as with HTTP/1.1. Also with a site that accepted it | |

## Upgrading from 0.39

| Before | Now | For the old behaviour |
|---|---|---|
| A call could raise an error of `h2` (`ProtocolError`, or one of its subclasses): if another was cancelled as it began their HTTP/2 connection, or if the site broke HTTP/2 while it sent the body | It is a failure of the network as any other: repeated, POST and PATCH only with `retry_post=True`, and if no attempt is left the call returns `None`, or raises `NetworkError` in a `Client` | |
| In an `AsyncRequest`, a header that is refused before it is sent with HTTP/2, as `TE: gzip`, made its call fail, and could spoil the connection: the next calls on it, or those in progress, failed too | Only its call fails | |
| An `AsyncRequest` had 20 connections in all | 20 for each site and 200 in all, or fewer if there are others: see [Limits](#limits). Many calls at once to many sites end sooner, and each site gets more of them at once: 20, where it had its part of 20 | `limit=20` in `run_parallel`: 20 calls at a time |
| An `AsyncRequest` had up to 20 open files, and 10 when it was not used | Up to 200 connections for one alone, also when it is not used, and each is an open file | The same `limit`; and close it, or use `async with`, when its calls are over |
| Through a proxy of the environment, `HTTPS_PROXY`, an `AsyncRequest` had 20 connections to the proxy | Up to 200. One tunnel carries the calls to a site of HTTP/2, where there were up to 20: if the site closes it just as they go, that attempt of all of them fails | The same `limit` |
| An `AsyncRequest` used in a second event loop, without having been closed, lost the first calls with "Event loop is closed" | It opens new connections, and those of the first event loop are left to the garbage collector of Python | `async with`, in each event loop: they are closed at its end |

## Upgrading from 0.37

`make_request`, `AsyncRequest` and `Client("httpx")` are on httpx2, that Pydantic
goes on with: httpcore, which httpx is built on, is no longer released. Nothing
changes in how they are called, and `"httpx"` stays the name of the kind.

**Look first for `getLogger("httpx")`** in your program. The logger is now
`httpx2`, and those under it `httpcore2`: where only the old one is silenced, the
URLs are printed again, with the keys in their `params`.

| Before | Now | For the old behaviour |
|---|---|---|
| `esuls[http]` installed httpx, httpcore, certifi and sniffio | It installs httpx2 and httpcore2 | If your program imports one of them, install it yourself |
| `error.__cause__` of a `NetworkError` was an exception of httpx | One of httpx2, with the same name | `except httpx2.ConnectError`: those of httpx no longer catch it |
| `User-Agent: python-httpx/0.29.0` | `python-httpx2/` and its version. The other headers and their order are the same | `headers={"User-Agent": "python-httpx/0.29.0"}` |
| With `http2=True` the TLS handshake offered `http/1.1`, then `h2` | `h2`, then `http/1.1`, as browsers do. A site that reads fingerprints sees another one | `http2=False`: nothing changes there |
| With many calls at once to one site, nearly each one had a new connection, and the event loop stopped for seconds: 1000 took 14 to 23 s | They go on the same 20 connections, in 7 s. A site that limits the requests answers 429 sooner: one that takes 50 per second refused 494 of the 1000 for good, and they were 6 | `rate_limit=45` loses none, see [Requests per second](#requests-per-second). Or fewer calls at once: 50 at a time go as they did |
| With `https://`, `http2=True` and no proxy, a call waited for one of the 20 connections without a limit | After `timeout_request` (60 s) that attempt fails, as with `http://` | A larger `timeout_request`, or fewer calls at once |
| Many calls at once to an `http://` site seldom used a connection again | They do, as with `https://`: if the site closes it just then, that attempt fails, and a POST has only one | `headers={"Connection": "close"}`: a new connection for each request |
| Of a gzip body in several parts, `content` had the first | It has them all | |
| A gzip body cut short, or followed by something else, was returned as far as it could be read | The attempt failed, as for any body that cannot be read | `headers={"Accept-Encoding": "identity"}`: the site does not compress |
| A zstd body was returned compressed, also with an `Accept-Encoding: zstd` of yours, unless `zstandard` was installed | It is decompressed: do not do it again. `zstd` is never asked for, unless you do | |
| A page with `charset=utf-7` was read as UTF-7 | As UTF-8 | `response.content.decode("utf-7")` |
| Of `NO_PROXY`, `10.0.0.0/8`, `*.example.com` and `[::1]` were not understood, or raised an error | They are followed: these requests do not go through the proxy any more | Take them out of `NO_PROXY` |
| With `follow_redirects=False`, a redirect to a URL that is not valid was an error | It is the response | |
| A name such as `xn--ls8h.example` (an emoji) failed at once | It is asked for as any other | |
| A name that cannot be (`xn--a.example`) and a redirect to `mailto:` failed at once, with `InvalidURLError` in a `Client` | They are repeated as a network error, `NetworkError` | |
| An `https://` proxy was checked with the certificates of certifi | With those of the system, as the sites were already | `pip install certifi`, and `SSL_CERT_FILE` with the path of `certifi.where()`: for the sites too |

## Upgrading from 0.35

From 0.34.1 too: up to 0.35 the requests did not change.

`esuls[scraping]` no longer installs fake-useragent. Uninstall it if nothing else
of yours uses it.

| Before | Now | For the old behaviour |
|---|---|---|
| Without `exception_sleep` it waited 10 s between attempts, 5 in `make_request_cffi` and `make_request_playwright`; after a 429 more, up to 120 | 2 s, then 4, 8, and 10 from there on, after a 429 too. A call that fails three times waits 6 s in all | `exception_sleep=10`, or 5: as before, after a 429 too |
| `Retry-After` was ignored | It waits what the server asks, also with an `exception_sleep` that is less. If that does not fit in `total_timeout` (300 s), the call ends at once | No option |
| `download_icon` waited 10 s and 10 s between its 3 attempts, or 10 and 20 after a 429 | 2 and 4 s, or what `Retry-After` asks: up to 300 s in all | No option. `asyncio.timeout` for a limit |
| `add_user_agent=True` sent a `User-Agent` at random at each call, two times in three of a phone or a tablet: a site could answer with its mobile page. `download_icon` did too | One, of Chrome on Windows | Without `add_user_agent`, `headers={"User-Agent": UserAgent().random}`, with fake-useragent installed |
| `text` was ready with the `Response` | It is made when it is first read, and kept; to compare, copy or pickle the response reads it. It takes 3 ms a MB, 30 if the body is not text | Read `response.text` as soon as you have it |
| `vars(response)` had the fields | It has no `text` until it is read, and has private names: `Response(**vars(response))` raises `TypeError`. Not with `make_request_playwright`, where nothing changes | `dataclasses.asdict(response)`, or `dataclasses.replace(response)` for another one |

## Upgrading from 0.34

| Before | Now | For the old behaviour |
|---|---|---|
| An error could show the password of `proxy`: in `Client("cffi")`, and in `make_request` and `AsyncRequest` for one that is not a valid URL | None does. The exceptions have the same types, with another text | |
| Some passwords did not work as they are: with `/`, `?` or `#` anywhere, with `[` or `]` in `Client`, with a space or an `@` in `Client("cffi")` | They do. Percent-encoded, they work as before | |
| `Client` refused a `socks://` proxy | `"cffi"` takes it as SOCKS 4, `"playwright"` as SOCKS 5 | |
| `Client("cffi")` with an old curl_cffi sent an empty user and password to `http://@host:port` | It sends none | |
| `Client("cffi")` and `make_request_cffi(keep_cookies=True)` could go on sending a cookie that the site had deleted | They do not | Pass it in `cookies=` |
| `close_shared_client`, `close_domain_client` and the end of an `AsyncRequest` left open, until the end of its call, a connection through a proxy that had failed, or opened after an earlier closing | They close them all | |
| With httpx, through a proxy whose TLS handshakes failed, calls beyond the 20 connections waited `timeout_request` for one that never came | They go on with a new client, and it does not count as an attempt | |
| One such failure closed, at the end of the calls in progress, the good connections of that client too | Ten do | |

`make_request_playwright` and `Client("playwright")`: tf-playwright-stealth is
gone. Uninstall it if nothing else of yours uses it.

| Before | Now | For the old behaviour |
|---|---|---|
| With Playwright 1.66, two pages in five failed with `net::ERR_INVALID_ARGUMENT`, and were repeated | They open | |
| The site was told Chrome 92 to 99, on a system at random, and `HeadlessChrome` after a redirect | The page and its frames see the Chromium installed, also after a redirect | No option |
| `Accept-Language` was a language at random: a page could come in any | `en-US,en` for the page and its frames | No option |
| Scripts wrote dates and numbers (`Intl`) in the language of the system | In `en-US` | No option |
| `Referer` was a search engine at random, `DNT` 0 or 1 | The page is asked without them | No option |
| A frame that a script fills with `srcdoc` stayed empty | It has its content | |
| `navigator.plugins`, `window.chrome` and the WebGL card were invented | Those of a Chromium without a window: no plugins, no `window.chrome`, SwiftShader | No option |

## Upgrading from 0.33

Or from 0.32, whose requests were the same.

| Before | Now | For the old behaviour |
|---|---|---|
| POST and PATCH were repeated | Sent once | `retry_post=True` |
| Every status that was not 2xx was repeated | Only 408, 429 and 5xx (and network errors) | `retry_status_codes=list(range(300, 600))` |
| With `json_response=True`, a 2xx without the expected JSON was repeated | `None` at once | Call again yourself |
| Playwright repeated a page left on a 3xx | It waits for the cookie challenge, up to `timeout_request` more, and does not repeat | `retry_status_codes=[301, 302, 303, 307, 308]` |
| A redirect loop, or an `ftp://` URL, was repeated | `None` at once. A redirect to a URL that cannot be requested may still be repeated | No option |
| An invalid URL raised in `make_request` and `AsyncRequest`; `make_request_cffi` and Playwright repeated it | `None` at once, with a warning | No option: check for `None` |
| `make_request_cffi` took `example.com` as `http://example.com`; it and Playwright read `file://`; Playwright opened `data:` and `127.0.0.1:8000` too | `None`: only `http://` and `https://` | Write the scheme. Read files with `open` |
| `make_request_cffi` and Playwright gave `None` for a mistake in the call, such as a `url` that is `None`; cffi sent NaN in `json_data` | It raises | Catch the exception. For NaN, send the body with `data=` |
| `json_response_check` accepted a list or a string that contained the key; a number raised | Only an object with the key: otherwise `None` | Leave it out, and check `response.json()` yourself |
| `AsyncRequest` took an `httpx.URL` as `url` | `TypeError` | Pass `str(url)` |
| Playwright waited the same after a 429 | The wait grows | No option |
| `make_request`, `AsyncRequest`: `max_attempt` 10 | 3 | `max_attempt=10` |
| No limit for the whole call | `total_timeout` 300 s | `total_timeout=None` |
| `make_request`, `AsyncRequest` dropped `0`, `False`, `""` and other empty values from `params` | Only `None` is left out | Leave those keys out |
| `make_request_cffi` sent `None` as `"None"` | Left out | `params={"key": "None"}` |
| With `params`, the query already in `url` was lost or rewritten | Kept | Remove it from `url` |
| `make_request` and `make_request_cffi` passed cookies to the next calls, cffi also those in `cookies=` | Forgotten at the end of the call | `keep_cookies=True`, or `AsyncRequest` |
| `AsyncRequest` calls with `proxy` did not share cookies | They do | Use `make_request` for those calls |
| `esuls[http]` took any version of anyio | 4.16.0 or later: with the others a call could go on after `total_timeout` | No option |
| Private names (`_...`) could be imported or patched on `esuls.request_cli` | They are in its modules: `_httpx`, `_cffi`, `_playwright`, `_client`, `_errors`, `_retry`, `_state`, `_url`, `_response`. `_req_loop_state()` returns an object, not a dict | Import or patch them there. `_get_domain_client` is now `_domain_client`; `_reset_playwright_browser` is gone |
