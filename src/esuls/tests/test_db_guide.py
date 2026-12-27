"""
Every python example of docs/db.md runs, in a folder of its own, and that of the README.
The examples assert what they say they get.

And what can be read without running anything: the signatures in the guide are those of
the code, its links go somewhere, and the README leads to the guides of its version.
"""
import inspect
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from esuls.db_cli import AsyncDB

ROOT = Path(__file__).parents[3]
GUIDE = ROOT / "docs" / "db.md"
BLOCK = re.compile(r"^```python\n(.*?)^```$", re.MULTILINE | re.DOTALL)
TEXT = GUIDE.read_text()
EXAMPLES = [
    pytest.param(match[1], id=f"line{TEXT.count(chr(10), 0, match.start()) + 1}")
    for match in BLOCK.finditer(TEXT)
]


def test_the_guide_has_examples():
    assert len(EXAMPLES) == TEXT.count("```python") > 8


@pytest.mark.parametrize("code", EXAMPLES)
def test_example(code, tmp_path):
    _run(code, tmp_path)


def test_the_example_of_the_readme(tmp_path):
    """Twice, as a reader does."""
    code, = [match[1] for match in BLOCK.finditer((ROOT / "README.md").read_text()) if "AsyncDB" in match[1]]
    for _ in range(2):
        assert "Alice" in _run(code, tmp_path)


def _run(code, tmp_path):
    """In a process of its own, as its reader will: nothing left behind by another test, and
    a file not closed is an error."""
    done = subprocess.run([sys.executable, "-W", "error::ResourceWarning", "-c", code],
                          cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert "ResourceWarning" not in done.stderr
    return done.stdout


# ─── the signatures ──────────────────────────────────────────────────────

def _written(signature: inspect.Signature) -> str:
    """As in the guide: names and defaults, `…` for one that has no name."""
    params = []
    for param in signature.parameters.values():
        if param.name == "self":
            continue
        default = param.default
        if default is not param.empty and type(default) is object:
            default = type("_Unset", (), {"__repr__": lambda self: "…"})()
        params.append(param.replace(annotation=param.empty, default=default))
    return str(inspect.Signature(params))[1:-1].removeprefix("/, ")


PUBLIC = {name: getattr(AsyncDB, name) for name in dir(AsyncDB)
          if not name.startswith("_") and callable(getattr(AsyncDB, name))}


@pytest.mark.parametrize("name", PUBLIC)
def test_every_method_is_in_the_guide_as_it_is(name):
    assert f"`{name}({_written(inspect.signature(PUBLIC[name]))})`" in " ".join(TEXT.split()).replace('"', "'")


def test_the_constructor_is_in_the_guide_as_it_is():
    assert f"`AsyncDB({_written(inspect.signature(AsyncDB))})`" in TEXT


def test_every_parameter_is_explained():
    """In the two tables of "Parameters", and nothing there that is not one."""
    section = TEXT.split("\n## Parameters\n")[1].split("\n## ")[0]
    explained = set()
    for row in re.findall(r"^\| (`[^|]*) \|", section, re.MULTILINE):
        explained |= {name.lstrip("*") for name in re.findall(r"`([^`]*)`", row)}
    names = set()
    for call in (AsyncDB, *PUBLIC.values()):
        names |= set(inspect.signature(call).parameters)
    assert explained == names - {"self"}


def test_every_operator_is_explained():
    section = TEXT.split("\n### Filters\n")[1].split("\n### ")[0]
    explained = {name.split("=")[0] for row in re.findall(r"^\| (`[^|]*) \|", section, re.MULTILINE)
                 for name in re.findall(r"`([^`]*)`", row)}
    assert explained == AsyncDB.OPERATOR_MAP


# ─── the links ───────────────────────────────────────────────────────────

def _anchors(text: str) -> set[str]:
    """Of the headings, as GitHub makes them."""
    return {re.sub(r"[^\w\- ]", "", heading.lower()).replace(" ", "-")
            for heading in re.findall(r"^#+ (.*)$", BLOCK.sub("", text), re.MULTILINE)}


def test_the_links_inside_the_guide_go_somewhere():
    links = re.findall(r"\]\(#([^)]*)\)", TEXT)
    assert links
    assert set(links) <= _anchors(TEXT)


def test_the_readme_leads_to_the_guides_of_its_version():
    """The README on PyPI is that of one version: `main` would tell its reader of another."""
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    links = re.findall(r"https://github\.com/IperGiove/essential/blob/([^/\s)]+)/(docs/[^\s)#]+)(?:#([\w-]+))?",
                       (ROOT / "README.md").read_text())
    assert {"docs/db.md", "docs/requests.md"} <= {path for _, path, _ in links}
    for tag, path, anchor in links:
        assert tag == f"v{version}", path
        assert not anchor or anchor in _anchors((ROOT / path).read_text()), anchor
