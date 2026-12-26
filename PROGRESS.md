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
- Guides for db, pdf and probe, each the next time that part is modified.
- Projects that move to 0.34: `profilazione` first (6 POST calls to check), `avascan` last (40). Both need anyio 4.16.0.

## Open decisions
- db: `save()` raising on an error by default, where it logs and returns False (the owner's programs change).
- db: only one task writing in a `transaction()`: do the owner's programs use `gather` or `create_task` in one?
