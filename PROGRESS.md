# PROGRESS

Open items only, at most 60 lines. Rewrite, never prepend; a closed item is deleted (git log keeps it).

## In progress
- 0.36.0 of `request_cli/`, branch `speed-request`: the pool was made again after its review, a second review is to do;
  `probe/` and `download_icon.py`, branch `audit/speed-probe-icon`: approved, to merge. Then the release.
- db: files of esuls up to 0.28 refused instead of converted (~300 lines less in `_db/`), for a version after 0.35.0:
  written and tested in `.tmp/nofmt` of the owner's Fedora checkout, on 0.33.0; to move onto main, stress, review.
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
- httpx clients: the idle connections of a domain that still has a call in progress are not closed over the 500 (only
  httpx's private pool could). 60 domains, 20 calls each and one of them long: over 1024 files, 0.34.1 stays at 709.
- Audit, `download_icon.py` (no tests today): downloads up to 100 MB before its 10 MB limit; a name with `../` from the
  URL; image checks on the event loop.
- Audit, `probe/`: no time limit for a whole response; checks one after another, each with new connections.
- Known and not fixed: charset of the HTML meta tag ignored; `make_request_cffi` and
  `make_request_playwright` take no `proxy` (`Client` does); `--no-sandbox` always on; httpx drops the caller's
  `cookies=` after a redirect; popups and some workers say `HeadlessChrome`, workers send no `Accept-Language`.
- `pdf/layout.py` reads the text with `pypdf._font`, private and gone from pypdf 6.20 on: `esuls[pdf]` stays before that
  one, without its later fixes, until the text is read in another way.
- db, first to fix: a `save` joins the group that waits before a `save_batch` called earlier, and writes first: on the
  same row the older value stays (`_drain_writes` in `_db/writes.py`). It changes the queue: stress after it.
- db, known and not fixed: class A, then B, then A again on one table in a process: the last one does not see that a
  column of numbers is TEXT (False reads True). The fix tried checks the table again each time two classes alternate.
- db, found writing its guide and described there as it is, each to fix or to keep:
  - an `int` past 64 bits raises Python's OverflowError in `save_batch`, `update_many` and filters, StatementError in `save`;
  - `strict_schema=True`: a new field without a default passes at the first start and raises at the next one;
  - an index, `unique` or CHECK removed from the class stays in the table, not reported, by `strict_schema` neither;
  - `update_fields` overwrites an `updated_at` given to it, `update_many` keeps it; a `date` field is equal to no
    `datetime`; an Enum of floats is compared as text; `checkpoint("FULL")` in its own block waits 10 s;
  - `"FULL"`: what `conn.commit()` saved in a block that then raises has no fsync until the next write
    (`_WriteBlock.__aexit__` in `_db/transactions.py`);
  - `transaction(read_only=True)` accepts `conn.commit()`, `conn.rollback()` and `COMMIT`, and then reads a newer file;
  - a new field on a table that is there: its `foreign_key` is not enforced, a `float` infinity is no default for the
    old rows (`_default_sql` in `_db/drift.py`);
  - `update_fields` with an expression waits for its own loop without a limit, without one 30 s;
  - a `date` in a `str` or an `int` field is saved by an adapter of `sqlite3` that Python has deprecated;
  - as a block ends, a `save` of another task that waits behind the running statement may still go in, with the block.
- Guides for pdf and probe, each the next time that part is modified.
- Projects that move to 0.34: `profilazione` first (6 POST calls to check), `avascan` last (40). Both need anyio 4.16.0.

## Open decisions
None.
