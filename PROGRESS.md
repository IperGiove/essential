# PROGRESS

Open items only, at most 60 lines. Rewrite, never prepend; a closed item is deleted (git log keeps it).

## In progress
- Requests on httpx2, branch `httpx2`: the library is moved; next its behaviour under load, with the load tests of the
  branch `speed-request` (a store, its own transport for httpx is not for merging). `rate_limit` comes from its branch.
- Audit of `request_cli/`, `download_icon.py` and the HTTP part of `probe/`: bugs, speed (measured), Python quality
  (ruff and mypy, that CI runs on the database layer only). Candidates listed in `.audit/candidates-*.md` of the main
  checkout, none reproduced yet for icon and probe; the discovery on `request_cli/` is still to do.

## Next steps
- Audit, `request_cli/`: redirects to a URL that cannot be requested are not treated alike in every client;
  `make_request` 3% and `AsyncRequest` 9% slower per call than before the owner; socks5 proxies with httpx (no `socksio`
  in the extras, a socket left open, httpcore's debug log shows the password); a proxy of the environment that is
  written wrong: the errors show its password.
- httpcore 1.0.9, https without a proxy and `http2=True`: of the calls that share a connection being made, one that is
  cancelled or out of time makes the pool forget it, and no closing closes it. httpx alone does it too; as in 0.34.0.
- httpcore 1.0.9, a call cancelled at one exact step: as its connection has been made or its answer has ended, one of the
  20 places is lost until the client is closed; as an HTTP/2 one begins, the others on it get a raw `ValueError`, or
  h2's `ProtocolError` if that connection is closing. 0.34.1 has both too.
- httpx connections made faster, on branch `speed-request`, not in 0.36.0: rejected twice, too many open files at 1024.
  Next try, in the main checkout: `.audit/patches/keepalive-10.diff`, a time limit on `making_room`, tests for sustained
  load and for many `Client` or `AsyncRequest` kept open (`.audit/pool-scripts`).
- Audit, `download_icon.py`: a name with `../` from the URL; image checks on the event loop.
- Audit, `probe/`: with an `X-Forwarded-For` of the user, `full` can give two checks the same address
  (`_xff_for_checks`); `headers` looks for the redirect to https on port 80, whatever port the URL names.
- tests: `_Everywhere` (`conftest.py`, database tests) does not work with pytest 9.2, kept out in `pyproject.toml`;
  `test_many_calls_that_end_together_share_the_check` failed once, a page not closed after 5 s: cause not found.
- docs/requests.md: `AsyncRequest` has the same endless wait with https and `http2=True` that `make_request` tells of.
- Known and not fixed: charset of the HTML meta tag ignored; `make_request_cffi` and
  `make_request_playwright` take no `proxy` (`Client` does); `--no-sandbox` always on; httpx drops the caller's
  `cookies=` after a redirect; popups and some workers say `HeadlessChrome`, workers send no `Accept-Language`.
- `pdf/layout.py` reads the text with `pypdf._font`, private and gone from pypdf 6.20 on: `esuls[pdf]` stays before that
  one, without its later fixes, until the text is read in another way.
- db, known and not fixed: the writes called while a table is made ready (first use) have no order, as docs/db.md says.
  To order them, open the file under `init_lock` too, and nobody goes past those who wait there (`_opened`).
- db, found writing its guide and described there as it is, each to fix or to keep:
  - an `int` past 64 bits raises Python's OverflowError in `save_batch`, `update_many` and filters, StatementError in `save`;
  - `strict_schema=True`: a new field without a default passes at the first start and raises at the next one;
  - `update_fields` overwrites an `updated_at` given to it, `update_many` keeps it; a `date` field is equal to no
    `datetime`; an Enum of floats is compared as text; `checkpoint("FULL")` in its own block waits 10 s;
  - a new field on a table that is there: its `foreign_key` is not enforced, a `float` infinity is no default for the
    old rows (`_default_sql` in `_db/drift.py`);
  - `update_fields` with an expression waits for its own loop without a limit, without one 30 s;
  - a `date` in a `str` or an `int` field is saved by an adapter of `sqlite3` that Python has deprecated;
  - a foreign key that only the COMMIT checks (`DEFERRED`) fails all the writes of its group: run them again one by one,
    in the same turn (`_run_group` and `_to_run_again` in `_db/writes.py`);
  - as a block ends, a `save` of another task that waits behind the running statement may still go in, with the block.
- db, found in the reviews of the database work for 0.37, already so in 0.36.0: `text(…).columns(v=db.col("v").type)` for
  the JSON columns of two classes shares one compiled statement, and the second reads with the types of the first.
- The guide for pdf, the next time that part is modified.
- Projects that move to 0.34 or later: `profilazione` first (6 POST calls to check), `avascan` last (40). Both need anyio 4.16.0.

## Open decisions
None.
