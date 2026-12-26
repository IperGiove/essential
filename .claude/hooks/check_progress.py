#!/usr/bin/env python3
"""PostToolUse hook: keep PROGRESS.md a short list of OPEN items.

Reads the hook payload on stdin; acts only on the PROGRESS.md at the root of a checkout or worktree.
Exit 2 + stderr = the message goes back to Claude, which must fix the file before going on.
Rules (CLAUDE.md «State»): at most MAX_LINES lines, only the four sections below, no dated headings.
"""
import json
import re
import sys
from pathlib import Path

MAX_LINES = 60
SECTIONS = ("In progress", "Waiting", "Next steps", "Open decisions")


def problems(text: str) -> list[str]:
    lines = text.splitlines()
    found = []
    if len(lines) > MAX_LINES:
        found.append(f"{len(lines)} lines, the limit is {MAX_LINES}: delete closed items "
                     "(git log keeps them) and shorten the rest to 1-2 lines each.")
    for n, line in enumerate(lines, 1):
        if not line.startswith("#"):
            continue
        if line.startswith("# ") and line.strip() == "# PROGRESS":
            continue
        title = line.lstrip("#").strip()
        if not line.startswith("## ") or title not in SECTIONS:
            dated = " (no dated headings: the date goes inside the item)" if re.search(r"\d{1,2}/\d{1,2}", title) else ""
            found.append(f"line {n} «{line.strip()}»: only '# PROGRESS' and the sections "
                         f"{', '.join('## ' + s for s in SECTIONS)} are allowed{dated}.")
    return found


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return 0
    path = (payload.get("tool_input") or {}).get("file_path") or \
        (payload.get("tool_response") or {}).get("filePath") or ""
    target = Path(path)
    # .git is a directory in a checkout, a file in a worktree.
    if target.name != "PROGRESS.md" or not target.is_file() or not (target.parent / ".git").exists():
        return 0
    found = problems(target.read_text(encoding="utf-8"))
    if not found:
        return 0
    print("PROGRESS.md breaks its rules (CLAUDE.md «State») — rewrite it now:\n- " + "\n- ".join(found),
          file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
