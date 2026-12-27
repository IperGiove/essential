"""Guard the lazy-facade / per-feature-extra contract introduced in 0.4.0.

The whole point of splitting the heavy transports (playwright/curl_cffi/…) into
optional extras is that `import esuls` — the DB/config path used by SSR apps —
stays light and the compiled (Nuitka) binary never bundles the ~170 MB scraping
stack. These tests fail loudly if a future edit reintroduces an eager import of
an optional dependency at the top of the package.

The core-import check runs in a SUBPROCESS so it observes a clean interpreter
with an empty sys.modules, not one already populated by the rest of the suite.
"""
import subprocess
import sys
import textwrap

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
