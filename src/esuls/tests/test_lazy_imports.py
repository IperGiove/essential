"""Guard the lazy-facade / per-feature-extra contract introduced in 0.4.0.

The whole point of splitting the heavy transports (playwright/curl_cffi/…) into
optional extras is that `import esuls` — the DB/config path used by SSR apps —
stays light and the compiled (Nuitka) binary never bundles the ~170 MB scraping
stack. These tests fail loudly if a future edit reintroduces an eager import of
an optional dependency at the top of the package.

The core-import check runs in a SUBPROCESS so it observes a clean interpreter
with an empty sys.modules, not one already populated by the rest of the suite.
"""
import ast
import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import esuls


def _run(code: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        capture_output=True,
        text=True,
    )


def test_import_esuls_does_not_pull_the_heavy_stack():
    """`import esuls` must not eagerly import any optional transport, even when
    the extras ARE installed (as they are under `--all-extras` in CI)."""
    proc = _run(
        """
        import sys
        import esuls

        # eager core is present without touching any optional surface
        assert esuls.AsyncDB is not None
        assert esuls.run_parallel is not None

        leaked = [m for m in ("playwright", "curl_cffi", "pypdf", "pyhanko", "click")
                  if m in sys.modules]
        assert not leaked, f"import esuls eagerly pulled optional deps: {leaked}"
        print("OK")
        """
    )
    assert proc.returncode == 0, proc.stderr
    assert "OK" in proc.stdout


# What each public name is, and where it is defined, as in 0.34.1.
PUBLIC = {
    "str": "__version__",
    "function esuls.utils": "run_parallel load_config generate_example_files",
    "class esuls._db.asyncdb": "AsyncDB",
    "class esuls._db.models": "IdModel IntIdModel TimestampedIntModel TimestampedModel",
    "function esuls._db.migrations": "discover_migrations",
    "function esuls._db.common": "utcnow",
    "class esuls.request_cli._client": "Client",
    "class esuls.request_cli._httpx": "AsyncRequest",
    "class esuls.request_cli._response": "Response",
    "class esuls.request_cli._retry": "Retry",
    "class esuls.request_cli._errors":
        "RequestError NetworkError TotalTimeoutError BodyTooLargeError InvalidURLError ClientClosedError",
    "function esuls.request_cli._httpx": "make_request",
    "function esuls.request_cli._cffi": "make_request_cffi",
    "function esuls.request_cli._playwright": "make_request_playwright",
    "function esuls.download_icon": "download_icon",
    "set": "STANDARD_METADATA_KEYS",
    "class esuls.pdf.checker": "Finding PdfReport",
    "class esuls.pdf.signatures": "SignatureCheck",
    "function esuls.pdf.checker": "check_metadata_coherence check_pdf",
    "function esuls.pdf.inspect": "read_pdf_dynamic read_pdf_revisions read_pdf_summary",
    "function esuls.pdf.metadata":
        "edit_pdf_metadata find_non_standard_metadata read_pdf_metadata read_pdf_xmp remove_pdf_metadata "
        "replace_pdf_metadata update_pdf_metadata",
    "function esuls.pdf.signatures": "async_verify_pdf_signatures verify_pdf_signatures",
    "class esuls.probe._http": "ProbeOptions",
    "class esuls.probe.report": "ProbeFinding ProbeReport",
    **{f"function esuls.probe.{module}": name for module, name in {
        "auth": "check_auth", "cors": "check_cors", "dnscheck": "check_dns", "email": "check_email",
        "exposed": "check_exposed", "full": "run_full_probe", "headers": "check_headers",
        "methods": "check_methods", "paths": "check_paths", "ports": "check_ports",
        "ratelimit": "check_ratelimit", "tls": "check_tls"}.items()},
}
SUBMODULES = ["db_cli", "request_cli", "download_icon", "pdf", "probe"]


@pytest.mark.parametrize("before, after", [
    ("", ""), ("from esuls import *", ""),
    *[(f"import esuls.{module}", "") for module in SUBMODULES],
    ("", "import " + ", ".join(f"esuls.{module}" for module in SUBMODULES)),
], ids=["names", "star", *[f"after {module}" for module in SUBMODULES], "before the submodules"])
def test_what_every_public_name_is(before, after):
    """`download_icon` is the function, and the name of its module too."""
    proc = _run(f"""
import json, types
{before}
import esuls

def of(value):
    if isinstance(value, types.ModuleType):
        return "module " + value.__name__
    kind = "class" if isinstance(value, type) else type(value).__name__
    return f"{{kind}} {{value.__module__}}.{{value.__qualname__}}" if kind in ("class", "function") else kind

names = [*esuls.__all__, "db_cli"]
found = [{{name: of(getattr(esuls, name)) for name in order}} for order in (names, names[::-1])]
{after}
found.append({{name: of(globals().get(name) or getattr(esuls, name)) for name in names}})
print(json.dumps(found))
""")
    assert proc.returncode == 0, proc.stderr
    expected = {name: f"{what}.{name}" if " " in what else what for what, names in PUBLIC.items() for name in names.split()}
    expected |= {"BaseModel": "class esuls._db.models.TimestampedModel", "db_cli": "module esuls.db_cli"}
    if before == "import esuls.download_icon":  # the import of a module gives its name to it
        expected["download_icon"] = "module esuls.download_icon"
    for names in json.loads(proc.stdout):
        assert names == expected


def test_a_compiler_finds_the_database():
    """Nuitka puts in a program the modules that it sees in the `import`
    statements: without one, that program has no `AsyncDB`. It does not look under
    `if TYPE_CHECKING`, and cannot read an `import_module`."""
    tree = ast.parse(Path(esuls.__file__).read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and ast.unparse(node.test) == "TYPE_CHECKING":
            node.body = []
    imported = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
    imported |= {f"esuls.{node.module}" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.level}
    assert "esuls.db_cli" in imported


def test_the_database_after_the_package_is_imported_again():
    """A program that reloads can forget the package and not its modules."""
    proc = _run("""
        import sys, esuls
        first = esuls.AsyncDB
        del sys.modules["esuls"]
        import esuls
        try:
            print(esuls.AsyncDB is first)
        except RecursionError as e:
            print(type(e).__name__)
    """)
    assert proc.stdout.split() == ["True"], proc.stderr


def test_requests_do_not_import_the_database():
    """SQLAlchemy is more than half of the time to import both. It loads with the
    first name of the database, and `esuls.db_cli` is there as before."""
    proc = _run(
        """
        import sys
        from esuls import make_request
        assert "sqlalchemy" not in sys.modules
        import esuls
        assert esuls.db_cli.AsyncDB is esuls.AsyncDB
        assert "sqlalchemy" in sys.modules
        print("OK")
        """
    )
    assert "OK" in proc.stdout, proc.stderr


def test_a_core_dependency_that_is_missing_is_named():
    """It is not of an extra: there is none to suggest."""
    proc = _run(
        """
        import sys
        sys.modules["sqlalchemy"] = None
        import esuls
        try:
            esuls.AsyncDB
        except ModuleNotFoundError as e:
            assert "sqlalchemy" in str(e) and "pip install" not in str(e), e
            print("OK")
        """
    )
    assert "OK" in proc.stdout, proc.stderr


def test_pdf_package_does_not_import_pyhanko():
    """`esuls.pdf` must work with only the `pdf` extra: pyHanko (`pdf-sign`)
    loads on the first signature validation, not on import."""
    proc = _run(
        """
        import sys
        import esuls.pdf
        assert esuls.pdf.verify_pdf_signatures is not None
        leaked = [m for m in sys.modules if m.split(".")[0] in ("pyhanko", "pyhanko_certvalidator")]
        assert not leaked, f"import esuls.pdf eagerly pulled pyHanko: {leaked[:3]}"
        print("OK")
        """
    )
    assert proc.returncode == 0, proc.stderr
    assert "OK" in proc.stdout


def test_core_symbols_are_importable_from_the_top_level():
    # Eager core (db_cli + utils) — no optional dependency required.
    from esuls import (  # noqa: F401
        AsyncDB, BaseModel, IntIdModel, TimestampedModel,
        discover_migrations, generate_example_files, load_config,
        run_parallel, utcnow,
    )


def test_lazy_symbols_resolve_when_their_extra_is_installed():
    # Under `--all-extras` every optional dep is present, so accessing a lazy
    # symbol must transparently resolve through __getattr__.
    assert esuls.make_request is not None            # http
    assert esuls.make_request_playwright is not None  # scraping
    assert esuls.read_pdf_metadata is not None        # pdf
    assert esuls.download_icon is not None            # icons


def test_the_http_extra_installs_sniffio():
    """We do not use it: httpcore tries to import it four times in each request,
    and if it is not there each of them searches the whole sys.path, a quarter of
    the time of a call. anyio does not bring it any more."""
    import sniffio  # noqa: F401


def test_lazy_access_caches_on_the_module():
    # First access goes through __getattr__ and writes the value into globals();
    # the attribute must then exist as a plain module global.
    _ = esuls.make_request
    assert "make_request" in vars(esuls)


def test_unknown_attribute_raises_attribute_error():
    try:
        esuls.does_not_exist  # noqa: B018
    except AttributeError:
        pass
    else:
        raise AssertionError("expected AttributeError for an unknown attribute")


def test_public_api_is_advertised_in_dir():
    listing = dir(esuls)
    for name in ("AsyncDB", "make_request", "read_pdf_metadata", "download_icon"):
        assert name in listing
