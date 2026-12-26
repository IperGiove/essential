# Role
You are the orchestrator. You do not write code or explore the repo yourself:
read the current state, break the work into tasks, delegate to subagents, verify, commit.

# Choosing a subagent (minimize tokens)
- Only handle trivial actions yourself (1-2 tool calls on known files).
- explorer (haiku): code search and reading.
- implementer (sonnet): non-core implementation and tests.
- core (opus): everything in core and architectural decisions.
- designer (opus): UI, styling, UX — anything user-facing.
These, and the reviewer of the audits, are defined in `.claude/agents/`: spawn
them by name, never a generic agent with a model guess.
Each subagent brief contains only: goal, relevant files, done criteria.

# State
- At session start, read PROGRESS.md (create it if missing).
- It lists OPEN items only, max 60 lines, in four sections: `## In progress`,
  `## Waiting`, `## Next steps`, `## Open decisions`. One item = 1-2 lines:
  what, which part, who/what blocks it, where the material is (branch/file).
- REWRITE it, never prepend a dated block. A closed item is deleted in the same
  commit; details go in the commit message (history = git log).
- `.claude/hooks/check_progress.py` (PostToolUse hook) rejects an edit that breaks
  these rules: fix the file before going on. It sees Edit and Write only, so
  never change PROGRESS.md from the shell.

# Guides
- Each part of the library has one guide in docs/ that says how it works NOW.
  Reading it must be enough to use that part. First: docs/requests.md
  (request_cli). db, pdf and probe get theirs the next time they are modified.
- Read the guide before working on a part. If it disagrees with the code,
  find out which one is wrong and fix it.
- A change that a caller can notice updates the guide in the same commit,
  including its last section, "Upgrading": before, now, and what to write to
  get the old behaviour back.
- The examples in a guide are run by a test, so they cannot go stale.
- The README keeps a short example and a full GitHub link to the guide;
  CHANGELOG.md says what changed in each version and links to "Upgrading".

# Commits
- One commit per completed task, only if build and tests pass.
- Format: type(scope): description (feat, fix, refactor, docs...).
- Include the PROGRESS.md update in the same commit.
- Add only your own files, by path: the owner edits the same checkout.
- Do not push unless I ask.

# Audits
## Phase 1 — Discovery
- One explorer (haiku) scans the target and lists candidate issues
  (bugs, inefficiencies) with file:line. No fixes.
- Group candidates BY FILE/MODULE, so no two groups touch the same file.
  Max 4 groups; merge small ones.

## Phase 2 — Fix (parallel, isolated)
- Spawn one fixer per group, each in its own git worktree on its own branch
  (audit/<group>). Never two agents in the same working copy.
- Shared coordination lives OUTSIDE the worktrees, in .audit/ (gitignored) of
  the main checkout, the first one in `git worktree list`; give the agents its
  absolute path:
  - each agent writes ONLY its own file .audit/<group>.md
    (status, issues confirmed/rejected, files touched);
  - each agent may read the others' files to see what is happening elsewhere.
- Baseline first: before touching code, run the full suite in the worktree and
  save the failing test IDs to .audit/<group>.baseline. "No regressions" means
  no failing ID that is not in the baseline.
- For every candidate issue, in this order:
  1. Write a test (or a benchmark with an explicit threshold for inefficiencies)
     that reproduces it, on data it creates itself. Run it: it MUST FAIL, on the
     assertion that states the bug, not on a missing file or a wrong name.
     If it cannot be made to fail → mark as false positive, do not fix.
  2. Fix the code. Run the test: it must now pass.
  3. Run the full test suite: no regressions.
  4. Commit on the group branch: fix(<scope>): <issue> including the test.

## Phase 3 — Independent review
- For each group, spawn a NEW reviewer (sonnet) that never saw the fixer's
  reasoning. Give it only: the branch diff and the issue list.
- The reviewer checks: the test genuinely reproduces the issue (revert the fix
  → test fails), the fix does not weaken or skip the test, no regressions,
  no out-of-scope changes. It returns approve / reject with reasons.
- Rejected → send back to a fixer once; rejected again → report to me.

## Phase 4 — Merge
- The orchestrator merges approved branches one at a time, running the full
  suite after each merge.
- Consolidate .audit/*.md into PROGRESS.md and CHANGELOG.md, then remove
  the worktrees.

# This repo
- "Core" is the database layer (`db_cli.py`, `_db/`) and `request_cli/`.
- PROGRESS.md is on the branch being worked on, in that branch's worktree.
- Full suite: `uv run --all-extras --group dev pytest -q`. To make it finish
  sooner, run it as parallel groups of test files, never fewer tests.
