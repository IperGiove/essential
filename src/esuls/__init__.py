"""
esuls - Utility library for async database operations, HTTP requests, and parallel execution.

The public API is a LAZY facade (PEP 562): only the async helpers and the config
loader are imported eagerly. The rest loads on first access: the DB layer, as
SQLAlchemy is more than half of the time that ``from esuls import make_request``
would take, and the OPTIONAL surfaces (HTTP/scraping via httpx2/curl_cffi/
playwright, PDF tooling, icon download). So ``from esuls import AsyncDB`` never
drags in the ~170 MB scraping stack, and a consumer installs only the features it
uses::

    pip install esuls              # core: DB + async utils
    pip install 'esuls[config]'    # + OmegaConf config loader
    pip install 'esuls[http]'      # + make_request (httpx2)
    pip install 'esuls[scraping]'  # + curl_cffi / playwright transports
    pip install 'esuls[pdf]'       # + PDF metadata/inspection + esuls-pdf CLI
    pip install 'esuls[pdf-sign]'  # + cryptographic PDF signature validation
    pip install 'esuls[icons]'     # + download_icon
    pip install 'esuls[probe]'     # + esuls-probe self-assessment web probe
    pip install 'esuls[all]'       # everything (the pre-0.4 default)

Accessing a feature whose extra isn't installed raises a clear ImportError that
names the extra to install.
"""
import sys
from importlib import import_module
from importlib.metadata import PackageNotFoundError, version as _pkg_version
from typing import TYPE_CHECKING

try:
    __version__ = _pkg_version("esuls")
except PackageNotFoundError:
    # Source checkout without an installed distribution (e.g. running from
    # a clone before `pip install -e .`). Keep imports working.
    __version__ = "0.0.0+unknown"

# ── eager core (stdlib only) ──────────────────────────────────────────────────
from .utils import run_parallel, load_config, generate_example_files

if TYPE_CHECKING:
    from .db_cli import (
        AsyncDB, BaseModel, IdModel, IntIdModel, TimestampedIntModel,
        TimestampedModel, discover_migrations, utcnow,
    )

# ── lazy surfaces: public name -> (submodule, extra that provides it) ─────────
# __getattr__ imports the submodule on first access; if its optional dependency
# is missing, the ModuleNotFoundError is rewritten to name the extra to install.
# Adding a feature = one row here + one extra in pyproject.toml.
_LAZY = {
    # Database: always installed. `db_cli` is the module itself.
    "AsyncDB":             ("db_cli", None),
    "BaseModel":           ("db_cli", None),
    "IdModel":             ("db_cli", None),
    "IntIdModel":          ("db_cli", None),
    "TimestampedIntModel": ("db_cli", None),
    "TimestampedModel":    ("db_cli", None),
    "discover_migrations": ("db_cli", None),
    "utcnow":              ("db_cli", None),
    "db_cli":              ("db_cli", None),
    # HTTP client (httpx2 transport)
    "AsyncRequest":            ("request_cli", "http"),
    "make_request":            ("request_cli", "http"),
    "Response":                ("request_cli", "http"),
    # Client(kind="cffi") and "playwright" need `scraping`, at the first request
    "Client":                  ("request_cli", "http"),
    "Retry":                   ("request_cli", "http"),
    "RequestError":            ("request_cli", "http"),
    "NetworkError":            ("request_cli", "http"),
    "TotalTimeoutError":       ("request_cli", "http"),
    "BodyTooLargeError":       ("request_cli", "http"),
    "InvalidURLError":         ("request_cli", "http"),
    "ClientClosedError":       ("request_cli", "http"),
    # Browser-grade scraping (curl_cffi / playwright — resolved at call time)
    "make_request_cffi":       ("request_cli", "scraping"),
    "make_request_playwright": ("request_cli", "scraping"),
    # Icon/avatar download + validation
    "download_icon":           ("download_icon", "icons"),
    # PDF metadata / inspection / legitimacy checking
    "Finding":                    ("pdf", "pdf"),
    "PdfReport":                  ("pdf", "pdf"),
    "STANDARD_METADATA_KEYS":     ("pdf", "pdf"),
    "check_metadata_coherence":   ("pdf", "pdf"),
    "check_pdf":                  ("pdf", "pdf"),
    "edit_pdf_metadata":          ("pdf", "pdf"),
    "find_non_standard_metadata": ("pdf", "pdf"),
    "read_pdf_dynamic":           ("pdf", "pdf"),
    "read_pdf_metadata":          ("pdf", "pdf"),
    "read_pdf_revisions":         ("pdf", "pdf"),
    "read_pdf_summary":           ("pdf", "pdf"),
    "read_pdf_xmp":               ("pdf", "pdf"),
    "remove_pdf_metadata":        ("pdf", "pdf"),
    "replace_pdf_metadata":       ("pdf", "pdf"),
    "update_pdf_metadata":        ("pdf", "pdf"),
    # PDF signature validation: the module imports pyHanko lazily, so the
    # symbol resolves with just `pdf`; calling it needs `pdf-sign`.
    "SignatureCheck":              ("pdf", "pdf"),
    "verify_pdf_signatures":       ("pdf", "pdf"),
    "async_verify_pdf_signatures": ("pdf", "pdf"),
    # Self-assessment web probe (esuls-probe)
    "ProbeOptions": ("probe", "probe"),
    "ProbeFinding": ("probe", "probe"),
    "ProbeReport": ("probe", "probe"),
    "check_paths": ("probe", "probe"),
    "check_exposed": ("probe", "probe"),
    "check_headers": ("probe", "probe"),
    "check_ratelimit": ("probe", "probe"),
    "check_cors": ("probe", "probe"),
    "run_full_probe": ("probe", "probe"),
    "check_ports": ("probe", "probe"),
    "check_dns": ("probe", "probe"),
    "check_methods": ("probe", "probe"),
    "check_auth": ("probe", "probe"),
    "check_tls": ("probe", "probe"),
    "check_email": ("probe", "probe"),
}


def _database():
    """Its module, by a statement that Nuitka sees: it puts in a program the
    modules it finds in those, and nobody names this one for it. Not by its name in
    the package: it is not there if this was imported again, and would come here."""
    import esuls.db_cli  # noqa: F401
    return sys.modules["esuls.db_cli"]


def __getattr__(name: str):
    """PEP 562 lazy loader for the database and the optional-feature surfaces."""
    try:
        module, extra = _LAZY[name]
    except KeyError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    try:
        mod = _database() if extra is None else import_module(f".{module}", __name__)
    except ModuleNotFoundError as e:
        if extra is None:
            raise
        # The submodule imports fine unless its optional dependency is absent —
        # turn the cryptic 'No module named X' into an actionable hint.
        raise ModuleNotFoundError(
            f"esuls.{name} requires the optional '{extra}' feature — install it "
            f"with `pip install 'esuls[{extra}]'`."
        ) from e
    value = mod if name == "db_cli" else getattr(mod, name)
    globals()[name] = value          # cache: subsequent access skips __getattr__
    return value


def __dir__():
    return sorted(__all__)


__all__ = [
    '__version__',
    # core — async + config
    'run_parallel', 'load_config', 'generate_example_files',
    # core — db
    'AsyncDB', 'BaseModel', 'IdModel', 'IntIdModel', 'TimestampedModel',
    'TimestampedIntModel', 'discover_migrations', 'utcnow',
    # http / scraping (lazy)
    'AsyncRequest', 'make_request', 'make_request_cffi', 'make_request_playwright', 'Response',
    'Client', 'Retry', 'RequestError', 'NetworkError', 'TotalTimeoutError', 'BodyTooLargeError',
    'InvalidURLError', 'ClientClosedError',
    # icons (lazy)
    'download_icon',
    # pdf (lazy)
    'read_pdf_metadata', 'read_pdf_xmp', 'read_pdf_summary', 'read_pdf_revisions',
    'read_pdf_dynamic', 'check_metadata_coherence', 'check_pdf', 'Finding', 'PdfReport',
    'find_non_standard_metadata', 'STANDARD_METADATA_KEYS', 'edit_pdf_metadata',
    'update_pdf_metadata', 'replace_pdf_metadata', 'remove_pdf_metadata',
    'SignatureCheck', 'verify_pdf_signatures', 'async_verify_pdf_signatures',
    # probe (lazy)
    'ProbeOptions', 'ProbeFinding', 'ProbeReport', 'check_paths', 'check_exposed', 'check_headers', 'check_ratelimit', 'check_cors', 'run_full_probe',
    'check_ports', 'check_dns', 'check_methods', 'check_auth', 'check_tls', 'check_email',
]
