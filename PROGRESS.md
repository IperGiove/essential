# PROGRESS

Open items only, at most 60 lines. Rewrite, never prepend; a closed item is deleted (git log keeps it).

## In progress
- Three defects of 0.34.0, known when it was released, all with proxies; first work after it, each with a test:
  - `close_shared_client` and `close_domain_client` do not reach a client retired after a failed TLS handshake
    (`_when_tls_fails` in `_httpx.py`): its connections stay open until its last call ends;
  - `Client("cffi", proxy=)`: a space or an `@` in the password, not percent-encoded, passes the check, and the error
    of the first request prints the password;
  - `Client(proxy=)` refuses what would work: `[` or `]` in the password (httpx, cffi), `socks://` (playwright).
- db: files of esuls up to 0.28 refused instead of converted (~300 lines less in `_db/`), for the version after 0.34.1:
  written and tested in `.tmp/nofmt` of the owner's Fedora checkout, on 0.33.0; to move onto main, stress, review.
- Audit of `request_cli/`, `download_icon.py` and the HTTP part of `probe/`: bugs, speed (measured), Python quality
  (ruff and mypy, that CI runs on the database layer only). Candidates listed in `.audit/candidates-*.md` of the main
  checkout, none reproduced yet for icon and probe; the discovery on `request_cli/` is still to do.

## Next steps
- Audit, `request_cli/`: curl_cffi 0.17.1 keeps a cookie that the site deleted (lock has 0.13.0); redirects to a URL that
  cannot be requested are not treated alike in every client; `make_request` 3% and `AsyncRequest` 9% slower per call than
  before the owner; socks5 proxies with httpx (no `socksio` in the extras, a socket left open).
- Audit, `download_icon.py` (no tests today): downloads up to 100 MB before its 10 MB limit; a name with `../` from the
  URL; image checks on the event loop.
- Audit, `probe/`: no time limit for a whole response; checks one after another, each with new connections.
- Known and not fixed: `Retry-After` ignored; charset of the HTML meta tag ignored; `make_request_cffi` and
  `make_request_playwright` take no `proxy` (`Client` does); `--no-sandbox` always on; httpx drops the caller's
  `cookies=` after a redirect.
- db, known and not fixed: class A, then B, then A again on one table in a process: the last one does not see that a
  column of numbers is TEXT (False reads True). The fix tried checks the table again each time two classes alternate.
- db, found writing its guide and described there as it is, each to fix or to keep:
  - an `int` past 64 bits raises Python's OverflowError in `save_batch`, `update_many` and filters, StatementError in `save`;
  - `strict_schema=True`: a new field without a default passes at the first start and raises at the next one;
  - an index, `unique` or CHECK removed from the class stays in the table, not reported, by `strict_schema` neither;
  - `update_fields` overwrites an `updated_at` given to it, `update_many` keeps it; a `date` field is equal to no
    `datetime`; an Enum of floats is compared as text; `checkpoint("FULL")` in its own block waits 10 s;
  - a `save` joins the group that waits before a `save_batch` called earlier, and writes first: on the same row the
    older value stays (`_drain_writes` in `_db/writes.py`);
  - `"FULL"`: what `conn.commit()` saved in a block that then raises has no fsync until the next write
    (`_WriteBlock.__aexit__` in `_db/transactions.py`);
  - `transaction(read_only=True)` accepts `conn.commit()`, `conn.rollback()` and `COMMIT`, and then reads a newer file;
  - a new field on a table that is there: its `foreign_key` is not enforced, a `float` infinity is no default for the
    old rows (`_default_sql` in `_db/drift.py`);
  - `update_fields` with an expression waits for its own loop without a limit, without one 30 s;
  - a `date` in a `str` or an `int` field is saved by an adapter of `sqlite3` that Python has deprecated;
  - as a block ends, a `save` of another task that waits behind the running statement may still go in, with the block.
- db, a test that can fail on a busy computer: `test_exit_and_fork_do_not_keep_the_turn` (test_db_turns.py) takes the turn
  before the forked child has let go of it (seen once, in a full suite). Let it try again for a few seconds.
- At the release: the README links to the guides by tag (`blob/v<version>/docs/`), and test_db_guide.py fails if they and
  pyproject.toml differ. `v0.34.0` has no docs/db.md: that link works from the next tag.
- Guides for pdf and probe, each the next time that part is modified.
- Projects that move to 0.34: `profilazione` first (6 POST calls to check), `avascan` last (40). Both need anyio 4.16.0.

## Open decisions
- db: `save()` raising on an error by default, where it logs and returns False (the owner's programs change).
- db: only one task writing in a `transaction()`: do the owner's programs use `gather` or `create_task` in one?
