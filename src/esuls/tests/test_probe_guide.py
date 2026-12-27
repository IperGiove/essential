"""Every python example of docs/probe.md runs, against a local server with a few
weaknesses. The examples assert what they say they get."""
import re
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from esuls.tests.test_probe_e2e import Weak

GUIDE = Path(__file__).parents[3] / "docs" / "probe.md"
BLOCK = re.compile(r"^```python\n(.*?)^```$", re.MULTILINE | re.DOTALL)
TEXT = GUIDE.read_text()
EXAMPLES = [
    pytest.param(match[1], id=f"line{TEXT.count(chr(10), 0, match.start()) + 1}")
    for match in BLOCK.finditer(TEXT)
]


@pytest.fixture
def site():
    """The URL of the server. It has threads of its own: the examples call
    `asyncio.run`."""
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Weak)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def test_the_guide_has_examples():
    assert len(EXAMPLES) == TEXT.count("```python") > 0


@pytest.mark.parametrize("example", EXAMPLES)
def test_example(example, site, monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    code = example.replace("http://127.0.0.1:8000", site)
    here = (site, "http://127.0.0.1:1")  # nobody listens on port 1
    outside = [u for u in re.findall(r"https?://[^\"'\s]+", code) if not u.startswith(here)]
    assert not outside, "an example must not use the network"
    exec(compile(code, str(GUIDE), "exec"), {"__name__": "__main__"})
