# This repo
`esuls`, a Python library on PyPI: async SQLite with dataclass schemas, HTTP clients,
PDF checks, a web probe, parallel helpers. The repo is called `essential`.

- Working method: the plugin `orchestrator` (IperGiove/iperskills), enabled in
  `.claude/settings.json`. This file holds only what is true here.
- "Core" is the database layer (`src/esuls/db_cli.py`, `src/esuls/_db/`) and
  `src/esuls/request_cli/`.
- Tests of one part: `uv run --all-extras --group dev pytest -q src/esuls/tests/<file>`.
  Full suite: `uv run --all-extras --group dev pytest -q`, about 3700 tests. To make it
  finish sooner, run it as parallel groups of test files, each with its own
  `--basetemp` (about 7 minutes in four groups), never fewer tests.
- Before a commit that touches the database layer, as in CI:
  `uv run --all-extras --group dev ruff check` and `uv run --all-extras --group dev mypy`.
- PROGRESS.md is on the branch being worked on, in that branch's worktree.

## Release
- The version is in `pyproject.toml` and `uv.lock`, the date in CHANGELOG.md, and the
  links to the guides in README.md name the tag: change them all in one commit,
  `chore(release): vX.Y.Z — <what>`.
- `git fetch` first: the owner publishes too, from elsewhere. `main` only moves forward to
  a commit whose CI is green on its branch; tag that commit `vX.Y.Z` and push both.
- PyPI: build the wheel and the sdist from that commit, `uvx twine upload` those two
  files, then install the version from PyPI in a clean environment and try it.
- To go back: a file on PyPI cannot be replaced. Publish a new version.

## Guides
- Each part has one guide in `docs/` that says how it works now: `db.md`, `requests.md`,
  `probe.md`. Reading it must be enough to use that part. pdf gets its own the next time
  it is modified.
- A change that a caller can notice also updates the guide's last section, "Upgrading":
  before, now, and what to write to get the old behaviour back.
- The examples in a guide are run by a test (`test_*_guide.py`), so they cannot go stale.
- README.md keeps a short example and a full GitHub link to the guide. CHANGELOG.md says
  what changed in each version and links to "Upgrading".
