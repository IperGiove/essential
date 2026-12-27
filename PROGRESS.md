# PROGRESS

Open items only, at most 60 lines. Rewrite, never prepend; a closed item is deleted (git log keeps it).

## In progress
- 0.35.0 of `request_cli/`, branch `speed-request`: after the pool, still to do the body, the import, the JSON, the
  `User-Agent`, the waits between attempts and 300 domains. Patches in `.audit/patches/` of the main checkout.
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
  20 places is lost until the client is closed; as an HTTP/2 one begins, the others on it get a raw `ValueError`.
- Audit, `download_icon.py` (no tests today): downloads up to 100 MB before its 10 MB limit; a name with `../` from the
  URL; image checks on the event loop.
- Audit, `probe/`: no time limit for a whole response; checks one after another, each with new connections.
- Known and not fixed: `Retry-After` ignored; charset of the HTML meta tag ignored; `make_request_cffi` and
  `make_request_playwright` take no `proxy` (`Client` does); `--no-sandbox` always on; httpx drops the caller's
  `cookies=` after a redirect; popups and some workers say `HeadlessChrome`, workers send no `Accept-Language`.
- `pdf/layout.py` reads the text with `pypdf._font`, private and gone from pypdf 6.20 on: `esuls[pdf]` stays before that
  one, without its later fixes, until the text is read in another way.
- Guides for db, pdf and probe, each the next time that part is modified.
- Projects that move to 0.34: `profilazione` first (6 POST calls to check), `avascan` last (40). Both need anyio 4.16.0.
