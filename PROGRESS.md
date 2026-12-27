# PROGRESS

Open items only, at most 60 lines. Rewrite, never prepend; a closed item is deleted (git log keeps it).

## In progress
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
- Audit, `download_icon.py` (no tests today): downloads up to 100 MB before its 10 MB limit; a name with `../` from the
  URL; image checks on the event loop.
- Audit, `probe/`: no time limit for a whole response; checks one after another, each with new connections.
- Known and not fixed: `Retry-After` ignored; charset of the HTML meta tag ignored; `make_request_cffi` and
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
- db, found in the reviews of 0.36.0, already so in 0.35.0: `text(…).columns(v=db.col("v").type)` for the JSON columns of
  two classes shares one compiled statement, and the second reads with the types of the first.
- Tests: with pytest 9.2.0, pytest-asyncio 1.5.0 and loguru 0.8.0 `test_db_after_0350.py` and `test_db_claims.py` break in
  their helpers (`_Everywhere`); with the locked versions they pass. To look at before the lock is updated.
  And run the suite with SQLAlchemy 2.1 too: only there does it see a LIKE on a column that is not text (the lock: 2.0.49).
- Guides for pdf and probe, each the next time that part is modified.
- Projects that move to 0.34: `profilazione` first (6 POST calls to check), `avascan` last (40). Both need anyio 4.16.0.

## Open decisions
None.
