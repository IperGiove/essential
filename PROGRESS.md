# PROGRESS

Open items only, at most 60 lines. Rewrite, never prepend; a closed item is deleted (git log keeps it).

## In progress
- request_cli, step 3 (branch `refactor-request`): the five fixes 72a00dc..f2feff2 are in independent review.

## Waiting
- db_cli is worked on in another session, on branch `writer-per-loop`: do not touch it here. When the two meet, the mypy
  override `"esuls.request_cli"` in its pyproject.toml must become `"esuls.request_cli.*"`.

## Next steps
- `docs/requests.md`: how request_cli works now, with "Upgrading" from 0.32; examples run by a test; the README keeps a
  short example and the link; `Changelog` among the project URLs in pyproject.toml.
- `Client`, beside the present functions, which use it inside: cookies, connections and browser belong to it; it returns
  every answer, 404 included, and raises only when there is none.
- Audit of `request_cli/`, `download_icon.py` and the HTTP part of `probe/`: bugs, speed (measured), Python quality
  (stricter ruff and pyright, then kept in CI).
- Known and not fixed: `Retry-After` ignored; charset of the HTML meta tag ignored; no `proxy` in the cffi and Playwright
  clients; `--no-sandbox` always on; `download_icon` downloads up to 100 MB before its 10 MB limit;
  `json_response_check` raises TypeError on a bare number; httpx drops the caller's `cookies=` after a redirect.
- Release: a release candidate tried on `profilazione` first (6 POST calls to check), `avascan` last (40).

## Open decisions
- Version number of the release: 0.33 may go to the db_cli work first.
