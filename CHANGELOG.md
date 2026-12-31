# Changelog

## 0.40.1 — 2026-12-31

What to look for in a program:
[From 0.40](https://github.com/IperGiove/essential/blob/main/docs/requests.md#upgrading-from-040).

- In `make_request` and `Client`, a call with a header that is refused before it is sent with HTTP/2, as `TE: gzip`,
  could make the other calls on its connection fail. Now it fails alone, as in an `AsyncRequest` since 0.40.0.
- With HTTP/2 a line break or a `\0` in the value of a header, or a space, a `:` or a control character (a tab, `\x01`,
  `\x7f`) in its name, or a `Content-Length` that is not a number, was sent, and the site could close the connection for
  all the calls on it. Now it is refused before, as with HTTP/1.1, and only its call fails.
- With HTTP/2 a header with an empty name raised `IndexError`. Now the call fails as with HTTP/1.1: `None`, or a
  `NetworkError` in a `Client`.
- The password of a proxy of the environment, as `HTTP_PROXY`, was in the errors, in the log and in the reports of the
  probe if the URL was wrong. Now they do not show it, and those of httpx2 name the variable.
- With a SOCKS proxy, the debug log of httpcore2 had its user and password. They are left out.
- `download_icon`: the `name` it returns could have a path, as `../../a.png`, from a `%2F` in the URL or from
  `filename`, and who saves with it would write out of the folder. Now it is always one file name, of 255 bytes at
  most. `a.bmp` keeps its extension, that was lost.

## 0.40.0 — 2026-12-29

What to look for in a program:
[From 0.39](https://github.com/IperGiove/essential/blob/main/docs/requests.md#upgrading-from-039).

- A call could raise an error of `h2`, and stop a whole `gather`: if another was cancelled as it began their HTTP/2
  connection, or if the site broke HTTP/2 while it sent the body. Now it is a failure of the network as any other:
  repeated, POST and PATCH only with `retry_post=True`.
- An `AsyncRequest` is as fast as `make_request` with many sites: 1000 calls at once to 200 sites, that answer in
  50-200 ms, take 1 to 3 s, and took 7 with http, 17 to 19 with https, 14 with HTTP/2. It has 20 connections for each
  site and 200 in all, where it had 20 in all; with other `AsyncRequest` open in the process, fewer:
  [Limits](https://github.com/IperGiove/essential/blob/main/docs/requests.md#limits).
- 20 calls to a site that hangs took all the connections of an `AsyncRequest`, and its calls to the other sites
  failed. If no other `AsyncRequest` is open it now takes 10 such sites; from 10 open on, one is still enough.
- In an `AsyncRequest`, a call with a header that is refused before it is sent with HTTP/2, as `TE: gzip`, could make
  the other calls on its connection fail. Now it fails alone.
- An `AsyncRequest` used in a second event loop without having been closed lost the first calls. It loses none.

## 0.39.0 — 2026-12-29

- `rate_limit`, in `make_request`, `make_request_cffi`, `make_request_playwright`, `Client` and `AsyncRequest`: at
  most so many requests per second to each site, evenly spaced, and no more than 20 in progress, 10 with curl_cffi.
  With httpx and HTTP/1.1 they are sent at that distance; with HTTP/2, curl_cffi and Playwright they start at it, and
  some can arrive together as a connection is made. By default there is no limit, as before.
  Of 1000 calls at once to a site that takes 50 per second about half were lost, and with `rate_limit=45` none, in 23 s:
  [Requests per second](https://github.com/IperGiove/essential/blob/main/docs/requests.md#requests-per-second).

## 0.38.0 — 2026-12-28

The requests and the probe are on httpx2, that Pydantic goes on with, in place of httpx: httpcore, which
httpx is built on, is no longer released, and some of its faults lose calls or stop the event loop.
What to look for in a program, first of all for `logging.getLogger("httpx")`:
[requests](https://github.com/IperGiove/essential/blob/main/docs/requests.md#upgrading-from-037),
[probe](https://github.com/IperGiove/essential/blob/main/docs/probe.md#upgrading-from-037).

- `esuls[http]` installs `httpx2[http2]`, no longer httpx, httpcore, certifi and sniffio.
- 1000 calls at once to one site take 7 s, and took 23 with http and 14 with https, on 20 connections and not
  on 621 to 1000; those of one `AsyncRequest` to 200 sites 7 s, and took 20. The event loop stopped for up to
  9 s, now for less than one. A site that limits the requests per second answers 429 sooner: send it fewer at once.
- What a site sees changes in two things: the `User-Agent`, `python-httpx2/` and its version, and with
  `http2=True` the order of the protocols in the TLS handshake.

## 0.37.0 — 2026-12-27

What to look for in a program:
[From 0.36.0](https://github.com/IperGiove/essential/blob/main/docs/db.md#from-0360).

### Wrong values: a write that went in before one called earlier

A `save`, a `delete` or an `update_fields` that found the file busy joined the ones that waited, and
those may have stood before a `save_batch`, an `update_many` or a `transaction()` called meanwhile:
`save(other)` while another program wrote, then, a moment later, `save_batch([k=2])` and `save(k=3)`,
left k=2.
Now the writes of an event loop are done in the order in which they are called, on all the tables
of a file. So also where the older value could stay in other ways:

- a `save` called before a `save_batch`, as a group was being saved, or with `synchronous="FULL"` in the
  same moment, was written after it;
- any write, every 10 ms, let the other tasks run before it wrote, and what they saved then went first;
- a `save` called just as a `transaction()` ended went before the write that waited for that end;
- a group that SQLite had undone (a full disk), or whose first write had waited its 30 s, went to the end
  of the line.

Writes that wait next to each other still share one COMMIT. A `save` between two batches has one of its
own, where it shared that of the others.

A write now lets the other tasks run after it, no longer before. So a `save`, a `delete`, an `update_fields`,
or an `update_many` or `delete_many` of one row, that is cancelled there, as when an `asyncio.timeout()`
ends a loop of them, is in the file although it raises `CancelledError`.

### A damaged index: rows that no filter found, and `database disk image is malformed`

A class adds `paid: str = "true"` to a table that has rows, and a later one declares it `bool`. If
the file had been used before by a class with a `NewType` or a `type X = ...`, the default in the table
became 1 without the rows older than the field, which read it from there, and an index on it kept the old
value: `count(paid=True)` was 0, and a `save` that changed the field of one of them, or a `delete`,
raised `database disk image is malformed`. Since 0.34.2; since 0.32.0 if the `bool` is itself such an
alias, and for a field that esuls up to 0.28 had added with a default, when the first class to use the
table declared it without the alias, when a UNIQUE had the value already, or, for a `str`, when less than
half of the texts were in quotes.

Now those rows are written first, in the same transaction: once, at the first use of the table, which on
one of millions of rows takes seconds.

A row that a UNIQUE or a CHECK of the table refuses with the new value keeps the old one: it reads the
same, but a filter may not find it, and a warning says so. In 0.36.0 the rows older than the field were
found all the same, if no index was in the way. When a CHECK refuses one for a `bool`, and no UNIQUE
refused one before, the default stays too, and an INSERT without the field goes on. For the other types,
and in a table without rows, a CHECK is not looked at, as in 0.36.0: the default changes, and such an
INSERT fails. With the CHECK out of the table, the next use puts the rows right, but those of a `str`,
which keep the quotes. So do, with no CHECK and no warning, the rows older than a text field that esuls up
to 0.28 had added as an alias, if a later version has used the table with the field declared `str`: 0.36.0
read them without. "From 0.36.0", below, says what to run.

**A file already hit**: the values in the rows are right, only the index is not. This version makes the
indexes of a table again if one that it happens to read is wrong, but it does not read them all: after a
first use run `PRAGMA integrity_check`, and `REINDEX` if it reports anything of an index, or if there is
one with a `WHERE` on the field. More in
[From 0.36.0](https://github.com/IperGiove/essential/blob/main/docs/db.md#from-0360).

### With `strict_schema=True` a program may not start: what is no longer in the class is told

An index, a `unique`, a `__unique_together__` or a CHECK taken out of the class stays in the table,
where the last three go on refusing rows, and nothing said so. Now the first use of the table logs a
warning for each, that names it and says how to drop it in a migration, and with
`strict_schema=True` it raises RuntimeError, as for the other differences. Declare it, or drop it.

A UNIQUE or a CHECK of a table made by hand is told too, as a foreign key and a NOT NULL already
were: it is enforced, nothing in the file says who wrote it, and the class can declare it. An index
of your own is not: one named in a file of `migrations`, or that has not a name of esuls's,
`idx_<table>_<column>`, `idx_…_unique`, `uq_…`.

Each class is compared by itself: with two on one table, what only the first declares is told for the
second, which with `strict_schema=True` raises. Declare it in both, or give `strict_schema=True` to the
first only.

A class that has not changed gives no new line on a table made by any version from 0.4.0 on, but for
one case: a CHECK given as text with a `:word` in it, as `CHECK (tag <> ':x')`; not with a letter, a
digit, a `_` or a `:` before it, nor a `:` after. From 0.26.0 to 0.30.0 the table got
`CHECK (tag <> 'NULL')` in its place, which since refuses that word, and is told now. For a `\:x` it got
`':x'`: take the `\` out of the class.

### A loop of calls that all fail lets the other tasks run

Every 10 ms or so, as one of calls that succeed. Not so before with an object of another class, a value that is
no member of its Enum, an unknown column, and with `conn=` whatever the error: an import of bad rows with
`skip_errors=True` held the program to its end, and no `asyncio.timeout()` could stop it.
A cancellation that comes there takes the place of the error, or of the False; with `conn=` the call tells
its own, and the cancellation comes at the next write, at the end of the block or where the task waits.

### Fixed

- **A False that read back True, and numbers compared as text, when two classes take turns on a
  table** that has a `bool`, an `int` or a `float` in a TEXT column: an `AsyncDB` of class A, one of
  B, then one of A again, as in a program that makes one for each request. The last did not know that
  the column is TEXT: `delete_many(n__gt=9)` compared text. Each class has now one description of the
  table for as long as the program runs, and the table is not checked again when they take turns, nor
  described. Such a request takes as long as with one class: 0.25 ms with 5 columns, where it took
  0.53, and 0.52 with 40, where it took 1.6.
- **`synchronous="FULL"`: what `conn.commit()` saved in a block that then raised could be lost in a
  power cut**: it had no fsync until a later write of the file. Now a block has ended when what it
  saved is on the disk, however it ends: a cancellation too goes on after that fsync. If the fsync
  fails, the exception of the block is still the one that is raised, with a note that says so, and
  there is an error in the log.
- **A `transaction(read_only=True)` block could read two moments of the file.** It accepted
  `conn.commit()`, `conn.rollback()` and a `COMMIT`, an `END` or a `ROLLBACK` in SQL, and the next
  read saw what was written since. They raise InvalidRequestError now, as in the other blocks for
  those in SQL, and the block goes on with what it was reading. After a `with conn.begin():`, whose
  end is one of them, the next read raises it. The time of a block goes from 12 to 31 µs with
  nothing in it, from about 65 to 85 with one SELECT, and 3 µs more for each other statement.
- A table made by hand could not be used, OperationalError, if one of its indexes had a `"` in its
  name.
- **SQLAlchemy 2.1**: `__like` on a field that is not text (a number, a date, `bytes`) and the first use of a
  table called what 2.1 warns it will take away. The answers are the same. In SQL of your own,
  `db.col("n").like("1%")` on such a field has that warning from SQLAlchemy: write
  `sa.type_coerce(db.col("n"), sa.Text).like("1%")`.

## 0.36.0 — 2026-12-27

### Faster

- A large body, with every client but Playwright: `text` is made when it is first
  read, not for each response. A PDF of 50 MB takes 0.2 s instead of 1.8, the
  event loop does not stop, it did for 1.6 s, and the memory needed is that of the
  body, not five times as much.
- With `json_response=True` the JSON is parsed once, not twice: the first
  `response.json()` gives what was checked.
- `import esuls` and `from esuls import make_request` load SQLAlchemy only when a
  name of the database is used. If you write `esuls.AsyncDB` in a coroutine, the
  first time stops the event loop for the 0.4 s that the import took: write
  `from esuls import AsyncDB` at the top.
- `download_icon` stops reading a body at its limit of 10 MB: it downloaded up to
  100 first.
- `esuls-probe full`: the headers, exposed, cors, methods and paths checks share
  their connections, 21 in place of 34 in a run of 497 requests.

### Fixed

- With an `exception_sleep` that is not a whole number, a call that got more than
  1024 times a 429 raised `OverflowError`.
- `esuls-probe`: a request ends after 3 times `--timeout`. An answer sent a byte at
  a time held the run for ever.
- `esuls-probe auth` stops after 3 attempts that time out, if the base URL sends no
  status and headers either. It sent them all.
- `esuls-probe`: a compressed body is inflated only as far as it is kept: 100 MB of
  zeros in a small answer took 149 MB of memory.

### Changed

- Before it repeats a request, a call waits what the server asks with
  `Retry-After`. Without it, 2 s, then 4, 8, and 10 from there on: it was 10 s
  each time, or 5, and more after a 429. A call that fails three times waits 6 s,
  not 20. An `exception_sleep` that you pass does what it did, after a 429 too,
  unless `Retry-After` asks for more.
- A `Retry-After` that does not fit in what is left of `total_timeout` ends the
  call at once, with the answer it had.
- `download_icon` has these waits too, and no parameter for them: 2 and 4 s
  between its 3 attempts, or what `Retry-After` asks, up to 300 s in all. It was
  10 and 10, or 10 and 20 after a 429.
- `add_user_agent=True` sends the `User-Agent` of a recent Chrome on Windows, the
  same with every extra. It was one at random from a list of April 2025, that is
  no longer updated: phones two times in three, and Chrome 39 on an iPhone.
  Without `esuls[scraping]` each call logged a warning.
- `esuls[scraping]` no longer installs fake-useragent.
- `esuls-probe` asks for `gzip` and `deflate` only, also with a `client=` of yours,
  and decodes one layer of them. A body in `br` or `zstd`, or compressed twice, is
  kept as it arrives: what a check looks for in it is not found.
- `esuls-probe full`: a server that limits the requests of one connection can
  answer 429 to a check that it let through.

"Upgrading from 0.35" says what a caller can notice, of
[the requests](https://github.com/IperGiove/essential/blob/main/docs/requests.md#upgrading-from-035)
and of [the probe](https://github.com/IperGiove/essential/blob/main/docs/probe.md#upgrading-from-035).

### Docs

- [docs/probe.md](https://github.com/IperGiove/essential/blob/main/docs/probe.md)
  says how `esuls-probe` works.

### Tests

- Once a week the CI runs on the newest libraries, that a new install gets.

## 0.35.0 — 2026-12-27

### Breaks programs: `AsyncDB.save()` raises on an error

`save(item)`, without `conn=`, logged a warning and gave False on an error of the database (a
UNIQUE, a CHECK, a foreign key, a value that the column cannot hold, `database is locked`) and for
an object of another class. An `await db.save(x)` whose result nobody looked at lost the data in
silence, where `save_batch`, `update_*`, `delete*` and `save(conn=)` raised. Now it raises too:
`skip_errors` is False by default, with and without `conn=`, and `None`, the old default, is as
False. `skip_errors=True` does all that the old default did. An error that the program catches or
keeps, and does not look at, as with `gather(…, return_exceptions=True)`, has no warning in the log
any more. What to look for in a program:
[From 0.34.2](https://github.com/IperGiove/essential/blob/main/docs/db.md#from-0342).

### Docs

- docs/db.md says how to write in a `transaction()`: one task, the one that opened the block; what is
  slow, and `gather`, go before it, and what was read there may have changed. The code is as it was.
- And that while the disk is slow the writes of one row, and the end of a `transaction()`, run in a
  thread: `save`, `delete`, `update_fields` and the end of a block since 0.28.2, `update_many` and
  `delete_many` since 0.31.0.

## 0.34.2 — 2026-12-27

### A plain `bool`, `int` or `float` in a TEXT column

The column is TEXT where the field was a `NewType` or a `type X = ...` alias up to 0.28,
or a `str`, and the table was not rebuilt. SQLite keeps a False there as '0', a string
that is not empty: every value read back True, one saved a moment before too, and
`flag=False` did not find the rows that held 'false'. An `int` and a `float` read back as
strings. They are written, read, compared and ordered now as what the class declares,
'true' and 'false' are rewritten once, and the log says that the column is TEXT. `=`,
`neq`, `in` and `not_in` still compare text there: '10' that something else wrote in a `float`
is not found by `x=10`, which looks for '10.0'. Rebuild the column to be rid of it.

### Wrong rows deleted or updated: `conn=None` on a table with a column named `conn`

It was taken for "no connection", also as a filter: `delete_many(conn=None, n=1)` deleted
every row with `n=1`, not only those without a `conn`, and `update_many` the same;
`update_fields(id, conn=None)` gave False and changed nothing. Now None is a filter or a value
there, as any other. Tables without such a column were never touched by it.

### Fixed

- **A table that could no longer be read**: a `datetime` or a `date` in a `time` field, or a
  `time` without a zone in a `datetime` field, was saved, and every read raised ValueError.
  Now writing it is a StatementError (`save` logs it and gives False). So is a filter with it:
  it compared the text, and `delete_many(clock__lt=datetime(2026, 1, 1))` deleted what was before
  20:00.
- `on_conflict` with columns that are not unique together, `("email", "phone")` with each
  unique by itself, or one of a primary key of two, is a ValueError, as any other column that is
  not unique: SQLite refused it, and `save` gave False as if the row were wrong.
- `find(email=None)`, with `email` unique, ran on the event loop, as if one row at most had no
  email: 100,000 of them held it for a quarter of a second. It runs in a thread, as a filter on
  any index; the same of a filter by the second column of a primary key of two.
- `update_fields` sets `updated_at` to now also with an expression among the values,
  `n=db.col("n") + 1`: there it kept one given by hand. `update_many` goes on keeping it.
- **`conn.execute()` in a `transaction()`, and in a migration, stood still on indented SQL**:
  each space in front of the statement doubled the time to look at it, 0.9 s with 24 of them and
  3.6 s with 26, the event loop with it.
- `COMMIT`, `END` and `ROLLBACK` after a `;` or a U+FEFF, and `ROLLBACK TRANSACTION TO$`, whose
  `TO$` is a name, are refused in a `transaction()` as without: the block was saved, or undone, and
  then raised that it had been rolled back. In a migration, where a `BEGIN` counts too, SQLite
  stopped them, as "not authorized"; now it is the RuntimeError that says why. `ROLLBACK /* c */ TO s`,
  of a savepoint, is no longer refused for its comment, in both.

### Docs

- [docs/db.md](https://github.com/IperGiove/essential/blob/main/docs/db.md) says how the
  database works now. Its examples are run by the tests, and others check what it says of types,
  filters, errors, waits and files. The README keeps an example. What changed for who comes from
  0.34, 0.32 or 0.28, and how to get the old behaviour back:
  [Upgrading](https://github.com/IperGiove/essential/blob/main/docs/db.md#upgrading).
- `execution_options={"yield_per": n}` reads the rows of `conn.execute()` little by little with a
  `select()` of SQLAlchemy only: the README said it of `text()` too, which reads them all.
- The links of the README lead to the guides of its own version, no longer to `main`.

## 0.34.1 — 2026-12-27

### Fixed

- `close_shared_client`, `close_domain_client` and the end of an `AsyncRequest`
  no longer leave open, until the end of its call, a connection through a proxy
  that had failed, or one that a call had opened after an earlier closing.
- Calls at once, more than the 20 connections, through a proxy whose TLS
  handshakes fail: some waited `timeout_request` for a connection that nobody
  would give them. They go on with a new client. And one handshake that fails
  does not cost the others their connections any more: ten do.
- No error and no line of our log shows the password of the `proxy=` you pass.
  `Client("cffi")` failed for a space or an `@` in it, and the error showed the
  whole URL; that of `make_request` and `AsyncRequest` did for a proxy that
  cannot be one, as `host:port:user:password`. Such passwords work now, with no
  need to percent-encode them.
- `Client(proxy=)` refused proxies that work: with `[`, `]`, `/`, `?` or `#` in
  the password, and `socks://` with `"cffi"` and `"playwright"`. `/`, `?` and `#`
  did not work in `make_request` and `AsyncRequest` either.
- `Client("cffi")` and `make_request_cffi(keep_cookies=True)` kept sending a
  cookie that the site had deleted: always with curl_cffi 0.16 or later, that a
  new install gets, and with the others if it was in a redirect. A request in
  progress during the deletion no longer puts it back.
- A call of `make_request`, `AsyncRequest` and `Client()` takes a quarter less
  CPU: `esuls[http]` installs sniffio, that httpcore looks for four times in each
  request and nothing brought any more.
- With Playwright 1.66 two pages in five of `make_request_playwright` and
  `Client("playwright")` failed with `net::ERR_INVALID_ARGUMENT`, and were
  repeated: tf-playwright-stealth sent an `Accept-Encoding` drawn at random, and
  Chromium now refuses those with a `*`.
- With Playwright a page and its frames see the Chromium that is installed, in
  English. They were told a Chrome from 92 to 99, a language and a `Referer` at
  random, and `HeadlessChrome` after a redirect; scripts wrote dates and numbers
  in the language of the system; and frames filled with `srcdoc` stayed empty.

- `esuls[pdf]` installs a pypdf before 6.20: from that one on, 7 included, the
  report of the covered text says `[20 glyphs]` in place of the text.

`esuls[scraping]` no longer installs tf-playwright-stealth.
[Upgrading from 0.34](https://github.com/IperGiove/essential/blob/main/docs/requests.md#upgrading-from-034)
says what a site saw before and sees now.

### Tests

- They run on httpx 0.29.0, curl_cffi 0.17.1 and Playwright 1.66.1, that a new
  install gets. The minimums are the same, and the tests of the requests pass on
  those too.
- The CI installs Chromium, so the tests that open real pages run there too.

## 0.34.0 — 2026-12-26

### Requests: what a caller has to check

Each of these changes what a call does.
[Upgrading from 0.33](https://github.com/IperGiove/essential/blob/main/docs/requests.md#upgrading-from-033)
says how to get the old behaviour back.

- **POST and PATCH are sent once**: after a 500 or a lost connection they could
  act twice. `retry_post=True` to repeat them.
- Only network errors, 408, 429 and 5xx are repeated, and the statuses in the
  new `retry_status_codes`. A 404 took 10 requests and 90 s.
- `max_attempt` is 3 in `make_request` and `AsyncRequest` too, it was 10. A call
  lasts `total_timeout` seconds at most, new, 300 by default: a server sending a
  byte at a time kept one going for ever.
- **Cookies are forgotten at the end of the call**: two users of one site shared
  their session. `keep_cookies=True`, or an `AsyncRequest`, to keep them.
- `params`: only None is left out (`page=0` was dropped, `make_request_cffi`
  sent "None"), and the query already in the URL is kept.
- With `json_response=True` a 2xx without the expected JSON gives None at once.
  `json_response_check` wants a JSON object with the key.
- Only `http://` and `https://` URLs are requested; any other, or an invalid one,
  gives None at once with a warning. `make_request_cffi` and Playwright could
  read local files.
- Mistakes in the call, as `json_data` that is not JSON, raise in every client.
  `make_request_cffi` and Playwright gave None after repeating them. A `url`
  that is not a str is one: `AsyncRequest` took an `httpx.URL`.
- Redirect loops and unsupported schemes are not repeated.
- Playwright waits for a cookie challenge instead of repeating the 3xx, and
  waits longer after each 429.

### Added

- `Client`: requests with httpx, curl_cffi or Chromium (`Client("cffi")`,
  `Client("playwright")`) that share cookies, connections, a proxy and a
  browser, all closed at the end of its `async with`. It returns the response
  whatever its status; when there is none, the exception says why:
  `NetworkError`, `TotalTimeoutError`, `BodyTooLargeError`, `InvalidURLError`,
  `ClientClosedError`, all of them `RequestError`. `Retry` says what is
  repeated. See
  [Client](https://github.com/IperGiove/essential/blob/main/docs/requests.md#client).

### Fixed

- `make_request` closes the clients of domains no longer asked: after 300
  domains, 300 sockets stayed open.
- A page that hangs no longer closes the Playwright browser of the other calls,
  and a browser that hangs is replaced however the call ends.
- What a server answers no longer raises or fails the call: a charset that does
  not exist, a redirect to port 99999, a cookie that is not ASCII, a header that
  curl_cffi cannot read.
- Closing the clients no longer collides with the calls that start meanwhile.
  Those in progress are repeated: `make_request` raised RuntimeError, and a
  `make_request_cffi` that waited for its turn never ended.
- Closing gets to the end if it is cancelled: connections and Chromium stayed
  open. `close_domain_client` left open the one that a call was making.
- `make_request` and `AsyncRequest` end when `total_timeout` says, or when they
  are cancelled, also if that is while they connect: some went on for ever, some
  left the connection open. The `http` extra now needs anyio 4.16.0, where the
  first of the two is fixed.
- With a proxy, an https request whose TLS handshake failed kept one of the 20
  places of its domain: after 20 of them no call to it could connect.
- `make_request` takes as `headers` any mapping, or pairs with `add_user_agent`
  too, and `AsyncRequest` sends both of two with the same name. The
  `User-Agent` of `add_user_agent` replaces yours however it is written: a
  `user-agent` was sent together with it.
- Calls that give up while Chromium starts, or cannot start, no longer leave a
  queue of launches, one after the other, that closing had to wait for.

### Docs

- [docs/requests.md](https://github.com/IperGiove/essential/blob/main/docs/requests.md)
  says how requests work now; its examples are run by the tests.
- `request_cli` is a package: import from `esuls.request_cli`, as before; the
  private names are in its modules.

## 0.33.0 — 2026-12-26

### Writes told True and lost, after an event loop closed at once (0.31.0, 0.32.0)

A program with one loop for all it does was never touched, nor one that calls
`asyncio.run()` each time, but for a task that saves a long batch as it is cancelled.
It takes `loop.run_until_complete(...)` and `loop.close()`, then another loop:

- after a batch long enough to start a checkpoint, the checkpoint went on in its
  thread, on the connection the next loop was writing with, and ended its
  transactions: 18 saves of 48,000 told True were not in the file, and transactions
  were committed in part. Now 0 of 48,000;
- a task left inside `transaction()` was undone when the garbage collector destroyed
  it, and with it the transaction another loop had open then: 148 saves of 316,000.
  Until then it kept the file locked, for every process. It is undone at once now, by
  the next loop that uses the file or by one that waits to write;
- a migration left halfway made every later write fail with "not authorized".

`loop.shutdown_asyncgens()` was taken for the end of the loop, and is not: tasks may run
after it, in `asyncio.run()` those that a cancelled task starts to save what is left.
After it

- a `transaction()` still open was told saved with nothing in the file;
- a `save_batch()` at work was saved in part (8 of 150 runs), and could leave the file
  locked for the rest of the process.

A loop has ended when it is closed.

### Each event loop writes on a connection of its own

They shared one, and what a loop left halfway was on the connection the next one wrote
with: hence the losses above. Two loops of a process now meet in SQLite and in the
queue, as two processes do. A program with one loop at a time sees no difference.

With several that write at once, in rows or transactions a second, in memory:

| | 0.32.0 | now |
|---|---|---|
| 1 loop, a `save()` at a time | 65,000 | 72,000 |
| 2 loops, a `save()` at a time | 11,600 | 65,000 |
| 4 loops, a `save()` at a time | 10,300 | 55,000 |
| 4 loops, a `transaction()` at a time | 6,600 | 15,700 |
| 2 processes of 2 loops, a `save()` at a time | 10,600 | 44,000 |
| 4 processes, a `save()` at a time | 15,300 | 45,000 |

A writer goes on for 4 ms while others wait, and not for one write: the longest wait of
the four loops is 23 ms, and was 2. Under `synchronous="FULL"` the loops of a process
share their fsyncs: on a disk that does 500 a second, 4 loops of 2 tasks commit 1,450
transactions a second, and were 590.

A write costs 10% less than in 0.32.0 (`save()` 18.1 µs, was 20.2; plain sqlite3 8.7), a
read by key or index 0.3 to 0.6 µs more (`get_by_id()` 4.3 µs, was 4.0; sqlite3 2.7).

### Checkpoints for nothing, and one whose error was lost

- With `asyncio.run()` around each write, an fsync that failed in a checkpoint was not
  recorded: under `synchronous="FULL"` the next writes were confirmed as durable.
- With a reader that keeps the WAL from starting over, each of those writes ran a
  checkpoint: 600 for 600 saves. Now none.
- Processes that found the WAL long together each ran one: more than half of those of
  three processes were for nothing. Now none.

### Wrong results in 0.32.0: `await conn.execute()` in a `transaction()`

0.32.0 moved it to a thread. A review of that version found that it

- **lost rows**: the first of a `select()` with `yield_per` or `stream_results`,
  and all those of an `insert().returning()` of more than 1000 rows;
- **wrote wrong data after `changes()`**: `INSERT ... WHERE changes() = 0` after an
  UPDATE inserted although rows had been updated, the first time each SQL ran;
- **undid saves told True**: 5-13 of 600, when another task of the block rolled
  back a `begin_nested()` around its own `execute()`.

It runs on the loop again, as up to 0.31.0, and does not suspend. A long scan
holds the loop as it did then: `find`, `update_many` and `stream()` do not.

Its rows are read at once, all of them, unless they are asked for little by little
(`yield_per`, `stream_results`). Up to 0.31.0, and in migrations until now, they were read
as the program went through them: a loop over a SELECT that updated the rows it was
reading met them again, and one that added rows to the table never ended.

### Wrong rows deleted or updated, by the first call on an old table

A column of numbers under a `NewType`, a `type X = ...` alias or an `IntEnum` is TEXT
in a table made by an older esuls (up to 0.23 for the aliases). Since 0.29.0 it is
compared as numbers, but not when the process had not used the table yet: then
`delete_many(c__lt=50)` of 9, 10 and 100 deleted 10 and 100. The same for
`update_many`, `aggregate`, `stream` and `find_columns`, and for an `__in` of more than
1000 values. Up to 0.28 every call compared them as text. Tables made since, and
`find`, `count`, `get_by_id` and the writes of single rows, were never touched by it.

On such a column `find(order_by="c", limit=10)` sorted the table on the event loop,
46 ms for 300,000 rows; now in a thread.

### Also new in 0.32.0, and fixed

- Every `delete()` on a table failed ("no such table") once a table that referred
  to it had been dropped or renamed, until the process restarted; and always, if
  the name of that table had a `"` in it.
- A cancellation or a timeout that came while a failed block waited for another
  task's statement was swallowed.
- The tasks of a block did not take turns: a `save` could wait behind any number of
  later batches, and the first write after a pause of 10 ms went behind the others. In
  order of arrival now, whatever they write.
- A second `AsyncDB` of a table, first used beside a running batch, raised.
- A CHECK with a string in double quotes (`status IN ("in progress")`) was added
  again at every start. One that is NULL for some rows (`age >= 0`, of no age) was
  never added.
- A column with a bare word for a default (`DEFAULT EUR`) made the table unusable.
- A write could wait 4-7 s when the turn on the file came to it from another event
  loop of its process. That is gone, as is what it was for: a process with several
  loops beside one that writes all the time gets few turns again, as in 0.31.0.

### Older

- **A forked child lost rows it had been told were saved**, if the parent had closed the
  file with a read still running: a `find()` given up by a timeout, a `stream()` left
  halfway. `close()` does not wait for those, and the child took the file for closed: of
  1500 saves told True 205 were in it. It refuses the file now, with the same
  `RuntimeError` as for one not closed; and one the parent has open with `sqlite3`.
- **`delete_many(n__not_in=...)` with more than 1000 values deleted the rows that were in
  the list**, on a field of numbers whose column is TEXT in the file (a field that has
  changed type; the log says "type drift"). `__in` found none of them.
- Every start added the indexes of a table once more, if its columns are written in the
  file with other capitals than in the dataclass; and a foreign key was said to be
  missing. Two tables whose index names differ only so could not be used together.
- `update_many` raised "need a single primary key column" on a table with a primary key of
  two, if another refers to it with a foreign key that names no columns.
- A table with a generated column that the dataclass declares can be read.
- **Four processes writing transactions of 20 ms or more one after the other**: one
  of them could wait 10-30 s, up to "database is locked", with nobody stopped. Now
  0.12 s at most.
- `close()` beside a long read of another process (a `stream()`, a report) held the
  write lock while it waited for it: the others' writes waited up to 5 s, now 2 ms,
  and `close()` itself 0.1 s. With SQLite 3.51.2 or older it is as before.
- `checkpoint("TRUNCATE")`, and `"RESTART"` and `"FULL"`, did the same for up to 30 s, and
  the writes of other processes failed. Now 10 s at most, and they do not.
- **A forked child deleted rows that others had written**, as it ended, though it had never
  used the file: if the parent had it open at the fork and nobody else did any more, and
  what was written last was still in the `-wal`. Not one of `multiprocessing`, which ends
  another way. Nor, now, if a read was open across `close()` and the fork: 400 rows of 700.
- **After a failed fsync, a power cut could leave the file unreadable** ("database disk image
  is malformed"), in either mode. Linux forgets what it could not write, and the next
  checkpoint, or `close()`, copied the newest pages into the file with a hole in the WAL
  that SQLite reads again after the cut: 2 of 17 cuts simulated around a checkpoint, none
  now. The WAL is written again first, whichever process on the file met the error, and
  no COMMIT nor the end of the program moves it before. On a disk that refuses that too,
  it is tried again after 1 s, then 2, up to 60. A background fsync that fails is an error
  in the log, no longer a debug line.
- Under `synchronous="FULL"` writes were confirmed with no fsync once another program had
  deleted the `-wal` of the open file. They are refused now, until `close()`, which moves
  into the file what they had written.
- **A `save_batch()` or a `transaction()` could be saved in part after two Ctrl-C** close
  together under `asyncio.run()`: the second came as the task waited for its thread, and
  the ROLLBACK ran under the INSERTs, which went on by themselves: 36,361 rows of 60,000.
  Whatever is interrupted now, and however often, the ROLLBACK waits for the thread.
- **Under anyio (Starlette, FastAPI, httpx) a timeout or a client gone could hold the event
  loop for seconds**, and end more than its own scope. anyio cancels again at each step of
  the loop until the task ends, and esuls, waiting for its thread, left no step without
  one; then it raised a cancellation that anyio did not know for its own. A `cancel()` of
  another that comes in the meantime goes on past the scope.
- A `close()` cancelled as it closed the file kept what the process holds of it for good.
- A Ctrl-C at the first use of a file could crash the process, now and then.
- **A child forked while another thread was using SQLite could wait for ever** at its first
  use of an AsyncDB: 7 of 34, beside three threads that opened, wrote and closed other
  files. SQLite cannot be used in such a child, nor with `sqlite3`: it raises
  `RuntimeError` after 30 s now, and then at once.
- **After a Ctrl-C, another event loop could wait for ever**, in a write or in `close()`: if
  it came as a lock was being taken, or in a comprehension while one was held (a defect of
  CPython 3.14), nobody gave that back. Not with `asyncio.run()`, unless pressed twice.
- The rows of an `insert().returning()` of many, first read after the block, were
  lost.
- `save_batch(..., max_retries=0)` and `save_each(..., max_retries=0)` saved nothing and
  raised "exceptions must derive from BaseException". Now one attempt, as with 1.
- **A process could stop writing for good**, with two or more event loops (one per
  thread) on the same file. The garbage collector, destroying a write left waiting in
  a loop already closed, could need a lock held by the very thread it was running in:
  that loop froze, then every other one that wrote to the file. Rare, and never seen
  outside a stress test; nothing already saved was lost.
- `save_batch()` of a generator failed with an SQL syntax error (`near "ON"`), while
  `save_each()` took it. And a list the caller went on filling or emptying while the
  batch waited for the file was saved as it was by then, not as it was at the call.
- **A write told failed and saved all the same**: one of another task of a
  `transaction()`, begun while the block was ending, with `synchronous="FULL"` or a
  slow disk. Tried again, it was there twice: 3,850 batches of 18,669 made so on
  purpose. Refused now, before it writes.
- With `synchronous="FULL"` and two event loops on a file, **a write was confirmed
  just after an fsync had failed**, if the two loops' fsyncs came together: Linux
  tells the error once. The writes after it were refused, as they should be.
- With `synchronous="FULL"`, a commit made as another program emptied the `-wal` could
  be told failed ("not confirmed on disk"), being safe.
- `find`, `count` or `get_by_id` as another task closed the same `AsyncDB`: `TypeError:
  'NoneType' object is not subscriptable`. It opens the file again.
- Two tasks, each inside a `transaction()` on one file and writing to the other's,
  **waited for each other for ever**, with both files locked for every process.
  "database is locked" after 30 s now, as `save` already said.
- On a file kept locked by another program, the 30 s of a table's first use began when
  those of the call before it had passed: 240 s for the eighth of eight together. And
  `save_batch`, `update_many` and `delete_many` tried again when theirs had passed.
- `aggregate()` with a `group_by` column that has the name of an aggregate (`count`)
  says so, in place of SQLAlchemy's "Ambiguous column name"; a column given twice is
  taken once.

### `esuls.db_cli` is made of parts

The code is in `esuls._db`, a module for each concern; `esuls.db_cli` gives the same
names, but for some that it only imported (`Optional`, `timezone`, `DateTime`, `and_` and
the like) and private ones. What a program could notice:

- the log's messages come from `esuls._db.tables`, `esuls._db.drift` and so on: a loguru
  `filter="esuls.db_cli"`, or `logger.disable("esuls.db_cli")`, misses them, the
  warnings about the schema too. Use `esuls`;
- `mock.patch("esuls.db_cli.utcnow")`, or of any other name there, does nothing: patch
  it in its own module, `esuls._db.writing.utcnow`;
- `from esuls.db_cli import *` gives the ten public names, not all of them.

`aiosqlite` is not installed with esuls any more: nothing in it has used it since 0.6. Nor
is SQLAlchemy asked for with its `asyncio` extra, which brings `greenlet`. A program that
uses them must ask for them itself.

## 0.32.0 — 2026-12-24

### Data loss since 0.28.0: tasks of one `transaction()` beside a long batch

- In a block that runs its writes together (`gather`, `create_task`), a
  `save_batch(conn=)` of more than 1000 rows, a `save_each` of more than 10 or an
  `update_many` runs in a thread, and the other tasks went on writing on the same
  connection meanwhile. A `save(conn=)` that had returned True was undone with the
  batch when that failed (1-5 of 300), and a batch with nothing wrong failed with
  "bad parameter or other API misuse". Under a mixed load 189 blocks of 2,617
  held other rows than they had been told; now none of 9,000. One statement at a
  time now: the others wait, and so does the end of the block. Blocks that `await`
  one write after the other were never touched by it.
- The same for a table first used inside a block, prepared partly in a thread.

### The event loop

- `await conn.execute(...)` in a `transaction()`, `read_only` or not, runs in a
  thread, unless SQLite plans to answer it from single rows: an UPDATE of
  300,000 rows read one by one held the loop 19 ms, now 2; `SELECT *` still costs
  what making its rows does. A long run of short ones gives the loop a step
  every 10 ms.
- `delete()` of a row with many children in `on_delete="CASCADE"` runs in the
  thread: 100,000 of them held the loop 100-230 ms, now 2. With few it costs a
  look more (9 to 12 µs in a block).
- Rows of a megabyte: the WAL was looked at every 32 rows, 40 MB, and SQLite then
  checkpointed it inside a COMMIT, 91 ms on the loop; now at most 14, and the WAL
  stays at 16 MB. Nor was it fsynced in the background meanwhile: a power cut
  could undo all 40 MB under `NORMAL`, now ~4.

### The queue

- A process with several event loops queued again at each change of loop: four
  loops wrote 238 transactions in 2.5 s while a process with one wrote 31,729.
  The turn now goes from loop to loop: 7,000-9,800. Not to loops slow to answer.
- Behind a process stopped inside a transaction, each `asyncio.run(db.save())` that
  timed out left a thread asleep and a descriptor: 301 after 300, now 2.
- `close()` with a `stream()` left open waited 5 s; now 1.
- No more "Task exception was never retrieved" after a queued write failed.

### The schema

- **A CHECK declared for a table that exists** was never enforced, and nothing said
  so. SQLite 3.53 can add it, and esuls does, if no row breaks it; otherwise it is
  reported (an error with `strict_schema=True`).
- A column that esuls up to 0.28 added with its default has the JSON of it in the
  table (`DEFAULT '"EUR"'`), and a process of the application's older version, which
  does not name the column, still wrote it. The table's definition is corrected.

Speed: `save` +0.9% of CPU instructions, a transaction of three writes +2%, reads
the same; `conn.execute(text(...))` on one row 1-2 µs more.

## 0.31.0 — 2026-12-24

### Data loss in 0.29.0 and 0.30.0: aliases over `str`

- **A field declared with an alias over `str`** (`ETag = NewType("ETag", str)`,
  `type Name = str`) **lost a pair of quotes at every start** when its oldest
  and newest values were quoted text: `"33a6"` became `33a6`, in the file. Also at
  the first use of a second class on the table. The rewrite of what esuls up to
  0.28 stored as JSON judged by the values, at every start. Now the file itself
  lists the columns that may still hold it (`_esuls_old_json`, made only where a
  class has such an alias), and each is rewritten once.
  A table made by 0.29.0 or 0.30.0 whose `str` alias holds mostly quoted text
  cannot be told from an old one, and loses one more pair at the first start of
  this version. To avoid it, before that start:
  `CREATE TABLE _esuls_old_json (tbl TEXT NOT NULL COLLATE NOCASE, col TEXT NOT
  NULL COLLATE NOCASE, PRIMARY KEY (tbl, col)) WITHOUT ROWID` — left empty, it
  says there is nothing to rewrite.
- **An alias as a key other rows refer to** (written by 0.28 or older): every
  operation failed, `FOREIGN KEY constraint failed`. Keys and what refers to
  them are now rewritten together, triggers off.
- In a column of numbers made by hand (`DECIMAL(20,2)`, `INTEGER`) the rewrite
  dropped digits (`00184` to 184). Left as it is, with an error in the log, and
  rewritten once the column is TEXT.
- One plain value, a row added with SQL say, stopped the rewrite of the whole
  column, and every other value came back quoted. Now value by value.
- One value the type cannot read (`""` in a Decimal alias) made every `find()`
  raise. It comes back as its text, as up to 0.28.
- A value a UNIQUE index already holds stopped the background rewrite for good;
  a column of the user's named `rowid` got every row the same date.

### `checkpoint()` could lose committed rows on SQLite up to 3.51.2

A doubt left open by the audit of 0.27.0, now reproduced: with a commit of
another connection in the ~130 instructions after `checkpoint("PASSIVE")` starts,
SQLite's WAL-reset bug lost 124 rows of 200, `integrity_check` still "ok" (a
debugger held it there; by chance it is very rare). uv's Python has 3.53.1,
without the bug; Fedora 44's 3.14.8 has 3.51.2. `checkpoint()` now holds the
write lock, so nobody commits meanwhile, and waits for a checkpoint already
running in the background, where it did nothing (busy=1). On a SQLite with the
bug no checkpoint is left that runs beside other processes' commits.

The other two doubts: a cancelled write may be in the file all the same, whole
(131 of 171 transactions cancelled at random while the COMMIT was slowed down;
none in part), which the README now says; and the directory of a WAL made anew is always fsynced, by SQLite itself.

### Event loops, interruptions, closing

- **Two event loops on one file** (threads with a loop each, an AsyncDB per
  request) could stop excluding each other once the file's last AsyncDB was gone
  and collected: writes failed with "cannot start a transaction within a
  transaction", and in 20 s runs up to 12 confirmed rows of 40,000 were missing
  (since 0.28.0). With `asyncio.eager_task_factory` too: a background checkpoint
  started inside the write that was ending.
- **A table first used in a block undone by `conn.rollback()`**, or by a savepoint,
  was taken for ready: "no such table" for the rest of the process (since 0.28.0).
- `close()` raised, then never returned, when the first use had been in a loop now
  closed or stopped (one `run_until_complete()` per call; since 0.28.0). Closed in one
  loop, the file stayed open in the others, which read the old one after a restore.
  Nor did it wait for the look at old dates or close the connection of a read
  under way.
- A synchronous program that goes from one `run_until_complete(db.save())` to the
  next could stop its loop with a checkpoint under way: the file stayed locked,
  30 s errors in every other process, until the loop ran again.
- Ctrl-C between BEGIN and COMMIT, where the loop goes on (`python -m asyncio`, a
  notebook), left the transaction open: no write worked any more.
- With one `asyncio.run()` per operation dates stored with an offset were never
  rewritten in UTC.
- A result read in part and kept after its `transaction()` block locked this
  process out of writing. It is read to its end when the block ends.
- After an fsync failed (`FULL`), `close()` forgot it even when another process's
  read kept the WAL from being emptied: writes confirmed after reopening could
  go in a power cut. An error whose SQL or values said "closed" or "database is
  locked" was retried.
- On the event loop no more: `count(kind=, n__gt=)`, two filters or two ORDER BY
  columns, both indexed, and an indexed Enum of ints in an ORDER BY (50-95 ms for
  300,000 rows, up to 490 for 2 million); the COMMIT of `update_many(id=)` on a slow
  disk (240 ms); the rows of `stream(batch_size=100_000)` (480 ms, now 65).
- Leaks: a descriptor per turn that came too late, a connection per failed open, 2.5 KB
  per write refused after a failed fsync.

### The queue of processes (0.30.0)

- Two processes stopped, one with the turn and one next in line (`docker pause`, 60
  of 150 tries): every transaction of the others waited 0.1 s, for as long as they
  stayed stopped: 56-81 in 8 s. They now find out within 0.3 s, once: 27,000-37,000.
- A transaction by itself, in a program whose loop then stops or works on the CPU,
  kept the turn: with 4 processes writing every 200 ms each write took 84-94 ms on
  average; now 4-7, half of them under 0.4. The next in line tries after 20 ms, not
  100.
- A loop whose steps last over 0.1 s never wrote beside a process that writes all the
  time, nor failed after its 30 s. It now tries as soon as it runs.
- A thread that could not start left a place nobody stood in: 30 s for every
  later write. A queued `save()` could wait past its 30 s, up to twice.

### Values

- **A `time` with an offset** is stored with it again. In UTC (0.29.0, 0.30.0)
  01:00+02:00 is 23:00: it came back as another time, and sorted after
  08:00+02:00. Rows rewritten by those versions keep the UTC time.
- `type Money = Annotated[Decimal, "EUR"]` was still JSON text:
  `delete_many(price__lt=9.99)` deleted 10 and 100 too.
- `__in` / `__not_in` with more than 1000 floats compared them as text: on SQLite
  3.51.2 `delete_many(score__not_in=keep)` deleted 1111 rows instead of 199, on
  3.53.1 infinities were missed. `having` with a long list too.
- An Enum of ints with a `_missing_` that returns a default read every member
  back as that default.
- min/max of an Enum of ints, or of numbers in an old TEXT column, compared as
  text.
- `find(order_by=<iterator>)` came back unsorted, and so did later calls.
- Decimal: `-col("price")` and `avg` were rounded to 28 digits;
  `col("qty") * Decimal("0.1")` failed; `col()` of an alias over a number
  multiplied as REAL.
- A dict key its type cannot read, or text in a UUID field, was saved and then
  every `find()` of the table raised. The key stays text; the UUID is refused.
- `from_dict(to_dict())`: bytes inside lists and nested dataclasses, dicts keyed
  by bool or time, `init=False` fields. LIKE on a JSON column with half a
  surrogate pair, or a NaN. `[True, 5]`, `[1, Decimal(2)]` in `__in`.
  `on__lt=True` in `aggregate` and `delete_many`. An `id: Optional[str]` that is
  not the key got a UUID.
- Memory: 400 `__in` lists of Decimals of different lengths kept 600 MB, now
  under 1; long lists of ids were kept as cache keys; `from_dict` kept every class
  alive.

### Schema

- A dataclass or alias that refers to itself (`children: List["Node"]`) raised
  RecursionError when the AsyncDB was constructed (since 0.25.0).
- A table of only its key could not be written (since 0.25.0).
- Two classes with one name on a table: the second was never checked. The same
  for `strict_schema=True` after a class without.
- `strict_schema` did not report `required=True` on an added column of some types,
  nor a missing primary key; a partial index passed for a UNIQUE; a
  single-column `UNIQUE (x)` in `__table_constraints__` was not added.
- `:name` in a default or a CHECK was taken for a parameter; a bytes default was
  not applied to the rows already there.
- A foreign key mismatch in the file stopped the migration that repairs it.
- `type Maybe = str | None` without a default refused None (in new tables).

### run_parallel

- With `return_exceptions=False`, functions not yet called went on being called after
  the first exception. Only `limit` tasks exist at a time, not one per item
  (200,000 functions held the loop for 1 s, now 70 ms); a `limit` that is not a whole
  number is refused (2.5 meant none).

What is not changed: the speed (CPU instructions per operation: `save` the same, a
transaction of three writes +0.7%, reads +1%), and what a power cut can undo (420
simulated cuts: nothing confirmed under `FULL` lost, no transaction in part).
README: the `User` example did not run (`email` needs a default).

## 0.30.0 — 2026-12-23

### A process that does not run no longer slows down the others (C10)

Processes writing to one file queue on two kernel locks: the turn, and the next
place in line. One stopped with either (SIGSTOP, Ctrl-Z, a paused container)
kept it, and the others got by without turns, waiting 0.1 s each time two of
them met: two writers, 3 s, worst transaction 400-600 ms.

- The others now notice within ~20 ms (the next place) or ~0.1 s (the turn),
  and queue on a new pair of locks: worst transaction 13-23 ms in the first
  case, as with nobody stopped; one wait of 0.1-0.3 s per process in the second.
  The stopped process follows them when it runs again.
- Unchanged: a process stopped INSIDE a transaction holds SQLite's own lock,
  and everybody waits for it, up to 30 s.
- An older esuls queues on the first pair only. Together with this one it works
  as before, until a process is stopped: from then on the two versions meet at
  SQLite's lock without a queue. Upgrade every process of a file together.
- What a power cut can undo is the same, and so is the speed.

## 0.29.0 — 2026-12-22

### What the second audit left open

Each fix has a test (`test_db_audit_0270_open.py`, `test_run_parallel.py`);
each fails on 0.28.4, but two that guard what stays as it was. C10, a process
stopped while it holds the next place in the queue, stays open: both ways
tried left one writer nearly without turns (698 transactions in 3 s against
33,000); it needs a wait for the turn of its own.

- **A NewType or `type X = ...` alias over anything but a number** (V4) was
  stored as JSON: `Money = NewType("Money", Decimal)` held `"9.50"`, compared
  and summed as text (`amount > 10` found 9.50, the sum was 0), a datetime kept
  its offset. **Changed:** stored as the type it stands for — Decimal, datetime
  (UTC), date, time, UUID, str, bool, bytes, Enum. The first start of 0.29
  rewrites such a column in a table an older esuls made, under the write lock
  (when its oldest and newest values are still JSON); the background check that
  rewrites dates finds rows an older process writes afterwards, except in a
  `str` alias, whose JSON cannot be told from text. Until then each type also
  reads the JSON. Upgrade every process of a file together.
- **An Enum of ints that is not an IntEnum** (V7) compared as text: `prio >= MID`
  missed HIGH (10 < 5 as text). Compared as numbers (CAST); so are the numbers
  in a TEXT column an esuls up to 0.23 made for a NewType over int, which the
  schema check only warned about.
- **A `time` with an offset** compared as text: 09:00+02:00 after 08:00+00:00.
  **Changed:** stored and read back in UTC, as datetimes are; rows stored with
  another offset are rewritten in the background.
- `Tuple[Decimal, Decimal]`, `Tuple[datetime, date]` came back as strings; a
  nested dataclass with an `init=False` field came back as a dict.
- `aggregate(having=...)` on an alias that holds `__` (`sum_price__usd__gte`)
  raised; `update_fields(id, n=db.col("n") + 1)` failed binding the expression;
  `update_many(values, values=3)` took the column `values` for the argument.

`run_parallel` took coroutines only, and the README showed functions: every
call answered `TypeError: 'function' object can't be awaited`, in the results.
It takes both now; a function is called when its task gets a place, so only
`limit` coroutines exist at a time. `limit=0` waited forever: refused.

Speed against `sqlite3` as in 0.28.4: a transaction of 2 UPDATE + 1 INSERT,
five runs each, alternately, median 75.4 µs against 76.0; `save`, `get_by_id`,
`find`, `count`, `exists` within the runs' noise. Suite: 849 passed, here (SQLite
3.53.1, tmpfs and a real disk) and in the container with SQLite 3.55.0.

## 0.28.4 — 2026-12-22

### Why the CI of 0.28.0-0.28.3 failed

None of them was published on PyPI. The cause was a test of 0.28.0's, not
esuls: `test_the_yield_clock_is_one_per_thread` set the clock of the loop's
steps to 123.0 and left it there. That clock counts seconds from the machine's
boot, and a GitHub runner starts its tests a minute or two after booting: there
123.0 was in the future, and every test after that one gave the loop no step
at all until the clock reached it — 0.22 to 1.5 s in a loop of 12,000 saves,
0.5 s opening a file. Here the machine had been up for days. Reproduced with
the value set 5 s ahead: the loop test fails as on GitHub, and passes once the
value is put back. The test puts it back now; so does the other test that sets
it. 0.28.3's note blaming the runners' hiccups was wrong, and its test change
(the shorter of two runs) is undone; the stall test keeps telling, on
failure, where the loop's thread was and how many steps it was offered.

What 0.28.1 and 0.28.2 changed stays: those stalls are real on a slow disk,
reproduced here with fsync slowed to 100-300 ms and with writes limited to
20 MB/s (see their notes), only they were not what failed the CI.

## 0.28.3 — 2026-12-22

The library of 0.28.2, whose CI failed in one test and which was not
published on PyPI either. On GitHub's runners the WAL's fsyncs take 2-6 ms and
the loop stood still at most 30 ms in a run that passed; in others, 0.22 and
0.33 s once, which neither 300 ms fsyncs nor writes limited to 20 MB/s
reproduce here. The test of the loop's steps runs its 12,000 saves twice and
takes the shorter of the two longest stops: a loop that gets no steps stops
0.38 s in both, as 0.28.0 does with a slow disk (0.31 s), and fails it still.
On failure it says where the loop's thread was, and when the WAL was fsynced.

## 0.28.2 — 2026-12-22

### On a slow disk, the COMMIT off the loop

0.28.1 failed its CI too (loop held 1.0 and 1.4 s in 12,000 saves) and was not
published on PyPI. Under NORMAL the COMMIT runs on the loop, ~30 µs, as
`sqlite3` would run it; on a slow disk the kernel makes its write() wait while
the WAL is being fsynced. Reproduced here limiting the process's writes to
20 MB/s: 0.28.0 holds the loop 0.47-0.62 s, and fails that test as on GitHub.

- A file whose disk shows itself slow — an fsync over 50 ms, those of its first
  use included, or a COMMIT over a step of the loop (10 ms) — commits in its
  writer thread, until 10 s after the last such sign. Until one fsync of its WAL
  has shown the disk fast, the COMMITs made during an fsync go there too.
  At 20 MB/s, longest stop in 12,000 saves: 472 → 28 ms, same total time.
- On a fast disk nothing changes: fsyncs take 5-22 ms here, all but ~20 of
  12,000 saves commit on the loop. `save` and transaction against `sqlite3` as
  in 0.28.0 (37.0 / 37.2 µs, 85.6 / 85.6 µs, measured alternately).

The suite also runs on a real disk here now, not only on tmpfs, where fsync
costs nothing.

## 0.28.1 — 2026-12-22

### The disk's waits off the event loop

0.28.0 failed its CI and was not published on PyPI: on GitHub's runners the
event loop stood still 0.34 s and 1.5 s in a loop of 12,000 `save()`, and
0.5 s opening a new file. The same happens in 0.27.0, with a slow disk: fsync
slowed to 300 ms, 0.27.0 and 0.28.0 hold the loop 0.31 s and 1.8 s in those two
tests, as on the runners.

- **After a checkpoint** the next commit started the WAL over and fsynced its
  header, on the loop: once per checkpoint, every ~4,000 pages. The
  checkpoint's thread does it now, still under the write lock. With a 300 ms
  fsync, longest stop in 12,000 saves: 328 → 34 ms.
- **A new file** (the audit's L10): its switch to WAL and its first commit
  fsync four or five times, on the loop; an index added to an existing table
  read the whole table there (221 ms on 300,000 rows). All in a thread now.
  With a 100 ms fsync, first `save()` on a new file: the loop held 637 → 4 ms.

With fsync slowed to 100 ms no operation holds the loop more than 43 ms
(opening, saves, transactions, a batch of 20,000, `update_many`, `close()`),
under NORMAL and FULL. Speed against `sqlite3` as in 0.28.0, measured
alternately.

## 0.28.0 — 2026-12-22

### A second audit

Five reviewers on 0.27.0 (durability, concurrency, lifecycle, schema, values),
and the 50 scripts of the audit of 0.23.1 run again. About ten of the defects
came from the fixes of 0.23.2–0.27.0. Each fix has a test
(`test_db_audit_0270.py`, 45 tests, each failing on 0.27.0).

Durability:

- **A failed fsync seen first by someone else** (D1). Linux reports a writeback
  error once to each open descriptor of the file, and to a later open only if
  nobody saw it: when another process, or SQLite's checkpoint, saw it first, a
  FULL `save()` was confirmed and lost to a power cut. Simulated per descriptor:
  57 of 59 and 51 of 53 confirmed writes lost, now none. A descriptor of the
  `-wal` is kept open from the first durable commit and fsynced; an I/O error in
  the checkpoint counts as a failed fsync.
- **EMFILE opening the WAL** (L2) marked the file as broken for good. Only a
  failed fsync does now.
- **`COMMIT`/`END`/`ROLLBACK` in SQL inside `transaction()`** (D2) committed and
  reported "rolled back", inviting a second try. **Changed:** refused, pointing
  to `conn.commit()`/`conn.rollback()`.
- **The fsync waited behind reads** (L3) in the shared thread pool: 15 s behind
  24 long `find()`, now 2.5 ms in a thread of its own.
- **A full disk inside a group** (D4) gave every write of the group "no such
  savepoint". The write that does not fit gets the real error, the others are
  queued again and saved.

Concurrency:

- **First use of tables on two files at once** (C1) deadlocked: one init lock
  per loop. One per file now.
- **The turn handed to a stopped loop** (C2) stayed there and the other loops'
  writes failed after 30 s, for ever. Not taken within 0.1 s, it passes on.
- **A write without `conn=` from a task started inside `transaction()`** (C3,
  `gather(db.save(...))`) hung for ever with the file closed to everyone; a
  migration using an AsyncDB from a child task (C5) the same. Both raise at once.
- **Reads after a first use with `conn=`** (C4) raised `TypeError`.
- **A cancelled `stream()`** (C6) gave its connection back while the thread
  still read on it: another task got an old snapshot (17 of 20, now 0).
- **Inside a transaction** (C7): a table or field new in this process could not
  be read ("no such table"); child tasks used the connection being committed.
- **The loop-step clock** (C8) was one per process: two loops in two threads
  stalled each other 140 ms. One per thread. A group waited for its last
  deadline (C9), up to twice the limit: it waits for the first.
- **`fork()` while another thread held the module's state lock**: the child
  hung for ever.

Lifecycle and event loop:

- **`close()` did not close** (L1): the background date check reopened the file;
  a backup restored after `close()` was overwritten by the old WAL. It runs once
  per file, is cancelled by `close()`, never reopens.
- **The loop held** (L4): `save_each(conn=)` 5.7 s, `save_batch(conn=)` 959 ms,
  `find()` on a non-unique index 212 ms, `aggregate()` 155 ms, 10,000
  `save(conn=)` 185 ms; now 29–47 ms. Inline only what touches few rows:
  equality on a unique key or `__in` with up to 1,000 values, other indexed
  equality with LIMIT+OFFSET up to 1,000 and no ordering, `count`/`exists` on an
  indexed equality; the rest, and big batches inside a transaction, in a thread.
- **Closed loops** (L6) kept their connections (600 descriptors after 200
  loops); **about 40 KB per file** (L7) stayed after `close()` (one database per
  tenant): 4.8 KB now, the registries do not grow.

Schema and migrations:

- **A migration could commit** (S1) (`executescript`, the DB-API `commit()`, a
  comment before `COMMIT`) and was applied again at every start: a balance went
  500 → 50,000 → 5,000,000. SQLite's authorizer now refuses the end of the
  transaction while migrations run; `ROLLBACK TO` stays allowed.
- **A table declared read-only** (S2) created its sibling tables without their
  CHECK and UNIQUE: only the table and its foreign-key parents are created.
- **Dates never rewritten** (S4) when the first use was inside a transaction.
- **An orphan foreign key from before** (S5) failed every migration: only the
  ones the migration makes do.
- **A migration in a running process** (S8) left the other instances without
  the new UNIQUE index.
- **A new unique field with a default** (S10a) could not be indexed, silently,
  even with `strict_schema`; **an index name taken** by another shape (S10b)
  meant the UNIQUE never came. `__unique_together__` is added to existing tables.

Values:

- **Rows built by position** (V1, from 0.27.0): an `InitVar` or a hand-written
  `__init__` moved values between fields.
- **`__in`/`__not_in` with more than 1,000 values** (V2, from 0.26.0) ignored the
  column's type: `delete_many(id__not_in=keep)` deleted every row. Values are
  converted as the column stores them.
- **`is_null=1` then `is_null=0`** (V3) reused the first plan.
- **An integer autoincrement key under `NewType`** (V6) got a UUID.
- **Decimal arithmetic and comparisons** (V5) were exact only with the Decimal
  on the left: on both sides now.
- **LIKE on a JSON column** (V8) never found non-ASCII text; one row not JSON
  failed every LIKE and read.
- **The exact context** (V9) had no limit: `1e-20000000` made a 20 MB sum. 1,000
  digits.
- `to_dict`/`from_dict` round-trip dates, times, nested dataclasses.

Documentation: `save()` returns False on an error (the README said it raises);
the README example runs, twice in a row too.

Speed against `sqlite3` (NORMAL, best of five, two runs): `save` ×1.08–1.13,
transaction ×1.14–1.19, `get_by_id` ×1.47–1.57, `find` ×1.80–1.84, `count`
×1.81–1.86, `exists` ×1.89–1.94 (0.27.0: 1.10, 1.15, 1.48, 1.86, 1.88, 1.91).
FULL: `save` ×1.11, transaction ×1.14.

## 0.27.0 — 2026-12-22

### Reads close to SQLite's own speed

Measured against `sqlite3` running the same SELECT on the same file, one task,
best of five rounds of 2,000 calls (Python 3.14.7, SQLite 3.53.1):

| | `sqlite3` | 0.26.0 | now |
|---|---|---|---|
| `get_by_id` | 2.6–2.7 µs | 5.7 µs (×2.2) | 4.1 µs (×1.5) |
| `find(email=, limit=10)` | 2.8–2.9 µs | 11.9 µs (×4.2) | 5.3 µs (×1.8) |
| `find_one(email=)` | 2.8–2.9 µs | 12.4 µs (×4.4) | 5.2 µs (×1.8) |
| `count(email=)` | 2.2–2.3 µs | 94 µs (×42) | 4.1 µs (×1.8) |
| `exists(email=)` | 2.3 µs | 108 µs (×48) | 4.3 µs (×1.9) |
| `save` | 30–32 µs | 36.7 µs (×1.14) | 36.1 µs (×1.19) |
| transaction, 2 UPDATE + 1 INSERT | 70–71 µs | 85.6 µs (×1.22) | 81.0 µs (×1.14) |

- `find`, `find_one`, `count` and `exists` take the compiled path (`get_by_id`
  and bounded `find` had it): what a call compiles to depends only on its shape
  (which filters, their values' types, the ordering, the LIMIT), so it is worked
  out once per shape and then costs a dict lookup. `count` and `exists` went
  through SQLAlchemy, with a BEGIN and a ROLLBACK around every SELECT.
- LIMIT and OFFSET are written in the compiled SQL instead of bound: SQLite runs
  `LIMIT 10` about 2 µs faster than `LIMIT ?`.
- Rows become objects directly, positionally when the dataclass allows it, with
  no dict in between; the loop's shared read connection is kept at hand.
- A write inside a transaction no longer makes and awaits a coroutine to check
  a schema that is ready; parameter binding does without a generator.

Concurrent writes as in 0.26.0, measured alternately: 8 processes × 16 tasks
NORMAL 8,760–8,953 /s (0.26.0: 8,330–8,939), 1 process × 64 tasks FULL
7,154–7,535 /s (7,183–7,323).

## 0.26.0 — 2026-12-22

### The rest of the audit

The last group of the audit of 0.23.1. Each fix has a test
(`test_db_audit_rest.py`, letters as in the audit).

- **A failed fsync of the WAL** (B7). Linux may drop what a failed fsync was
  writing and report success on the next one: the durable commits after it were
  confirmed and lost to a power cut. **Changed:** after a failed fsync no write on
  that file is confirmed as durable until it is closed and opened again.
- **`fork()` after opening the file** (B12): a worker's writes went through the
  parent's connection and were lost when the parent closed it; new connections
  do not help, SQLite keeps its lock state per process. **Changed:** a child that
  uses a file the parent had open raises `RuntimeError`; close before forking, or
  use "spawn".
- **A turn held by an idle process** (C2) slowed every other process to 10
  transactions a second. The others now wait for it once: measured, 11,300 a
  second with an idle holder (10 before), with no change under real contention.
- **The 30 s limit** (C3) ran per attempt: ten transactions queued behind another
  process's lock each waited it in full, one after the other. It runs from the
  call.
- **`transaction(read_only=True)` accepted writes** (C4) and threw them away.
  **Changed:** they fail ("attempt to write a readonly database").
- **The event loop held** (C5): 20,000 `save()` in a row held it 1.5 s, a range
  on an index read the table on it, a LIMIT after a sort of the whole table ran
  there. Inline calls give the loop a step every 10 ms; ranges, unindexed
  filters and sorts, long LIMITs go to a thread, where the rows also become
  objects (the compiled reads too). Measured on 300,000 rows, longest stop of the
  loop: `for 20k: save()` 1,512 → 35 ms, `update_many(n__gte=0)` 225 → 1.5 ms,
  `find_one(order_by="-created_at")` 26 → 1.4 ms, `find(n__gte=0)` 1,727 →
  165 ms (what is left: the garbage collector, while the thread makes 300,000
  objects).
- **A batch in a transaction** (C7) failing on its 3rd row left the first two,
  committed if the caller handled the error: it runs in a SAVEPOINT now.
  **Changed:** a write after `conn.commit()` or `conn.rollback()` inside the block,
  which was thrown away at its end, fails.
- **`PRAGMA optimize` at `close()`** (C10) ran in a transaction rolled back
  afterwards: its statistics never reached the file. They do now.
- **`__table_constraints__` as text** (C11), as the README showed them
  ("CHECK (age >= 0)"), could not be constructed. CHECK and UNIQUE are taken.
- **Edges** (C12): `?` in a file name made two files one ("shop?1.db" and
  "shop?2.db" were both "shop"); `~` became a directory named `~`; `":memory:"`
  a file of that name (**changed:** refused); `close()` made an empty file where
  one had been deleted; `name__in` with 40,000 values failed (too many SQL
  variables); `stream(batch_size=0)` returned nothing (now `ValueError`);
  `find_columns("id")` took the letters; a primary key not named `id`, a field
  with `init=False`, `updated_at: float`, a column named `a__b` did not work; an
  AsyncDB used by a migration of its own file without `conn=` hung (now a clear
  error).

Speed: as in 0.25.0, measured alternately three times — 8 processes × 16 tasks
NORMAL 8,965–9,026 /s (0.25.0: 8,979–9,113), 1 process × 64 tasks FULL
7,094–7,497 /s (7,442–7,501). `kill -9` during transfers under FULL: 44,132
confirmed, none lost.

## 0.25.0 — 2026-12-22

### Schema and migrations

The third group of the audit of 0.23.1. Each fix has a test
(`test_db_audit_schema.py`, letters as in the audit).

- **A migration that rebuilt a parent table deleted its children** (A8). SQLite's
  recipe (create, copy, DROP, rename) turns foreign keys off first, and SQLite
  ignores that inside a transaction: the DROP deleted every row referring to the
  table with ON DELETE CASCADE. Migrations now run with foreign keys off, set
  before their transaction, and `PRAGMA foreign_key_check` runs before the
  COMMIT: a migration that leaves a broken reference is rolled back.
- **`await conn.commit()` in a migration** (A9) committed half of it without
  `user_version`, so it ran again at every request. **Changed:** a migration that
  commits, rolls back or begins a transaction fails, and nothing of it is applied.
- **A new field with a default** (B13): the rows already there read None, and a
  filter on the default missed them. The column is added with the field's
  default when it is a constant.
- **Foreign keys, NOT NULL declared on an existing table** (B14) were never
  enforced, and nothing said so, not even with `strict_schema=True`. The schema
  check reports them now (**changed:** an error with `strict_schema=True`).
- **Two declarations of one table** (B15): the table was created from the last
  one constructed, and the UNIQUE index of the other never existed. The table is
  created from the declaration of the instance that creates it, and the indexes
  of every declaration are added at its first use.
- **Migrations run first** (B17, C8): the automatic changes ran before them, so a
  migration adding or renaming a column the dataclass already had failed, and an
  index dropped by a migration that rebuilt its table stayed missing until the
  next start.
- **Migrations skipped without a word** (B18): `conn.execute(...)` without `await`
  never ran but was stamped as applied; a hyphen or a space in the file name
  made it invisible. A statement runs whether awaited or not; every `NNN_*.py`
  is a migration, and a `.py` starting with a digit and named otherwise is an
  error.
- **Migrations inside a caller's transaction** (B19) could be committed in half
  and run again; with `conn=` of another file, the table and its migrations were
  written into that file. Migrations never run inside a caller's transaction, and
  **changed:** `conn=` of another file raises `ValueError`.
- **Index names** (C9) are per database in SQLite: `user.group_code` and
  `user_group.code` both made `idx_user_group_code_unique`, and the second was
  silently not created. A name another table has gets the table name's length in
  it; an index the table already has under another name is not made twice.

Nothing here runs on the write or read path: speed as in 0.24.0.

## 0.24.0 — 2026-12-22

### Values stored, compared and computed as what they are

The second group of the audit of 0.23.1: values that were stored, compared or
computed wrongly. Each fix has a test (`test_db_audit_values.py`, letters as in the
audit). Some change what a call returns or raises; they are marked **changed**.

- **Decimal compared as text** (A2). "9.50" > "50", `amount__lt=5` deleted 7 rows
  of 8, `col("amount") + 5` concatenated (100 + 5 = 1005), sums went through
  floating point. Decimals stay stored as text, so no digit is lost; comparisons,
  `order_by`, `group_by`, min/max and `having` now compare the numbers (9.5
  equals 9.50), + − × ÷ and sum/avg are exact. **Changed:** a filter on a Decimal
  column no longer uses its index, which sorts text: it reads the table, in a
  thread.
- **Dates in another zone** (A3) were stored with their offset and compared as
  text: "the last 30 minutes, Rome time" counted nothing. Dates are written and
  filtered in UTC and read back in UTC; rows stored with another offset are
  rewritten in UTC once, in the background (~150 ms per million rows to look).
- **`save(on_conflict="email")` replaced the row's id** (B1) with the new item's,
  leaving behind whatever referred to it; an integer id moved on at every upsert.
  The row keeps its id.
- **`save_batch` with integer ids** (B2): a new row first made the existing rows
  after it be saved again as new copies. Every row keeps its own id.
- **Enums** (B3): an Enum whose values are ints, or a Flag, could not be read
  back. **Changed:** a value the enum does not have is refused when written
  (`ValueError`), instead of making every later read of the row fail.
- **`save(conn=)` inside `transaction()`** (B4) swallowed a database error by
  default and let the rest of the block commit. **Changed:** with `conn=` the
  default is `skip_errors=False`; the block fails and rolls back. Pass
  `skip_errors=True` to go on without the write.
- **Decimal in a NUMERIC column** made by older code (B16): 0.10 came back as
  0.1000000000000000055…; it reads 0.10 now, and the schema check says that past
  ~15 digits the column has to be rebuilt as TEXT.
- **Columns named like a keyword** (C1): `delete_many(status="failed",
  max_retries=3)` took `max_retries` as its own and deleted every failed row. The
  write methods now take `max_retries`, and a `conn` that is no connection, as the
  column; for `limit`, `order_by`, `count`… a warning says to filter with
  `name__eq=`.
- **Annotations that fell to JSON** (C6): a `NewType`, a `type X = ...` alias,
  `int | float` were stored as JSON text and compared as text (10 < 9). They are
  numbers now; a table made by an older version keeps its TEXT column, read back
  as numbers, and a warning says how to rebuild it. Sums of bools and of int enums
  are numbers, not True or an enum member. JSON columns come back as their
  annotation says (`List[Decimal]`, nested dataclasses, `Dict[date, int]`,
  `Dict[bool, int]`, `Dict[Enum, int]`), and `like` on them matches the text.

Speed: none of this shows in writes or point reads; measured against `sqlite3`
doing the same work, `save` and a transaction cost the same as in SQLite (×0.95–
×1.04), `get_by_id` ×2.1 and a bounded `find` ×4.0, as in 0.23.2.

## 0.23.2 — 2026-12-22

### Fixes from the audit of 0.23.1

An audit of `db_cli.py` with five reviewers found defects that the tests did not
cover, because they came from using the library in ways the tests did not: several
AsyncDB on one file, several event loops, a disk that fills up, a read that fails.
These are the urgent ones: they lost or altered data, or blocked the process, in
plausible use. Each now has a test (`test_db_audit.py`, letters as in the audit).
Data already stored and correct use do not change.

- **`close()` while another AsyncDB of the same file writes** (A1). The
  connections are shared by every AsyncDB on a file, and `close()` disposed them
  under the others: a transaction committed in half (from 0.23.0; up to 0.22.0 it
  failed), a `save_batch` committed in part or crashed the process. Now `close()`
  leaves them to the AsyncDBs still using the file, and the last one waits for
  the writes in flight before closing them. A transaction also refuses to go on
  on another connection, whatever closed its own.
- **A failed read froze the later ones on old data** (A4). An int past 64 bits
  or a lone surrogate in a filter left the shared read connection inside its read
  transaction: `get_by_id` and `find` kept returning the data of that moment.
- **First use of a table inside another table's `transaction()`** (A5), as in
  reading a second table right after a restart: it always failed, and could block
  the whole process for good when another task used the table at the same time.
  The schema is now prepared in the block's transaction.
- **Full disk** (A6). SQLite ends the whole transaction on some errors, a full
  disk first of all; what ran after that committed statement by statement. Inside
  `transaction()` a caller who handled the error and went on could commit half of
  the block; `save_each` reported as saved rows that were no longer there. Now
  nothing runs once the transaction is gone, the block fails, and `save_each`
  fails with the disk's error.
- **Two event loops in two threads** (A7) wrote on the one writer connection at
  the same time: confirmed writes lost, batches in part. The loops now take turns
  on each file, in order of arrival, without polling.
- **A COMMIT that SQLite refused** (B5), for a deferred foreign key, left the
  transaction open, and every later write on the file failed.
- **`synchronous="FULL"` without its fsync** (B6). An exception whose text said
  "closed", raised by the caller's own code in a `transaction()`, replaced the
  file's connections, and a durable commit running meanwhile returned before its
  fsync. Only database errors count now, and the fsync is decided on the
  connection that committed.
- **`asyncio.eager_task_factory`** (B8): durable commits returned before their
  fsync, and queued `save()`s failed after writing.
- **A write without `conn=` inside its own `transaction()`** (B9) waited for the
  block forever, with the file locked for every process. It raises
  `RuntimeError` at once.
- **Many `asyncio.run()` with an AsyncDB never closed** (B10): each kept a read
  connection; the ninth froze the loop for 30 s and then failed. What a loop
  holds is given back when it ends.
- **8–9 `stream()` or read-only transactions at once** (B11) froze the event loop
  for 30 s, waiting for the pool on it. The pool now opens more connections.

Cost: a lock of the threading module and a few checks per transaction, about
1 µs: 1–2 % fewer transactions per second. Python 3.14.7, SQLite 3.53.1, the two
versions run alternately three times, one trade (2 balances + 1 row) per
transaction, 3 seconds per run:

| | 0.23.1 | now |
|---|---|---|
| NORMAL, 8 processes × 16 tasks | 9,331–9,368 /s (one run 8,558) | 9,053–9,301 /s |
| FULL, 8 processes × 16 tasks | 5,285–5,354 /s | 5,218–5,293 /s |
| FULL, 1 process × 64 tasks | 7,582–7,738 /s | 7,473–7,543 /s |
| NORMAL, 1 process × 64 tasks | 10,709–10,809 /s | 10,575–10,648 /s |

A single `save()` with nothing else running costs the same, ~29 µs. `kill -9` in
the middle of transfers between accounts: 35,592 confirmed under FULL and 66,074
under NORMAL, none lost.

## 0.23.1 — 2026-12-21

### Durable commits are handed to a thread that is already waiting

Under `synchronous="FULL"` a COMMIT runs in a thread, so that a wait for the disk
stays off the event loop. It went through `asyncio.to_thread`, and that round trip
took longer than the COMMIT, all of it with the file locked. Now each file keeps a
thread of its own ready, for commits, batches and scans. It ends with the event
loop, with `close()`, or after a second without work.

Python 3.14.7, SQLite 3.53.1, the two versions run alternately three times, one
trade (2 balances + 1 row) per transaction, 3 seconds per run:

| `synchronous="FULL"` | 0.23.0 | now |
|---|---|---|
| 8 processes × 16 tasks | 4,410–4,436 /s | 5,319–5,341 /s |
| slowest 1% | 45–49 ms | 38–41 ms |
| 1 process × 64 tasks | 6,063–6,386 /s | 7,472–7,758 /s |

One task alone waits for the disk each time and gains nothing; NORMAL does not
change.

A durable COMMIT also no longer waits, with the file locked for every process,
when long reads keep all of the loop's pool busy.

## 0.23.0 — 2026-12-21

### Transactions take about half the time under the lock

`save`, `update_fields` and `delete` with `conn=` now run on the sqlite3
connection itself inside `transaction()`, as they already did outside one.
SQLAlchemy still defines the tables, compiles the SQL (once per shape) and
converts every value, so what is stored does not change, and errors are still
its own. What is gone is a Connection and a Transaction object per block, which
cost as much as the writes. A block that uses the connection for anything else
(`execute(text(...))`, a batch, a savepoint) gets SQLAlchemy's at that point, on
the same transaction, and costs what it did.

### Fewer checkpoints, with the WAL on disk as often as before

A checkpoint stops the writers. It now starts at 4000 pages of WAL (~16 MB)
instead of 1000. Under `synchronous="NORMAL"` it was also the only moment the WAL
was fsynced, so that alone would have let a power cut undo 3-4 times as many
transactions. The WAL is therefore fsynced every 1000 pages on its own, in a
thread, while writes go on.

Python 3.14.7, SQLite 3.53.1, the two versions run alternately, one trade (2
balances + 1 row) per transaction, 3 seconds per run:

| | 0.22.0 | now |
|---|---|---|
| NORMAL, 8 processes × 16 tasks | 5,167–5,320 /s | 9,391–9,468 /s |
| slowest 1% | 113–119 ms | 89–100 ms |
| FULL, 8 processes × 16 tasks | 3,156–3,185 /s | 4,340–4,434 /s |
| slowest 1% | 58–64 ms | 42–60 ms |
| NORMAL, 2 processes × 16 tasks | 5,388–5,428 /s | 8,703–9,171 /s |
| NORMAL, 1 process × 128 tasks | 6,644–6,681 /s | 10,708–10,878 /s |
| FULL, 1 process × 128 tasks | 4,173–4,266 /s | 6,219–6,339 /s |
| NORMAL, one process at full load: confirmed trades a power cut could undo, at most | 361–372 | 387–412 |

Reads cost the same with the longer WAL.

### Fixed: a transaction SQLite had given up could be reported as committed

On some errors, such as a full disk, SQLite rolls the whole transaction back by
itself. With `skip_errors=True`, the default, `save(conn=)` returned False and
the block went on: the writes before the error were gone, those after it were
committed one by one, and `transaction()` ended without an error. Now nothing
more runs in that block, and it ends in an `OperationalError`.

## 0.22.0 — 2026-12-21

### Processes that write to the same file queue for it

SQLite has no queue for its write lock: a process that finds the file locked
can only try again later. esuls did so after pauses of up to 100 ms, while a
process with more writes to do frees the file for ~50 µs at a time, so the
others kept missing it. With 8 processes one could commit 10 times the
transactions of another, and 0.21.0 made this worse.

Now the processes stand in a queue, in order of arrival, on two kernel locks of
their own on the `-wal` file. Whoever waits is asleep, uses no CPU, and is woken
when its turn comes. A process with more writes ready goes on for up to 10 ms,
then goes to the back if somebody is waiting.

Measured with Python 3.14.7 and SQLite 3.53.1, the three versions run
alternately three times, one trade (2 balances + 1 row) per transaction, 4
seconds per run. On another machine than the numbers of 0.21.0 below, so
compare within this table:

| | 0.20.1 | 0.21.0 | now |
|---|---|---|---|
| NORMAL, 8 processes × 16 tasks | 4,391–5,155 /s | 5,507–5,843 /s | 5,188–5,278 /s |
| slowest 1% | 241–341 ms | 771–837 ms | 107–113 ms |
| slowest transaction | 1.1–1.2 s | 2.4–3.2 s | 0.17–0.21 s |
| FULL, 8 processes × 16 tasks | 2,579–2,816 /s | 2,820–2,998 /s | 2,970–3,028 /s |
| slowest 1% | 531–557 ms | 550–682 ms | 68–76 ms |
| slowest transaction | 1.0–1.6 s | 1.0–2.2 s | 0.10–0.14 s |
| NORMAL, 2 processes × 16 tasks | 4,020–4,490 /s | 5,088–5,876 /s | 4,938–5,250 /s |
| slowest 1% | 14–16 ms | 37–83 ms | 26–28 ms |
| slowest transaction | 42–69 ms | 0.9–1.3 s | 39–43 ms |
| NORMAL, 8 × 16 tasks, a pause of ~100 ms between trades: slowest 1% | 18–34 ms | 37–55 ms | 14–15 ms |

The cost is ~10% of 0.21.0's throughput under NORMAL when several processes
write without pause, as the file changes process more often, and 2-3 µs per
single write (~27 → 30 µs) even with one process.

The queue only decides who goes first. What keeps the data safe is still
SQLite's own lock, so nothing stops if the queue fails: a writer whose turn does
not come within 0.1 s tries all the same, and the kernel frees the locks of a
process that dies.

To know about:

- 64-bit Linux only. Elsewhere processes wait as in 0.21.0.
- Upgrade all the processes on a file together. One that does not queue (esuls
  up to 0.21.0, the `sqlite3` shell) goes ahead of those that do: with 2 such
  processes next to 6 upgraded ones, waits were as long as in 0.21.0.

### Python 3.14.7 or later

Was 3.14. uv's build of 3.14.7 comes with SQLite 3.53.1, which has the fix for
[the WAL-reset bug](https://sqlite.org/wal.html#walresetbug). The version of
Python alone does not guarantee it: a distribution's Python uses the system's
SQLite (Fedora's 3.14.8 has 3.51.2, without the fix). This repository now uses
uv's builds only.

### Tests

A test of 0.21.0 failed on slow disks: it limited the length of the WAL, which
depends on the disk, where it meant to check that the WAL starts over.

## 0.21.0 — 2026-12-19

### WAL checkpoints no longer run on the event loop, and the WAL stays short

SQLite checkpoints by itself, inside the COMMIT that takes the WAL past 1000
pages, and a checkpoint fsyncs the WAL and the database. Under the default
`synchronous=NORMAL` that COMMIT runs on the event loop. Now esuls starts the
checkpoint itself, at the same length, in a thread and holding the file's write
lock: writers wait for it, reads and the rest of the loop go on.

Holding the lock fixes a second problem. With several processes writing, a
checkpoint never caught up with the writers, so the WAL could not start over
and grew for as long as the load lasted: ~940 MB in 12 seconds with 8
processes.

Measured with `0.20.1` and this version run alternately three times, one trade
(2 balances + 1 row) per transaction, 4 seconds per run:

| | 0.20.1 | now |
|---|---|---|
| NORMAL, 1 process: event-loop stalls over 10 ms | 95–96 | 0 |
| NORMAL, 1 process: longest stall | 17–180 ms | 4–8 ms |
| NORMAL, 1 process | 5,454–5,712 /s | 5,354–5,519 /s |
| NORMAL, 8 processes × 16 tasks | 4,816–5,156 /s (one run 2,070) | 4,178–4,634 /s |
| FULL, 8 processes × 16 tasks | 1,911–2,252 /s | 1,946–2,014 /s |
| longest WAL, 8 processes | 33,000–90,000 pages | 1,160–1,259 pages |
| event-loop stall in `close()` | 4–12 ms | 2 ms |

The cost is ~3% of the throughput with one process and 7-10% with 8, and a
longer tail when many processes compete: with 128 tasks in 8 processes under
NORMAL, the slowest 1% of the transactions took 1.0–1.7 s before and 3.1–3.9 s
now. Running the checkpoint beside the writers would cost less, and was
rejected: it is what let the WAL grow, and SQLite up to 3.51.2 (3.50.7 and
3.44.6 have the fix) can, very rarely, corrupt a file when a commit resets the
WAL at the instant a checkpoint starts
([the WAL-reset bug](https://sqlite.org/wal.html#walresetbug)).

Behaviour changes to know about:

- `PRAGMA wal_autocheckpoint` on the writer connection reports 10000. It is a
  backstop, for code that writes in a loop without ever giving the event loop
  back (`for x in xs: await db.save(x)`): the WAL can reach ~40 MB there.
- `close()` does its work in a thread. It used to freeze the loop while another
  process held the file, for up to 30 s.

## 0.20.1 — 2026-12-11

### Fix: reopening a file could make later writes disappear (0.19.0, 0.20.0)

`_ensure_wal`, new in 0.19.0, read the database's header with a plain `open()`.
POSIX drops **every** lock a process holds on a file when the process closes
any descriptor of it, so that read took away the locks of the connections the
process already had on the file. The next process to close the same database
then believed it was the last one using it and deleted the `-wal` still in use:
the first process kept committing to a deleted file, with no error, and nobody
else ever saw those writes.

It took three things together: two `AsyncDB` (or an `AsyncDB` and a `sqlite3`
connection) on the same file in one process, one of them opening the file while
the other was using it — after a `close()`, as `async with AsyncDB(...)` per
request does — and another process opening and closing that file. An
application that opens its databases once at startup and closes them at shutdown
was not exposed.

The file is now only opened through SQLite, which keeps track of its own locks.

## 0.20.0 — 2026-12-11

### `AsyncDB(synchronous="FULL")`: durable transactions share one fsync

Under `synchronous=FULL` SQLite fsyncs the WAL inside every COMMIT, holding
the file's write lock. That allows one fsync per transaction and one
transaction at a time, so a file could commit no more durable transactions per
second than its disk does fsyncs, however many tasks or processes sent them.
Now, on a WAL file, the writer commits with `synchronous=NORMAL`. Each caller
waits for an fsync of the WAL that started after its commit, run in a thread
after the write lock is released, and that one fsync covers every commit that
finished before it began. The COMMIT itself still runs in a thread, because
SQLite's automatic checkpoint runs inside it and fsyncs. Measured with
`0.19.0` and this version run alternately, one trade (2 balances + 1 row) per
transaction. Each row compares the two versions back to back; the disk's
fsync took ~4.5 ms during the transaction rows and less during the
point-write row.

| | 0.19.0 | now |
|---|---|---|
| 1 process, 64 tasks | 218–231 /s | 2,131–2,350 /s |
| 8 processes × 16 tasks | 246–249 /s | 2,086 /s |
| 1 task, one transaction after the other | 202–212 /s | 204 /s |
| point writes, 64 / 256 tasks | 13,161–13,723 / 22,114–22,658 /s | 13,012–13,548 / 22,664–23,724 /s |
| longest event-loop stall, 64 tasks | 2.6 ms | 2.2 ms |

Committing several transactions as one would have gone further and changed
what a transaction sees: one that reads through the reader inside the block
would have missed the still-uncommitted writes of those grouped before it.
Transactions still commit one at a time.

Behaviour changes to know about:

- On a WAL file, `PRAGMA synchronous` on the writer connection reports
  NORMAL (1); esuls does the fsync. Readers report FULL (2). On a file not in
  WAL, SQLite keeps doing it, as before.
- For the length of the shared fsync, other connections can read a commit
  that is not on disk yet. Its caller has not been answered yet.
- If that fsync fails, the callers it covered get `OperationalError` ("fsync
  …"); their commits happened, and whether they reached the disk is unknown.

### `AsyncDB`: `get_by_id` and bounded `find` run a SELECT compiled once

They used to rebuild the statement, derive its cache key and go through
SQLAlchemy's execution machinery on every call, with a BEGIN and a ROLLBACK
around each read on the shared read connection: 37 of the 44 µs of a
`get_by_id` went there, for 7 µs of SQLite. They now run a statement compiled
once per shape on the raw sqlite3 connection. Parameters and every column
are converted by the same SQLAlchemy type processors, so the rows are
identical, and errors are SQLAlchemy's. The new tests compare the two paths
on every column type and filter shape. Shapes whose parameter SQLAlchemy
would bind differently (`__in`, `None` values, column comparisons, an int
against a Float column) take SQLAlchemy's path as before. Measured with
`0.19.0` and this version on the same database (1 million rows, in cache):

| reads/s | 0.19.0, 1 process | now | 0.19.0, 16 processes | now |
|---|---|---|---|---|
| `get_by_id` | 20,153 | 89,300 | 138,507 | 535,780 |
| `find(author=…, order_by="-created", limit=20)` | 3,753 | 10,400 | 24,687 | 73,813 |

## 0.19.0 — 2026-12-11

### `AsyncDB`: the write path no longer blocks the event loop, and is ~10x cheaper

- **Lock waits leave the loop.** The writer now runs with `busy_timeout=0`
  and waits for another process's write lock with `asyncio.sleep` (SQLite's
  own schedule of pauses), instead of inside SQLite on the event loop. Before,
  a worker blocked by another process — a second uvicorn worker, a cron job —
  stopped serving every request, reads included, for up to 30 s per attempt
  (up to ~90 s with the 3 retries). The wait now has a 30 s deadline for the
  whole call. Covers point writes, batches, `update_many`/`delete_many`,
  `transaction()` and schema init.
- **Point writes skip the SQL compiler.** `save`, `update_fields` and
  `delete` run a statement compiled once per shape on the raw sqlite3
  connection. The upsert was being rebuilt and recompiled on every call,
  because SQLAlchemy cannot cache `ON CONFLICT DO UPDATE`. Stored bytes are
  unchanged (same bind processors), and so are exception types (wrapped back
  into `sqlalchemy.exc`).
- **Group commit.** Point writes that find the writer busy queue per file
  and are committed as one transaction, each in its own SAVEPOINT; a write
  returns after its COMMIT. Uncontended writes still run at once.
- **`AsyncDB(..., synchronous="FULL")`**: durable commits, with the disk
  wait off the loop and paid once per group. Default stays `"NORMAL"`.
- `update_many` / `delete_many` with a filter no index bounds now run in a
  thread, as unbounded reads already did. `list_migrations()` reads through
  the reader.

Measured (same scripts, before → after):

| | before | after |
|---|---|---|
| `save` / `update_fields` / `delete`, µs, no contention | 400 / 148 / 107 | 42 / 15 / 14 |
| 6 processes × 1000 `save`, writes/s | ~2,280 | ~17,100 |
| ...longest event-loop stall in a worker | 740–836 ms | 2.1 ms |
| `synchronous=FULL`, real disk, 64 / 256 concurrent writers, writes/s | 681 / 634 | 13,579 / 22,648 |

Behaviour changes to know about:

- SQLAlchemy engine events (`before_cursor_execute`, `commit`, `echo`) no
  longer see `save` / `update_fields` / `delete` outside a `transaction()`.
- In a group, a failed COMMIT (disk full, I/O error) fails every write in it.
- A write cancelled while it waits in the queue is not written; one
  cancelled after its group started may still commit.
- `max_retries` on point writes is accepted but no longer counts lock waits:
  those are bounded by the 30 s deadline.
- The writer connection reports `PRAGMA busy_timeout` = 0 (the reader keeps
  30000).

### `AsyncDB`: several processes can create the same database file at once

Switching a new file to WAL needs the write lock, and SQLite refuses that
lock at once, ignoring `busy_timeout`, to a connection that already holds a
read lock, which is the case inside `PRAGMA journal_mode=WAL`. When several
processes opened a file that did not exist yet, all but one could fail on the
first operation with "database is locked". This already happened before the
write-path rework above. Measured with 6 processes starting together: 15–26
failed opens out of 360. Now the switch to WAL happens before the first
connection, waiting for the lock on the event loop within the same 30 s.
After the fix: 0 failed opens out of 240. A file already in WAL is recognised
from its header with no extra connection.

## 0.18.0 — 2026-11-25

### `esuls-probe`: drop the `subdomains` check

- Removed the `subdomains` check and its `esuls-probe subdomains` command. Its
  only data source was crt.sh, which is too often slow, rate-limited or 5xx to
  be dependable; `full` no longer runs it. A crt.sh timeout also wrongly made
  `full` exit 3 (error) about the target, which is gone with it.
- `check_subdomains` is no longer exported from `esuls.probe` / `esuls`.

## 0.17.0 — 2026-11-24

### `esuls-probe`: dns, subdomains, open relay, HTTP methods

- **`dns`**: open resolver (recursive query for an external name, high),
  AXFR attempt per authoritative nameserver (high), DNSSEC presence.
- **`subdomains`**: Certificate Transparency enumeration through crt.sh (the
  target is not queried) and dangling-CNAME takeover detection (NXDOMAIN target
  or a known "unclaimed" page; high).
- **`email`**: lists the SPF `include:`/`ip4:`/`ip6:` mechanisms; opt-in
  `--check-open-relay` / `--mx-port` tries `RCPT TO` an external address on the
  MX hosts and stops before `DATA` (never part of `full`).
- **`methods`**: advertised `PUT/DELETE/CONNECT/PATCH/TRACE` (medium) and TRACE
  echo (XST); never sends a write method.
- **`paths`** flags autoindex pages (low); **`exposed`** notes `security.txt`.
- `full` runs `dns`, `subdomains` and `methods`; domain checks skip IPs/loopback.

## 0.16.0 — 2026-11-24

### `esuls-probe ports`: service banner and TLS-capability fingerprint

Known service ports are now fingerprinted read-only: FTP (`FEAT`), SMTP
(`EHLO`), POP3 (`CAPA`), IMAP (`CAPABILITY`) and SSH (banner only), each with
the protocol's quit, never authenticating. A server not advertising
`AUTH TLS` / `STARTTLS` / `STLS` is a medium plaintext finding; banner and
server hostname are in the detail. Implicit-TLS ports 465/993/995 get a TLS
connect and an info finding. Per-read cap of 3s. `--no-banner` falls back to a
bare connect; the opt-in `--check-plaintext-auth` sends one non-credential
login step (never a password) to see whether TLS is enforced first.

## 0.15.0 — 2026-11-24

### Page boxes, text positions, and `esuls-pdf compare`

**`read_pdf_page_boxes()`** — Media/Crop/Bleed/Trim/Art boxes *as written*
(no defaulting: which boxes a producer writes is a fingerprint), size, rotation
and the paper format (A4, Letter, …).

**`read_pdf_text_runs()` / `read_pdf_text_lines()`** — every text run with
baseline origin, estimated end, rendered size, font and paint order; runs
merged into visual lines with their run count and the extent of the first and
last gap-separated group (label, value). `inspect --full` prints both.

**`compare_pdfs(suspect, reference)` / `esuls-pdf compare A B [--json]`** —
for two documents that should come from the same issuer:

- *fingerprint* differences: PDF version, /ID format, metadata, page size and
  boxes written, font-subset naming (sequential `AAAAAA`-style vs random),
  resource naming patterns, image encodings, runs per line;
- *layout*: the offset between the pages (median over identical unique lines
  and same-size images), labels in common, the fields that differ (token
  diff), lines moved or present on one side, images paired with their pixel
  size and encoding;
- *anomalies*, the edit signals: a line that leaves a column edge the other
  file keeps (`alignment_break` — e.g. an amount retyped from its old left
  edge, poking out of a right-aligned column; equal-length text sharing an
  edge is not taken as a column), a line split into runs differently while
  the others match (`segmentation`), a line painted in two moments with other
  text in between (`split_painting` — a value appended after the page was
  built), a whole line out of order in the stream (`paint_order`), a changed
  field in another font, size or baseline.

Different values between two genuine documents are expected and are reported
as information, not anomalies. Tests: `test_pdf_compare.py`, on a synthetic
statement template with one variant per edit pattern.

### Type0 text decoding, real glyph widths

Text in Type0/Identity-H fonts — what browsers, Skia, Office and most
libraries write for embedded TrueType — is now decoded directly: 2-byte
codes, the ToUnicode CMap (`bfchar`, both `bfrange` forms, multi-character
destinations such as the `fi` ligature) and the descendant's `/W` + `/DW`
widths. Before, these runs often came out as `[n glyphs]`, and end positions
used a half-em guess per glyph (lines could end past the page edge).

Also fixed for simple fonts: glyph widths were looked up by character code
while pypdf keys them by the mapped character, so a default width was used.

Every run and line now says whether its text is real (`decoded`; unmapped
glyphs show as `�`) and whether `x_end` uses real widths (`widths_known`). A
"run" is now one text-showing operator: the pieces of a kerned `TJ` array
count once (`pieces` keeps the raw count), so a generator that kerns no longer
looks like one that splits lines.

`compare_pdfs` no longer treats undecodable lines as identical because their
placeholders match: they are listed as `unverifiable` with their glyph counts,
are not used as offset anchors, and right-edge alignment checks skip lines
without real widths. Tests: `test_pdf_type0.py`.
## 0.14.0 — 2026-11-24

### `esuls-probe`: ports, auth, tls and email checks (outside view of a VM)

Four new checks (and `full` runs them): `ports` (stdlib TCP connect scan of a
curated ~40-port set or `--ports 22,80,8000-8010`; dangerous exposures such as
databases, Caddy admin, RabbitMQ, VNC are medium, Redis answering `PING`
without AUTH is high), `auth` (wrong-credential logins until the first
lockout/429/503/403 fires, then stop; medium if nothing defends within
`--max-attempts`; loopback targets downgraded like `ratelimit`), `tls`
(certificate expiry, SAN match, trust, negotiated protocol, TLS 1.0/1.1
acceptance) and `email` (MX, SPF, DMARC, DKIM per `--selector`). The `probe`
extra now also installs `dnspython>=2.6` (imported lazily by `email` only).
`full` gains `--skip CHECK`, and runs each HTTP check under its own simulated
client IP (from `203.0.113.0/24`, or a user-supplied `X-Forwarded-For` as the
base) so a per-IP rate limit on one check no longer poisons the next.

## 0.13.0 — 2026-11-24

### `esuls-probe`: self-assessment web probe (new `probe` extra)

`pip install 'esuls[probe]'` adds a console script and the `esuls.probe`
package for scanning your own sites: `paths` (wordlist discovery with a
mandatory soft-404 baseline, `%EXT%` expansion, `--recursive`), `exposed`
(`.git`, `.env`, `.DS_Store`, dumps, backups, phpinfo, actuator ... each with a
content validator so catch-all 200s are not reported; secrets are redacted),
`headers` (security headers, cookie flags, http->https redirect), `ratelimit`,
`cors`, and `full` (one merged report; a failing check is recorded as an error
and the rest still run). Uses `httpx` directly: no redirects, no retries, exact
headers. `--json`, `-o FILE`; exit 0 = nothing above info, 1 = low+, 3 = error.

## 0.12.1 — 2026-11-03

### `inspect --full` no longer prints every logo as "0% of page"

Image placements below 10% of the page are shown with one decimal
(`0.4% of page`); whole-number rounding made every logo and icon read "0%".
Display only: `page_fraction` in the report was already exact.

## 0.12.0 — 2026-11-03

### Text hidden under images

The cheapest edit of a PDF is not editing the text — that needs a font with
the right glyphs — but painting an image over a value (a screenshot of the new
number, or a plain box) and typing the new value on top. Nothing is added to
the fonts, so the font checks stay silent, while the original text is still in
the file, underneath.

New `esuls.pdf.layout.read_pdf_image_placements()`: a small content-stream
interpreter (graphics-state stack, CTM, text matrices and `TJ` kerning, Form
XObjects with their `/Matrix`, inline `BI…EI` images) that returns every image
placement with its box on the page, its share of the page, whether it has an
alpha/colour-key mask, the **earlier** visible text it covers and the
**later** text drawn over it. Text is decoded with pypdf's font tables;
undecodable runs still count, as `[n glyphs]`.

Paint order is the discriminator: an image only "covers" text painted before
it. Backgrounds and letterheads (painted first) and OCR layers (invisible
text, `Tr 3`) never count.

| code | severity | when |
|---|---|---|
| `content.text_covered_by_image` | warning | an opaque image is painted over earlier text — the finding quotes the hidden text and what was drawn on top |
| `content.text_covered_by_image` | info | the same, but the image is transparent (stamps, logos with alpha) |

`PdfReport.content["placements"]` carries the data; `esuls-pdf inspect --full`
prints each placement in paint order. Tests: `test_pdf_layout.py`. Positions
are estimates (glyph widths, centre-in-box rule); vector shapes (a white
rectangle drawn with `re f`) are not considered yet.

## 0.11.0 — 2026-11-03

### `esuls.pdf` verifies signatures instead of counting them

Until now a signed PDF earned one line in the summary — `1 signature(s)` — and
an exemption: `structure.incremental_updates` skips signed files, because
signing *is* an incremental update. So the cheapest forgery there is, editing a
signed invoice and leaving the signature dictionary in place, came out
**clean**.

The new `pdf-sign` extra (`pip install 'esuls[pdf-sign]'`, pulled in by `all`)
adds `verify_pdf_signatures()` / `async_verify_pdf_signatures()`, built on
pyHanko. Each embedded signature and document timestamp becomes a
`SignatureCheck`: `intact` (digest over `/ByteRange`), `valid` (CMS signature
against the signer key), `trusted` (chain to a root you supply), `revoked`,
`coverage`, `modification_level` / `docmdp_ok` (pyHanko's diff analysis of the
revisions appended afterwards), and the embedded timestamp's trust.

`check_pdf()` runs it whenever the file has signatures, and the results become
findings:

| code | severity | when |
|---|---|---|
| `signature.digest_mismatch` | critical | a signed byte was changed |
| `signature.invalid` | critical | the signature was not made by the certificate's key |
| `signature.revoked` | critical | signer certificate revoked (from data embedded in the file) |
| `signature.modified_after_signing` | critical | later revisions go beyond what the signature permits |
| `signature.unparseable` | critical | pyHanko cannot validate this signature at all |
| `signature.untrusted` | warning | valid, but does not chain to a trust root |
| `signature.timestamp_untrusted` | warning | the embedded timestamp token is not trusted |
| `signature.read_error` | warning | pypdf sees signatures, pyHanko cannot parse the file |
| `signature.unsigned_updates` | info | revisions after the last signature that pyHanko deems harmless |
| `signature.not_verified` | info | pyHanko missing, or `verify_signatures=False` |

`PdfReport.signatures` carries the per-signature results (and `to_dict()`
serialises them). `esuls-pdf check` gains `--trust-root PEM/DER` (repeatable)
and `--no-verify-signatures`, and prints one line per signature.

Two deliberate choices:

- **Trust is explicit.** Only the roots passed in are trusted; the OS store is
  never used. It holds TLS server CAs, not document-signing trust lists, it
  differs between machines, and pyHanko is removing the fallback. Without
  `trust_roots` a signed file is therefore at best `suspicious`.
- **Validation is offline.** No OCSP/CRL/AIA fetching: those URLs come from
  the (untrusted) file, and network I/O would make the verdict depend on when
  you ran it.

Known gap, surfaced rather than hidden: pyHanko classifies an Info-dict edit
after signing as a metadata-only update, the same bucket as LTV data, so the
signature stays valid. Such a file gets `signature.unsigned_updates` (info)
with the modification level, not a worse verdict.

`import esuls.pdf` still does not import pyHanko; it loads on first use.
`src/esuls/tests/test_pdf_signatures.py` covers it on synthetic PDFs signed
with self-signed and CA-issued certificates minted per test: byte tampering, a
key that does not match its certificate, a same-name impostor certificate,
edits after signing, countersignatures, expiry and `validation_time`, signature
and document timestamps (pyHanko's dummy TSA), use inside a running event
loop, and the CLI exit codes.

### Fonts and images as evidence of editing

Typing onto an existing PDF needs glyphs the original font subset does not
have, so editors add a NEW font; pasting a logo or a patch over a number adds
a new image. New module `esuls.pdf.content`:

- `read_pdf_fonts()` / `read_pdf_images()` / `read_pdf_content()` — what page
  content uses (resources inherited from `/Pages`, nested Form XObjects
  included): font family, subset prefix, type, embedded or not; image size,
  filters, colour space, and the image editor named in a JPEG's metadata.
- `read_pdf_revision_content()` — rebuilds each earlier revision (the file
  cut at its `%%EOF`, skipping the extra one of linearized files) and reports
  the fonts/images each update added, plus fonts rewritten in place under the
  same object number. Capped at the last 32 updates.

Annotation appearances (signature widgets, form-field values, comments) are
deliberately not page content: they are legitimate later additions.

| code | severity | when |
|---|---|---|
| `content.fonts_added_in_update` | warning | a later revision added a font to page content |
| `content.fonts_modified_in_update` | warning | a later revision rewrote a font object (e.g. new subset) |
| `content.images_added_in_update` | warning | a later revision added an image to page content |
| `content.image_editor_metadata` | warning | a JPEG says Photoshop, GIMP, Paint.NET, … |
| `content.duplicate_font_subset` | info | two subsets of one face, same type, on one page |
| `content.mixed_font_embedding` | info | a non-embedded, non-standard font next to embedded ones |

The single-revision heuristics are info on purpose: run over 42 real-world
PDFs, the only hits were duplicate subsets from Chromium/Skia and an Acrobat
"combine files" — legitimate producers. The revision diff is the strong signal,
and it only exists while the file has not been fully re-saved.

`PdfReport.content` carries the inventory; `esuls-pdf inspect --full` prints
fonts, images and per-revision additions. Tests: `test_pdf_content.py`.

## 0.10.0 — 2026-09-04

### The writer takes its lock up front, so a second process can exist

A plain `BEGIN` is DEFERRED: the transaction takes no lock until its first
statement, and a read-only one. A transaction that reads and then writes — which
is nearly every interesting one, `save()` and `update_fields()` included — has to
UPGRADE that shared lock partway through, and SQLite refuses the upgrade with
SQLITE_BUSY **immediately**, without consulting `busy_timeout`. Honouring the
timeout there would deadlock: both connections would sit holding a read lock,
each waiting for the other to drop one. So the caller gets "database is locked"
with no waiting and no retry.

Inside ONE process it never shows. The writer is a `StaticPool` of a single
connection, so writers already queue in Python and no two ever race. It appears
the moment a second PROCESS opens the same file — N uvicorn workers, a cron job,
a maintenance script run while the site is up. Measured on a real site during a
load test, 6 workers, 70 seconds:

| | writes accepted | "database is locked" | throughput |
|---|---|---|---|
| `BEGIN` (deferred) | 44% | 246.910 | — |
| `BEGIN IMMEDIATE` | **100%** | **0** | **+40%** |

The writer engine now begins with `BEGIN IMMEDIATE`. The lock is taken at the
start, there is nothing to upgrade, and `busy_timeout` does the job it was
always meant to: writers queue instead of failing. The READER keeps the deferred
`BEGIN` — it never upgrades, and a deferred read is what lets WAL readers run
beside the writer.

`src/esuls/tests/test_multiprocess_writes.py` is the regression: six forked
processes, a hundred read-then-write transactions each, and not one lost. It
fails on the old behaviour with 438 of 600 writes rejected.

### `checkpoint()` no longer runs inside a write transaction

Fallout from the above, and a latent bug it made visible: `checkpoint()` used
`writer.connect()`, so with `BEGIN IMMEDIATE` its first statement took a write
lock and `PRAGMA wal_checkpoint` failed with SQLITE_LOCKED. A checkpoint is a
file-level operation, not a query, and has no business inside a transaction —
it now runs on a raw connection, the same shape `close()` already used.

## 0.9.0 — 2026-09-03

### Foreign keys become declarable

`metadata={"foreign_key": "parent.id"}` has been in the schema builder since the
SQLAlchemy port, and in the layout this library encourages — one `AsyncDB` per
table — it could never work. Each instance built its own `MetaData`, and
SQLAlchemy resolves a `ForeignKey` by looking the referenced table up in the
*same* `MetaData`, so the reference had nothing to resolve against and DDL died
with `NoReferencedTableError`. The feature was documented, tested only for the
PRAGMA being live, and undeclarable in practice.

**One `MetaData` per database file now, shared by every `AsyncDB` on it.** The
file is the right boundary and not a compromise: SQLite cannot hold a constraint
across two database files any more than it can make a transaction atomic across
them, so two tables that can reference each other are exactly two tables in one
file.

```python
@dataclass
class Enrollment(TimestampedModel):
    group_id: str = field(default=None, metadata={
        "index": True, "foreign_key": "class_group.id", "on_delete": "CASCADE"})

DB_GROUP      = AsyncDB("app.db", "class_group", Group)
DB_ENROLLMENT = AsyncDB("app.db", "enrollment", Enrollment)
```

The constraint reaches the schema, so `PRAGMA foreign_keys=ON` finally has
something to enforce: an orphan INSERT raises `IntegrityError`, and
`ON DELETE CASCADE` runs in the database instead of being an application's
job to remember.

Declaration order does not matter — a reference resolves when the DDL is
emitted, not when the dataclass is read — but the referenced model's `AsyncDB`
must have been constructed before the first *use* of the referring one. When it
has not been, the `NoReferencedTableError` now says so and says what to do,
instead of naming a table the caller never wrote.

`create_all` deliberately runs over the whole file's `MetaData` rather than the
one table: SQLAlchemy emits `CREATE TABLE` in dependency order, so a child
declared before its parent still lands after it. Restricting it would create a
child whose parent table does not exist, and with `foreign_keys=ON` that
surfaces much later, as `no such table` on the first INSERT.

Re-declaring a table with a *different* dataclass keeps working and keeps
meaning what it meant: that is what schema drift looks like from inside one
process (a model that gained a column since the table was created), so the new
declaration replaces the old one and the retrofit path reconciles it with the
live database. Two `AsyncDB` built from the *same* class share one `Table`.

### A new table no longer burns its neighbours' migrations

`PRAGMA user_version` is a property of the DATABASE. "Is it new?" was asked
about one TABLE. So adding a table to a database that already existed took the
fresh-schema path and **leap-frogged `user_version` to the highest declared
migration**, skipping every migration still pending for every *other* table in
the file.

It skipped them silently. Nothing raised, nothing logged: the migration simply
never ran, and because the pointer had already moved past it, it never ran on
any later start either. Adding a table to a live schema is one of the most
ordinary things a project does, which is exactly what kept this quiet.

A new table in an existing database now applies what is pending, like every
other path. A brand-new *database* still leap-frogs, which was always the
correct half of the rule: a schema `create_all` just built from the current
dataclasses is by definition current, and re-running migrations against it would
only re-do what CREATE TABLE did.

**Upgrading:** on the first start after this release, any migration that was
silently skipped will actually run. That is the point, and it is also the thing
to look at before deploying — if one of those was applied by hand in the
meantime, it will be applied again. Check `PRAGMA user_version` against your
`migrations/` directory on each live database first.

### Notes

No API surface changed, and nothing needs updating in a project that declares
no foreign keys and has no `migrations/` directory.

## 0.8.0 — 2026-09-03

### Foreign keys become declarable

`metadata={"foreign_key": "parent.id"}` has been in the schema builder since the
SQLAlchemy port, and in the layout this library encourages — one `AsyncDB` per
table — it could never work. Each instance built its own `MetaData`, and
SQLAlchemy resolves a `ForeignKey` by looking the referenced table up in the
*same* `MetaData`, so the reference had nothing to resolve against and DDL died
with `NoReferencedTableError`. The feature was documented, tested only for the
PRAGMA being live, and undeclarable in practice.

**One `MetaData` per database file now, shared by every `AsyncDB` on it.** The
file is the right boundary and not a compromise: SQLite cannot hold a constraint
across two database files any more than it can make a transaction atomic across
them, so two tables that can reference each other are exactly two tables in one
file.

```python
@dataclass
class Enrollment(TimestampedModel):
    group_id: str = field(default=None, metadata={
        "index": True, "foreign_key": "class_group.id", "on_delete": "CASCADE"})

DB_GROUP      = AsyncDB("app.db", "class_group", Group)
DB_ENROLLMENT = AsyncDB("app.db", "enrollment", Enrollment)
```

The constraint reaches the schema, so `PRAGMA foreign_keys=ON` finally has
something to enforce: an orphan INSERT raises `IntegrityError`, and
`ON DELETE CASCADE` runs in the database instead of being an application's
job to remember.

Declaration order does not matter — a reference resolves when the DDL is
emitted, not when the dataclass is read — but the referenced model's `AsyncDB`
must have been constructed before the first *use* of the referring one. When it
has not been, the `NoReferencedTableError` now says so and says what to do,
instead of naming a table the caller never wrote.

`create_all` deliberately runs over the whole file's `MetaData` rather than the
one table: SQLAlchemy emits `CREATE TABLE` in dependency order, so a child
declared before its parent still lands after it. Restricting it would create a
child whose parent table does not exist, and with `foreign_keys=ON` that
surfaces much later, as `no such table` on the first INSERT.

### Notes

Re-declaring a table with a *different* dataclass keeps working and keeps
meaning what it meant: that is what schema drift looks like from inside one
process (a model that gained a column since the table was created), so the new
declaration replaces the old one and the retrofit path reconciles it with the
live database. Two `AsyncDB` built from the *same* class share one `Table`.

No API surface changed, and nothing needs updating in a project that declares no
foreign keys.

## 0.7.0 — 2026-09-01

### The hot read path stops rebuilding what it can keep

Two changes, both inside `AsyncDB`, no API surface touched. A profile of
`get_by_id` said esuls' own code was **2.7% of the call** — everything else was
SQLAlchemy being asked to do the same work again on every query. So the work is
done once instead.

**One shared read connection per (database file, event loop).** Bounded reads no
longer check a connection out of the pool per query: the checkout, the
`Connection` object and the checkout/checkin events cost more than the query
itself. It is safe for the same reason the synchronous layer is: a bounded read
has no `await` inside, so the loop cannot interleave a second query onto it, and
the connection never leaves the loop's thread — threaded reads (`stream`,
`aggregate`, unindexed scans) keep taking their own.

That connection ends its read transaction after every query, and **this is the
part that is one mistake away from a silent bug**: SQLAlchemy opens a transaction
on first execute and holds it, so a connection living for the life of the process
would keep serving the snapshot it first saw — a row written a second ago
invisible for ever — and SQLite could never checkpoint the WAL past that open
read. `isolation_level="AUTOCOMMIT"` does not prevent it: this module's own
`begin` listener (which exists so migrations get transactional DDL) fires anyway
and emits a real `BEGIN`. `tests/test_db_sync_layer.py` pins it with an outside
`sqlite3` writer, and the test fails if the `rollback()` is removed.

**`get_by_id`'s statement is built once**, with the id as a bound parameter.
Rebuilding it per call meant coercing the comparison and re-deriving the
statement's cache key every time — the largest single entry in the profile.

Measured with `benchmarks/db_bench.py`, same machine, across the three versions:

| workload | 0.5.1 | 0.6.0 | 0.7.0 |
|---|---|---|---|
| 50 sequential `get_by_id` | 1,867/s | 4,912/s | **17,247/s** |
| 25 concurrent `find(limit=100)` | 259/s | 1,499/s | **1,951/s** |
| 50 filtered `find` | 503/s | 850/s | **1,140/s** |
| 50 sequential `count()` | 1,856/s | 2,599/s | **5,093/s** |
| 50 `update_fields` | 1,527/s | 4,767/s | **6,071/s** |
| 50 sequential `save()` | 940/s | 2,240/s | **2,369/s** |
| batch insert | 29,756/s | 39,142/s | **44,749/s** |

End to end on a FastAPI page issuing 11 queries: **122 → 372 → 645 req/s**. The
same page written against raw `sqlite3` by hand reaches 1,165, so what this layer
now costs is 1.8x — it was 3.9x when the measuring started.

## 0.6.0 — 2026-09-01

### The execution layer is synchronous; the API is unchanged

`AsyncDB` now drives SQLAlchemy's **synchronous** engine and runs bounded queries
inline on the event loop. Every public method is still `async def`, every call
site keeps its `await`, and `transaction()` still yields something you
`await conn.execute(...)` on — including the migration files sitting in consumer
repos, which get an adapter rather than a bare connection.

The reason is a measurement. A point SELECT on a warm page cache is **4
microseconds**; reaching it through aiosqlite + SQLAlchemy's async bridge cost
**247**. aiosqlite hands each statement to a worker thread and back — one full
event-loop yield per statement — and the async bridge adds greenlet round trips
on top, all to keep the loop free during a wait that does not exist for a local
file. The loop was being suspended for 4 microseconds of work and 240 of
ceremony.

What keeps this honest is that "bounded" is checked, not assumed. `_bounded()`
asks the SCHEMA whether the query can be answered from the primary key, a
declared index, a unique column or a LIMIT. If it can, it runs inline. If it
cannot — `fetch_all()`, `aggregate()`, `stream()`, a filter on an unindexed
column, a batch write whose size the caller chose — it goes to a worker thread,
because that is the query that can hold the loop for as long as the table is big.

Measured with `benchmarks/db_bench.py`, same machine, same run:

| workload | 0.5.1 | 0.6.0 |
|---|---|---|
| 50 sequential `get_by_id` | 1,867/s | **4,912/s** |
| 25 concurrent `find(limit=100)` | 259/s | **1,499/s** |
| 50 filtered `find` | 503/s | **850/s** |
| 50 sequential `save()` | 940/s | **2,240/s** (p99 6.65 ms → 1.13 ms) |
| 50 `update_fields` | 1,527/s | **4,767/s** |
| batch insert | 29,756/s | **39,142/s** |

End to end on a FastAPI page issuing 11 queries: 122 → 335 req/s. Hand-written
`sqlite3` on the same page reaches 471, so the gap that used to argue for
dropping this layer in favour of raw SQL is now 1.4x.

### Fix: `transaction()` could hand two callers one transaction

This is why 0.6.0 is not merely a speed release. `transaction()` deliberately did
not take the write lock, on the grounds that "the writer engine uses a StaticPool
of size 1, so two concurrent writers queue at the pool level". StaticPool does
not queue — it hands the **same connection** to every caller. Two overlapping
transactions therefore shared one connection and one transaction: the second
`BEGIN` raised `cannot start a transaction within a transaction`, and when the
timing let both through, a rollback in one erased writes the other had already
been told were committed. On a signup endpoint under a 200-caller rush that
produced 36 success responses against 30 rows — the data consistent, the answers
not.

A write transaction now holds the per-loop write lock for the whole block, so
concurrent transactions queue. Callers who had noticed and wrapped their own
mutex around it can drop it. `tests/test_db_sync_layer.py` pins the three
properties (no interleaving, no cross-transaction rollback, single writes queue
behind an open transaction); all three fail against 0.5.1.

### Fix: `close()` never actually checkpointed the WAL

`PRAGMA wal_checkpoint(TRUNCATE)` ran while both connection pools were still
open, so SQLite refused it with "database table is locked" — logged at DEBUG,
i.e. nowhere — and the `-wal` file carried across restarts instead of folding
back into the database. The checkpoint now runs last, on its own connection,
after both engines are disposed. Measured: a 1.8 MB `-wal` that used to survive
`close()` is now gone.

### New: `db.col("name")`

The column object, for the write the database must compute itself:
`update_many({"taken": db.col("taken") + 1}, id=x, taken__lt=db.col("capacity"))`.
Read-modify-write in Python is the most common way to lose data on this layer,
and it does not take multiple processes: 200 coroutines each reading a counter
before any of them writes land 200 increments as one. Measured on a real
endpoint, 200 concurrent claims on a 30-seat course wrote 91 rows through
read-then-write and exactly 30 through a single atomic statement. Naming a column
also lets a filter compare two of them, which is what removes the window between
"check the capacity" and "insert".

### Also

- Engines are process-global instead of per-event-loop (a synchronous engine has
  no loop to be bound to), which removes the "bound to a different event loop"
  class of failure the per-loop registry existed to work around. The write locks
  stay per-loop, because `asyncio.Lock` does bind.
- Engines and the schema-init flag are cached on the instance: reaching them used
  to cost a WeakKeyDictionary lookup keyed on the running loop plus a dict lookup
  on every call.

## 0.5.1 — 2026-07-27

### Fix: NULLs were counted as duplicates, refusing valid UNIQUE indexes

0.5.0's duplicate pre-check ran `GROUP BY col HAVING COUNT(*) > 1` over the
whole table. SQL groups all NULLs together, so N rows with a NULL in the indexed
column looked like N duplicates and the index was skipped — even though SQL
treats NULLs as DISTINCT and SQLite would have built it without complaint.

This hit the common case, not an edge one: an optional-but-unique column (a
handle, a slug, an external id) is mostly NULL before the feature that fills it
ships, so 0.5.0 would refuse the very index the column was declared to have. The
pre-check now excludes rows with a NULL in any indexed column, matching SQLite's
own rule (a row is exempt from a composite UNIQUE if ANY of its columns is NULL).

Found by running 0.5.0 against a real database whose `handle` column was
entirely NULL.

### Known gap, now documented and tested

`__unique_together__` compiles to a table-level `UniqueConstraint`, not an
`Index`, and SQLite cannot ALTER-add a table constraint — so it is still NOT
retrofitted onto an existing table. Adding one to a live model needs a migration
or a hand-written composite `CREATE UNIQUE INDEX`. Only per-field
`metadata={"unique": True}` / `{"index": True}` is retrofitted.

## 0.5.0 — 2026-07-27

### Declared indexes are now actually created on an existing table

`AsyncDB` retrofits missing **columns** onto a table it did not create, then
called `metadata.create_all` to "pick up any new indexes". It never did:
SQLAlchemy's `checkfirst` skips an existing table **wholesale**, indexes
included. So adding `metadata={"index": True}` — or, worse,
`{"unique": True}` — to a dataclass whose table already existed added the
column and silently enforced nothing. The declaration read as binding while
duplicates kept being accepted, and the only way to find out was a corrupted
invariant much later. Two consumers had already hand-written raw
`CREATE UNIQUE INDEX` statements in their app startup to work around it.

A new `_ensure_indexes` runs in the existing-table branch of schema init and
issues `CREATE [UNIQUE] INDEX IF NOT EXISTS` for every declared index the live
table lacks. Idempotent, and unchanged for freshly created tables.

**A UNIQUE index whose column already holds duplicates is SKIPPED**, not
attempted: SQLite refuses to build it, and that error would abort schema init —
i.e. startup — for a database that accumulated duplicates *precisely because*
the constraint was missing. The column is logged at ERROR with the index name
instead. Deduplicating is a decision for a human with the domain in mind, not
for a boot path. Fix the data, restart, and the index is created.

**Minor, not patch:** on an existing deployment this begins creating indexes
that were silently absent. Expect a one-off cost on the first boot after
upgrading for large tables, and check the logs for skipped UNIQUE indexes —
each one is a constraint your code believes it has and does not.

## 0.4.0 — 2026-07-09

### Optional dependencies: the heavy stack is now behind per-feature extras

The core install used to pull **everything** — httpx, curl_cffi, Pillow, pypdf,
python-magic, and Playwright (~170 MB with its Node driver). A consumer that
only used the DB/config layer (e.g. an SSR web app) still dragged the whole
scraping stack into its virtualenv and, when compiled with Nuitka, into the
binary. Now the core is just the async utils + the SQLAlchemy DB layer, and each
heavier surface is an **optional extra**:

| install | adds |
|---|---|
| `esuls` | core: `AsyncDB`, models, `run_parallel` |
| `esuls[config]` | `load_config` / `generate_example_files` (OmegaConf) |
| `esuls[http]` | `make_request` / `AsyncRequest` (httpx) |
| `esuls[scraping]` | `make_request_cffi` / `make_request_playwright` (curl_cffi + Playwright) |
| `esuls[pdf]` | PDF metadata/inspection + the `esuls-pdf` CLI |
| `esuls[icons]` | `download_icon` (Pillow + libmagic) |
| `esuls[all]` | everything (the pre-0.4 default) |

**BREAKING (install-time only — the Python API is unchanged).** If you use the
HTTP/scraping/PDF/icon helpers, add the matching extra. The fastest migration is
the catch-all: change your dependency `esuls` → **`esuls[all]`** and nothing else
moves. The `esuls-pdf` console script now requires `esuls[pdf]`.

### Lazy public API (PEP 562)

`from esuls import AsyncDB` (and every other symbol) still works exactly as
before, but the top-level package now imports the optional submodules **lazily**,
on first access. So `import esuls` for DB/config work no longer imports
Playwright at all. Accessing a symbol whose extra isn't installed raises a clear
`ImportError` that names the extra to install, instead of a cryptic
`No module named 'playwright_stealth'`.

Internally, `request_cli` moved its `curl_cffi` / `fake_useragent` /
`playwright_stealth` imports **function-local**, so importing the module (or the
httpx-only `make_request` path) needs only httpx; `fake_useragent` is now soft
(falls back to a static UA if absent). Guarded by `tests/test_lazy_imports.py`,
which asserts `import esuls` never pulls the heavy stack into `sys.modules`.

### Dev tooling → PEP 735 dependency groups

The `dev` **extra** became a `[dependency-groups]` entry, so test tooling no
longer ships in the wheel or leaks into consumers. Run the suite with
`uv run --all-extras --group dev pytest`.

## 0.2.5 — 2026-07-06

### `load_config`: `*.local.yaml` now overrides the committed defaults

`load_config` merged the YAML files in plain alphabetical order. Because
`config.local.yaml` sorts *before* `config.yaml` (`'l' < 'y'`), the local file
was merged **first** and the committed `config.yaml` **won** every shared key —
the exact opposite of what a "local override" file is supposed to do.

`*.local.yaml` files are now ordered to merge **last**, so local values
(secrets **and** per-environment overrides) take precedence over the
version-controlled defaults. Non-local files, then local files, each keep
alphabetical order within their group.

**Behavior change:** if you relied on `config.yaml` winning a key that is also
present in a `*.local.yaml`, that key now resolves to the local value. The
common case — disjoint key sets, i.e. secrets *only* in the local file — is
unaffected. Covered by `tests/test_config_loader.py`.

## 0.2.0 — 2026-05-15

### Architecture: AsyncDB now built on SQLAlchemy 2.0 Core async

Internals replaced; **public API stays compatible** (`save`, `find`, `count`,
`delete`, `update_fields`, `get_by_id`, `exists`, `fetch_all`, `transaction`,
`close`) except where explicitly noted below. SQLite is still the backend
(via `aiosqlite`); SQLA Core handles SQL construction, parameter binding,
type roundtripping, and connection pooling.

#### Bug fixes (these were data-correctness footguns in 0.1.x)

- **`str` columns no longer auto-decode JSON.** Previously the read path
  blindly tried `json.loads(value)` on every string column, silently
  turning a TEXT field holding `"123"` into `int 123`, `"true"` into
  `bool`, etc. With the new TypeDecorator system, plain `str` fields
  stay strings. **Regression test:** `test_str_column_holding_json_text_stays_str`.
- **`Decimal` precision preserved.** The old code coerced to `float`,
  truncating arbitrary-precision decimals. Now stored as TEXT via a
  dedicated decorator; `Decimal("3.14159265358979323846")` round-trips
  exactly.
- **PEP 604 unions in schemas (`int | None`)** are recognised. The old
  type detector only handled `typing.Union`/`Optional` and treated
  `int | None` as the fallback JSON path.
- **No silent `ast.literal_eval` recovery on bytes columns.** Out-of-band
  writes that bypassed the TypeDecorator (raw `sqlite3` connections)
  are now passed through unchanged on read instead of being silently
  "recovered" as bytes from string literals.

#### Performance improvements

- **Concurrent reads via a 4-connection reader pool.** Previously a
  single persistent connection serialised all reads; now WAL-mode
  reads run in parallel up to `pool_size`.
- **Tuned PRAGMA set on every connect** (writer + reader): `journal_mode=WAL`,
  `synchronous=NORMAL`, `foreign_keys=ON`, `mmap_size=256MB`,
  `temp_store=MEMORY`, `cache_size=64MB`, `busy_timeout=30000`,
  `wal_autocheckpoint=1000`.
- **`PRAGMA optimize`** runs on every `close()`; **`wal_checkpoint(TRUNCATE)`**
  bounds WAL growth at close.
- **`db.checkpoint(mode)`** exposes manual WAL checkpoint control.

#### New schema base classes

`BaseModel` is now an alias for `TimestampedModel`. Pick a base by needs:

- `IdModel` — `str` PK only, no timestamps. Cache/lookup tables.
- `IntIdModel` — `int` autoincrement PK only. High-throughput tables
  where UUID string PK fragments the B-tree.
- `TimestampedModel(IdModel)` — `str` PK + `created_at`/`updated_at`
  (the legacy `BaseModel` shape).
- `TimestampedIntModel(IntIdModel)` — `int` PK + timestamps.

#### New query / write API

- **`save_batch(items)`** is now always atomic `executemany` (fail-fast).
- **`save_each(items)`** is the new per-item-loop variant that logs and
  skips rotten items. The old `save_batch(items, skip_errors=True)`
  forwards here with a `DeprecationWarning`.
- **`update_many(values, **filters)`** — bulk update (requires at least
  one filter; auto-stamps `updated_at` when the schema has it).
- **`find_columns(columns, **filters)`** — projection; returns
  `List[dict]` instead of `List[SchemaType]`.
- **`aggregate(...)`** — `GROUP BY` with `count` / `count_distinct` /
  `sum` / `avg` / `min` / `max`, `HAVING` (full operator suite), and
  alias-aware `order_by` / `limit`.
- **`stream(**filters, batch_size=N)`** — `AsyncIterator[SchemaType]`
  for large result sets; uses SQLA's `yield_per` cursor streaming.
- **`max_retries` kwarg** on every write method (`save`, `save_batch`,
  `save_each`, `delete`, `delete_many`, `update_fields`, `update_many`).
- **Filter operators added:** `is_null`, `not_null`, `not_in`, `between`.
- **`strict_schema=True`** constructor flag — promote schema-drift
  warnings (type mismatch, NOT NULL violated by retrofit, orphan
  columns) into `RuntimeError`.

#### File-based migrations (tier 2)

`AsyncDB` automatically probes `<db_path>.parent / "migrations"` for
scripts named `NNN_description.py` exporting `version`, `description`,
and `async def upgrade(conn)`. Pending migrations apply inside the
schema-init transaction (atomic) and stamp `PRAGMA user_version`.
Forward-only by design; no `downgrade()` support.

- `discover_migrations(path)` — pre-open introspection (no DB connection).
- `db.list_migrations()` — applied/pending status against the live DB.

#### Other correctness improvements

- **UTC everywhere.** `created_at` / `updated_at` use a public
  `utcnow()` clock returning timezone-aware UTC datetimes. The custom
  `DateTime` decorator stores ISO-with-offset strings and reads them
  back as tz-aware (works around SQLA's SQLite stock `DateTime(timezone=True)`
  losing the offset on read).
- **Transactional DDL.** `isolation_level=None` + explicit `BEGIN`
  emission ensures `CREATE TABLE` / `ALTER TABLE` issued inside a
  transaction roll back on failure. Previously DDL implicit-committed
  before the SQLA transaction could wrap it.
- **`save(skip_errors=True)` no longer swallows programming errors.**
  Only `sa_exc.SQLAlchemyError` / `sqlite3.Error` are caught and turned
  into a `False` return; `TypeError`/`ValueError`/etc. from caller bugs
  propagate as before.
- **Retry backoff has jitter** (`×0.5..×1.5`) so concurrent retries
  desynchronise on transient BUSY.
- **`ResourceWarning` on undisposed engine** — if you drop an AsyncDB
  without `await db.close()`, GC fires a warning instead of silently
  leaking fds until process exit. The aiosqlite worker thread is
  daemon-marked, so the process still exits cleanly.
- **Cross-loop reuse preserved.** The same AsyncDB instance survives
  multiple `asyncio.run()` calls; locks and engines are keyed per loop.
- **Schema-drift detection.** Logs warnings (or raises with
  `strict_schema=True`) for type mismatches, retrofitted columns that
  can't enforce NOT NULL, and orphan columns. Type-equivalence map
  prevents false positives for `BOOLEAN ↔ INTEGER`, `DATETIME ↔ TEXT`,
  `VARCHAR ↔ TEXT`.

### Breaking changes (vs 0.1.x)

- `save_batch(skip_errors=True/False)` is **deprecated** (still works,
  emits `DeprecationWarning`). Migrate to `save_batch(items)` (fail-fast)
  or `save_each(items)` (best-effort).
- `transaction()` now yields a SQLA `AsyncConnection` instead of an
  `aiosqlite.Connection`. Raw SQL needs `text(...)` wrapping;
  `result.fetchone()` is sync (the I/O happened during `execute`).
- Datetime columns declared SQL type changed from `TIMESTAMP` to `TEXT`
  (custom decorator). SQLite is dynamically typed; this changes the
  `PRAGMA table_info` declared name only — affinity and behavior are
  equivalent. Drift detection treats them as interchangeable.
- Decimal columns declared SQL type changed from `NUMERIC` to `TEXT`
  (custom decorator). Same caveat as above; values now round-trip
  losslessly instead of going through `float`.

### Test suite

- Migrated from a custom `asyncio.run()`-per-file runner to pytest +
  pytest-asyncio (`asyncio_mode = "auto"`, function-scoped loops).
- 164 tests pass with 91% coverage on `src/esuls/db_cli.py`.
- New regression suites: `test_db_sqla.py` (TypeDecorators, PRAGMAs,
  read pool, BaseModel variants, all new API surface), `test_db_migrations.py`
  (discovery + apply + rollback).

### Dependencies

- Added: `sqlalchemy[asyncio]>=2.0.36`.
- Dev extras: `pytest>=8.3`, `pytest-asyncio>=0.24`, `pytest-cov>=5.0`.
- Kept: `aiosqlite==0.22.1` (used as SQLA's async SQLite driver).
