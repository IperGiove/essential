"""
What a site sees of the Chromium of make_request_playwright: a real one opens
local pages; without it these tests are skipped.
"""
import json
from pathlib import Path

import pytest
import pytest_asyncio

from esuls.request_cli import make_request_playwright

# What the page finds, and what a worker does, written where the caller reads it.
PAGE = b"""<!doctype html><pre id=seen></pre><iframe src=/frame></iframe><script>
const brands = n => n.userAgentData.brands.map(b => `${b.brand} ${b.version}`).sort();
const frame = document.createElement("iframe");
frame.srcdoc = "<p>inside</p>";
frame.onload = () => {
  const worker = new Worker("/worker");
  worker.onmessage = async ({data}) => {
    const full = await navigator.userAgentData.getHighEntropyValues?.(["fullVersionList"]);
    document.getElementById("seen").textContent = JSON.stringify({
      userAgent: navigator.userAgent, webdriver: navigator.webdriver, brands: brands(navigator), worker: data,
      full: full?.fullVersionList.map(b => b.version), frame: frame.contentDocument.body.textContent});
  };
};
document.body.append(frame);
</script>"""
WORKER = b"""postMessage({userAgent: navigator.userAgent,
  brands: navigator.userAgentData.brands.map(b => `${b.brand} ${b.version}`).sort()})"""


@pytest_asyncio.fixture
async def chromium():
    """The version of the one installed, and the brands it gives by itself."""
    from playwright.async_api import async_playwright

    async with async_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).exists():
            pytest.skip("Chromium is not installed: playwright install chromium")
        browser = await playwright.chromium.launch()
        yield browser
        await browser.close()


async def test_every_page_opens(server, chromium):
    """Two in five failed with ERR_INVALID_ARGUMENT, for a header drawn at random."""
    server.body = b"<p>hello</p>"
    for _ in range(20):
        response = await make_request_playwright(server.url, max_attempt=1, wait_seconds=0)
        assert response is not None and "hello" in response.text


async def test_a_site_sees_one_browser_the_real_one(server, chromium):
    """In the headers of every request, also after a redirect, in the page and
    in its worker; and it is not told that there is no window."""
    def reply(request):
        kind = "text/javascript" if request.target == "/worker" else "text/html"
        body = {"/page": PAGE, "/worker": WORKER}.get(request.target, b"")
        return (302, ["Location: /page"], b"") if request.target == "/" else (200, [f"Content-Type: {kind}"], body)

    server.reply = reply
    major = chromium.version.partition(".")[0]
    page = await chromium.new_page()
    await page.goto(server.url + "frame")
    own = await page.evaluate("navigator.userAgentData.brands.map(b => `${b.brand} ${b.version}`)")
    server.requests.clear()

    response = await make_request_playwright(server.url, max_attempt=1)
    seen = json.loads(response.text.partition("<pre id=\"seen\">")[2].partition("</pre>")[0])

    # The full version in the user agent is only of one without a window.
    assert f" Chrome/{major}.0.0.0 " in seen["userAgent"] and seen["webdriver"] is False
    assert seen["brands"] == sorted(brand for brand in own if not brand.startswith("Headless"))
    assert seen["worker"] == {"userAgent": seen["userAgent"], "brands": seen["brands"]}
    assert chromium.version in seen["full"]
    assert seen["frame"] == "inside"
    assert {r.target for r in server.requests} >= {"/", "/page", "/frame", "/worker"}
    for request in server.requests:
        assert request.headers["user-agent"] == seen["userAgent"], request.target
        assert "Headless" not in request.headers.get("sec-ch-ua", ""), request.target
        assert request.headers["accept-language"] == "en-US,en;q=0.9"
        assert request.headers["accept-encoding"].startswith("gzip, deflate")
    assert "referer" not in server.requests[0].headers


@pytest.mark.parametrize("system", [
    {"LC_ALL": "it_IT.UTF-8"}, {"LANG": "it_IT.UTF-8", "LANGUAGE": "it:en"}], ids=["LC_ALL", "LANGUAGE"])
async def test_on_a_system_in_another_language(server, chromium, monkeypatch, system):
    """The workers and Intl, in the page too, spoke that of the system."""
    for name in ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG"):
        monkeypatch.delenv(name, raising=False)
    for name, value in system.items():
        monkeypatch.setenv(name, value)
    said = "`${navigator.language} ${Intl.DateTimeFormat().resolvedOptions().locale}`"
    page = f"""<p id=page></p><p id=worker></p><script>
document.getElementById("page").textContent = {said};
new Worker("/worker").onmessage = e => document.getElementById("worker").textContent = e.data;
</script>"""
    server.reply = lambda request: (
        (200, ["Content-Type: text/javascript"], f"postMessage({said})".encode()) if request.target == "/worker"
        else (200, ["Content-Type: text/html"], page.encode()))
    response = await make_request_playwright(server.url, max_attempt=1)
    assert '<p id="page">en-US en-US</p><p id="worker">en-US en-US</p>' in response.text


async def test_the_proxy_of_the_environment(server, chromium, monkeypatch):
    """Chromium itself reads it, when there is no desktop with its settings."""
    for name in ("XDG_CURRENT_DESKTOP", "DESKTOP_SESSION", "GNOME_DESKTOP_SESSION_ID", "KDE_FULL_SESSION",
                 "no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("http_proxy", server.url)
    assert await make_request_playwright("http://site.test/", max_attempt=1, wait_seconds=0) is not None
    assert server.requests[0].target == "http://site.test/"
