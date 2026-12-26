"""
Every python example of docs/requests.md runs, against a local server that plays
api.example.com and the proxy. The examples assert what they say they get.
"""
import asyncio
import json
import re
import threading
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from esuls.request_cli import _retry
from esuls.tests._server import Server

GUIDE = Path(__file__).parents[3] / "docs" / "requests.md"
BLOCK = re.compile(r"^```python\n(.*?)^```$", re.MULTILINE | re.DOTALL)
TEXT = GUIDE.read_text()
EXAMPLES = [
    pytest.param(match[1], id=f"line{TEXT.count(chr(10), 0, match.start()) + 1}")
    for match in BLOCK.finditer(TEXT)
]

PAGE = b"""<html><body><p id="app"></p><script>
document.getElementById("app").textContent = ["Rendered", "by", "JavaScript"].join(" ")
</script></body></html>"""


def api():
    """What the examples expect of api.example.com. Any other path is a 404."""
    asked = set()

    def reply(request):
        url = urlsplit(request.target)  # the whole URL when asked as a proxy
        path = url.path
        if path == "/flaky" and path not in asked:
            asked.add(path)
            return 503, [], b""
        if path == "/flaky":
            return 200, [], b"{}"
        if re.fullmatch(r"/users/\d+", path):
            return 200, [], b'{"name": "Alice"}'
        if path == "/login" and request.method == "POST":
            return 200, ["Set-Cookie: session=alice; Path=/"], b"{}"
        if path == "/account" and "session=alice" in request.headers.get("cookie", ""):
            return 200, [], b'{"user": "alice"}'
        if path == "/account":
            return 401, [], b""
        if path == "/search":
            return 200, [], json.dumps({"results": ["shoes"]}).encode()
        if path == "/echo":
            assert "q" in parse_qs(url.query, keep_blank_values=True)
            return 200, [], url.query.encode()
        if path == "/app":
            return 200, ["Content-Type: text/html"], PAGE
        return 404, [], b""

    return reply


@pytest.fixture
def site():
    """The URL of the server. It has a thread of its own: the examples call
    `asyncio.run`."""
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    server = Server(reply=api())
    url = asyncio.run_coroutine_threadsafe(server.listen(), loop).result(5)
    yield url.rstrip("/")
    loop.call_soon_threadsafe(server.close)
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)


def chromium_is_installed() -> bool:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        return Path(playwright.chromium.executable_path).exists()


def test_the_guide_has_examples():
    assert len(EXAMPLES) == TEXT.count("```python") > 0


@pytest.mark.parametrize("example", EXAMPLES)
def test_example(example, site, monkeypatch):
    if "playwright" in example and not chromium_is_installed():
        pytest.skip("run `playwright install chromium`")
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setattr(_retry, "_apply_jitter", lambda delay, jitter: 0)  # no waits

    code = example.replace("https://api.example.com", site)
    code = code.replace("http://proxy.example.com:8080", site)
    here = (site, "http://127.0.0.1:1/")  # nobody listens on port 1
    outside = [u for u in re.findall(r"https?://[^\"'\s]+", code) if not u.startswith(here)]
    assert not outside, "an example must not use the network"
    exec(compile(code, str(GUIDE), "exec"), {"__name__": "__main__"})
