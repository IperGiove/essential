"""The Playwright client, for pages rendered by JavaScript: `make_request_playwright`."""
from __future__ import annotations

from collections.abc import Coroutine
from typing import TYPE_CHECKING, Any, Optional
from urllib.parse import unquote
import asyncio
import os
import platform
from loguru import logger

from ._response import Response, _check_size, _missing
from ._retry import _DEFAULT_TOTAL_TIMEOUT, Retry, _or_none, _with_retry
from ._state import _Owner, _req_loop_state, _take_cookies
from ._url import _check_url, _split_proxy

if TYPE_CHECKING:
    from playwright.async_api import Browser, Page, Playwright, ProxySettings

_REDIRECT_STATUS_RANGE = range(300, 400)
# Seconds a browser, a page or a driver has to close: one that hangs never does.
_CLOSE_SECONDS = 5
# Seconds a browser has to show that it still answers.
_ANSWER_SECONDS = 5
# Pages of a site open at once, with a `rate_limit`: the browser has no limit.
_MAX_PAGES = 20
# How the errors that no new attempt can solve end, before the URL. ERR_ABORTED
# is not one: it is for "ftp://", but for a 204 and other things too.
_PERMANENT_REASONS = (
    "invalid URL", "net::ERR_TOO_MANY_REDIRECTS", "net::ERR_INVALID_REDIRECT",
    "net::ERR_UNSAFE_REDIRECT", "net::ERR_UNSAFE_PORT",
)


def _is_permanent(error: Exception) -> bool:
    """Playwright has one type for all that can happen to a page: only the text
    says what, "Page.goto: net::ERR_TOO_MANY_REDIRECTS at http://...".
    """
    return str(error).partition("\n")[0].partition(" at ")[0].endswith(_PERMANENT_REASONS)


def _proxy_settings(proxy: str) -> ProxySettings:
    """A proxy URL as Playwright wants it, with the user and the password apart."""
    server, user, password = _split_proxy(proxy)
    return {"server": server, "username": unquote(user), "password": unquote(password)}


class _Chromium:
    """The browser of an owner and the driver it runs on, from the launch to the
    closing.

    Whoever needs it waits for `ready`: the launch and then, each time an
    attempt hangs, a check. It is one task for all of them: there is one launch
    at a time, and a call that gives up leaves nothing behind.
    """

    def __init__(self, owner: _Owner) -> None:
        from playwright.async_api import async_playwright

        self.owner = owner
        self.browser: Optional[Browser] = None
        self.answered = 0.0  # when the last good check began
        # A task of its own, that a launch interrupted halfway does not cancel:
        # it would leave a process that nobody can stop.
        self.driver: asyncio.Task[Playwright] = asyncio.create_task(async_playwright().start())
        self.ready = asyncio.create_task(self._launch())

    async def _launch(self) -> None:
        try:
            # Bounded: a driver or a Chromium that hangs at the start would
            # keep every caller waiting.
            async with asyncio.timeout(60):
                await asyncio.wait([self.driver])
                self.browser = await self.driver.result().chromium.launch(
                    headless=True,
                    args=[
                        "--no-sandbox",
                        "--disable-dev-shm-usage",
                        # navigator.webdriver is false, as for a person.
                        "--disable-blink-features=AutomationControlled",
                    ],
                    # In English for Intl and the workers too, that take the language
                    # of the system: this one wins over LC_ALL and LANG.
                    env={**os.environ, "LANGUAGE": "en_US"},
                    proxy=_proxy_settings(self.owner.proxy) if self.owner.proxy else None,
                )
            if not self.browser.is_connected():
                raise ConnectionError("Chromium was dead when its launch ended")
        except Exception:
            self.discard()
            raise

    async def check(self) -> None:
        """Discard the browser if it does not open a page any more."""
        assert self.browser is not None
        began = asyncio.get_running_loop().time()
        try:
            async with asyncio.timeout(_ANSWER_SECONDS):
                page = await self.browser.new_page()
                await page.close()
        except Exception:
            logger.debug("playwright browser wedged, discarding it")
            self.discard()
        else:
            self.answered = began

    def discard(self) -> None:
        """Leave the place to another, that the next call launches, and close."""
        if self.owner.chromium is self:
            self.owner.chromium = None
            self.owner.in_background(self._close())

    async def _close(self) -> None:
        """The launch, if it is still going on, is interrupted: nobody wants it
        any more. Stopping the driver ends a browser that hangs too."""
        async def stop_driver() -> None:
            await (await self.driver).stop()

        self.ready.cancel()
        await asyncio.gather(self.ready, return_exceptions=True)
        if self.browser is not None:
            await _in_time(self.browser.close())
        await _in_time(stop_driver())


async def _in_time(closing: Coroutine) -> None:
    try:
        async with asyncio.timeout(_CLOSE_SECONDS):
            await closing
    except Exception as e:
        logger.debug(f"closing the browser failed (ignored): {e!r}")


async def _get_playwright_browser(owner: _Owner) -> Browser:
    """The Chromium of `owner`, launched if there is none, or if it has died
    (crash, OOM, OS kill). If the launch fails, it does for all who wait for it.
    """
    while True:
        if owner.chromium is None:
            owner.check_open()
            owner.chromium = _Chromium(owner)
        chromium, ready = owner.chromium, owner.chromium.ready
        # Even if it is done: an attempt that has just ended is about to ask for
        # a check, and this is the time it needs.
        await asyncio.wait([ready])
        if not ready.cancelled():
            ready.result()
        # If not, it was discarded, or another check has begun.
        if owner.chromium is chromium and chromium.ready.done():
            assert chromium.browser is not None
            if chromium.browser.is_connected():
                return chromium.browser
            logger.debug("Cached Playwright browser is disconnected; refreshing.")
            chromium.discard()


async def _keep_browser(owner: _Owner, browser: Browser) -> bool:
    """Whether the browser still opens a page. If not, it is discarded; unless
    another has already taken its place: a call that finds out late must not
    close that one.

    A script in an endless loop blocks the process of its own page and not the
    browser, where the pages of other callers go on. A browser that hangs is
    still a live process, and is_connected() keeps returning True.

    The calls that arrive meanwhile wait to know, instead of getting a browser
    that hangs.
    """
    asked = asyncio.get_running_loop().time()
    while (chromium := owner.chromium) is not None and chromium.browser is browser:
        if chromium.ready.done():
            if chromium.answered > asked:
                return True  # maybe to another call, that asked after this one
            chromium.ready = asyncio.create_task(chromium.check())
        await asyncio.wait([chromium.ready])
    return False


async def _end_page(owner: _Owner, browser: Browser, opening: asyncio.Task, ended: asyncio.Queue[bool]) -> None:
    """When an attempt has `ended`, close its page, without leaving to the
    others a browser that hangs.

    `ended` says whether the attempt hung. Then the browser is judged first, so
    that the next calls find a good one; otherwise only if the page does not
    close.
    """
    hung = await ended.get()
    if hung and not await _keep_browser(owner, browser):
        opening.cancel()  # its page, if any, goes with the browser
        return
    try:
        async with asyncio.timeout(_CLOSE_SECONDS):
            page = await opening
            await page.close()
        # Its driver has died: the close of Playwright 1.66 does not say it.
        if not page.is_closed():
            raise ConnectionError("the page is still open")
    except Exception as e:
        logger.debug(f"page.close() failed (ignored): {e!r}")
        if not hung:
            await _keep_browser(owner, browser)


def _identity(product: str, user_agent: str) -> dict[str, Any]:
    """Who a Chromium says it is when it has a window, from what one without says:
    "HeadlessChrome/161.0.8219.4", and the same in the user agent, where one with
    a window says "Chrome/161.0.0.0".

    The brands are those that Chromium gives, with the one it makes up from its
    version (GREASE), as "Not;A=Brand" 24 for 161.
    """
    version = product.partition("/")[2]
    major = int(version.partition(".")[0])
    signs = " (:-./);=?_"
    made_up = f"Not{signs[major % 11]}A{signs[(major + 1) % 11]}Brand"
    made_up_version = ("8", "99", "24")[major % 3]

    def brands(chromium: str, other: str) -> list[dict[str, str]]:
        both = [{"brand": "Chromium", "version": chromium}, {"brand": made_up, "version": other}]
        return both if major % 2 else both[::-1]

    system, machine = platform.system(), platform.machine().lower()
    return {
        "userAgent": user_agent.replace("HeadlessChrome", "Chrome").replace(version, f"{major}.0.0.0"),
        "acceptLanguage": "en-US,en",
        "userAgentMetadata": {
            "brands": brands(str(major), made_up_version),
            "fullVersionList": brands(version, f"{made_up_version}.0.0.0"),
            "platform": {"Darwin": "macOS"}.get(system, system),
            "platformVersion": "",
            "architecture": "arm" if machine in ("arm64", "aarch64") else "x86",
            "bitness": "64",
            "model": "",
            "mobile": False,
        },
    }


async def _hide_headless(page: Page) -> None:
    """Many sites refuse a "HeadlessChrome". Chromium itself is told what to say,
    and so the page and its frames say the same, in the headers too, also after a
    redirect. A script put into the page, or headers added to those of Chromium,
    contradict it somewhere.

    Nothing is promised of what is not the page or a frame of it, as a popup or a
    worker. The user agent of the context does not reach them all either, and
    takes the brands away from the workers.
    """
    chromium = await page.context.new_cdp_session(page)
    version = await chromium.send("Browser.getVersion")
    await chromium.send("Emulation.setUserAgentOverride", _identity(version["product"], version["userAgent"]))


async def _wait_network_idle(page, wait_seconds: float) -> None:
    """Wait for network activity to settle (more robust than a fixed sleep for
    SPAs). Bounded by `wait_seconds` so pages with endless background traffic
    don't hang forever."""
    if wait_seconds <= 0:
        return
    try:
        await page.wait_for_load_state("networkidle", timeout=int(wait_seconds * 1000))
    except Exception as wait_err:
        # Most likely a Playwright TimeoutError: page kept making requests
        # beyond wait_seconds. Proceed with whatever has rendered so far.
        logger.debug(f"networkidle wait expired, proceeding: {wait_err}")


async def _request_playwright(
    owner: _Owner,
    url: str,
    *,
    keep_cookies: bool,
    retry: Retry,
    method: str = "GET",
    timeout_request: float = 15,
    wait_seconds: float = 2,
    verify_ssl: bool = True,
    max_body_bytes: Optional[int] = None,
    total_timeout: Optional[float] = _DEFAULT_TOTAL_TIMEOUT,
    rate_limit: Optional[float] = None,
) -> Response:
    """A page of the browser of `owner`; a RequestError if there is no response."""
    _check_url(url)
    if method.upper() != "GET":
        raise ValueError(f"a browser opens a page with GET, not {method}")

    # set_default_timeout() below governs only Playwright actions issued
    # AFTER it; it never covers browser.new_page(), _hide_headless(), or
    # page.close(). A wedged Chromium (a prior page hung the process while
    # is_connected() still reports True) makes those awaits block forever
    # with no bound, deadlocking every caller that shares the browser. Wrap
    # each attempt's whole page lifecycle in one hard wall-clock budget so a
    # single bad site can never hang the process. The budget comfortably
    # exceeds the sum of the inner timeouts (goto and challenge, networkidle
    # after each, content), so it only trips on a genuine hang, not a merely
    # slow page.
    try:
        from playwright.async_api import Error
    except ImportError:
        raise _missing("playwright", "scraping")

    attempt_budget = 2 * (timeout_request + wait_seconds) + 15
    # The cookies kept, by name, domain and path: each page has a context of its
    # own, that starts with them, and a browser that is replaced loses none.
    jar: dict[tuple, Any] = owner.cookies.setdefault(("playwright", verify_ssl), {}) if keep_cookies else {}

    ending: Optional[asyncio.Task] = None  # of the attempt before, see `_end_page`

    async def attempt() -> Response:
        nonlocal ending
        if ending is not None:
            await asyncio.wait([ending])
        browser = await _get_playwright_browser(owner)
        sent = dict(jar)
        options: dict[str, Any] = {}
        if sent:
            options["storage_state"] = {"cookies": list(sent.values())}
        if not verify_ssl:
            options["ignore_https_errors"] = True
        # A task, so that a page opened after the end of the attempt is closed.
        opening = asyncio.create_task(browser.new_page(**options))
        # Made now: a task made at the end, if that is the end of the program,
        # would never run.
        ended: asyncio.Queue[bool] = asyncio.Queue()
        ending = owner.in_background(_end_page(owner, browser, opening, ended))
        hung = False
        try:
            async with asyncio.timeout(attempt_budget):
                await asyncio.wait([opening])
                page = opening.result()
                await _hide_headless(page)
                page.set_default_timeout(timeout_request * 1000)

                # Track the final main-frame document response. JS cookie
                # challenges (Sucuri CloudProxy, some Cloudflare/HSTS 307s)
                # answer the first request with a 307 + a script that sets a
                # cookie and calls location.reload(); the real page then loads
                # with a fresh 200. page.goto() only returns that first
                # response (the 307), so we follow the main frame's last
                # navigation response to report the status/headers of the
                # document actually rendered.
                final_doc: dict = {"resp": None}
                real_page = asyncio.Event()

                def _track_main_doc(r):
                    try:
                        if (r.request.is_navigation_request()
                                and r.frame is page.main_frame):
                            final_doc["resp"] = r
                    except Exception:
                        # Frame/request may already be torn down mid-event.
                        pass

                def _track_dom_ready(_):
                    doc = final_doc["resp"]
                    if doc is not None and doc.status not in _REDIRECT_STATUS_RANGE:
                        real_page.set()

                page.on("response", _track_main_doc)
                page.on("domcontentloaded", _track_dom_ready)

                resp = await page.goto(url, wait_until="domcontentloaded")
                await _wait_network_idle(page, wait_seconds)
                doc_resp = final_doc["resp"] or resp

                if doc_resp and doc_resp.status in _REDIRECT_STATUS_RANGE:
                    # The challenge has not reloaded yet. A new attempt would
                    # start it from the beginning, without its cookie: wait.
                    try:
                        async with asyncio.timeout(timeout_request):
                            await real_page.wait()
                    except TimeoutError:
                        logger.debug(f"still {doc_resp.status} after {timeout_request}s - {url}")
                    else:
                        await _wait_network_idle(page, wait_seconds)
                        doc_resp = final_doc["resp"]

                if keep_cookies:
                    left: list = await page.context.cookies()
                    _take_cookies(jar, sent, {
                        (c["name"], c["domain"], c["path"], c.get("partitionKey")): c for c in left})
                page_source = await page.content()  # the last thing awaited
                final_url = page.url
                status_code = doc_resp.status if doc_resp else 200
                content = page_source.encode("utf-8")
                _check_size(len(content), max_body_bytes, url)

                return Response(
                    status_code=status_code,
                    headers=dict(doc_resp.headers) if doc_resp else {},
                    _content=content,
                    text=page_source,
                    url=final_url,
                )

        except (TimeoutError, asyncio.CancelledError):
            # Something with no inner bound was still going on at the end of
            # the budget (this is the builtin TimeoutError of asyncio.timeout();
            # Playwright's own is a separate class, retried as an ordinary slow
            # page), or of `total_timeout`, or when the caller was cancelled:
            # content() on a page whose script never ends, and then it is
            # enough to close the page, or any await on a wedged browser.
            hung = True
            raise
        finally:
            # Wakes `ending` before anything the caller does next: a new call
            # made at once finds the check begun, and waits for the judgement.
            ended.put_nowait(hung)

    async def send() -> Response:
        try:
            return await attempt()
        except Exception as e:
            if type(e) is not Exception:
                raise
            # Playwright has no type for the death of its driver.
            raise Error(str(e)) from e

    clock = asyncio.get_running_loop().time
    began = clock()
    try:
        return await _with_retry(
            owner,
            send,
            method="GET",
            url=url,
            errors=(Error, OSError),  # OSError: a TimeoutError too, and a launch that fails
            is_permanent=_is_permanent,
            retry=retry,
            total_timeout=total_timeout,
            rate_limit=rate_limit,
            at_once=_MAX_PAGES,
        )
    finally:
        # Out of the attempt, that the end of the time and a closing cancel:
        # they would take away a page that has been read.
        task = asyncio.current_task()
        if ending is not None and not (task and task.cancelling()):
            await asyncio.wait([ending], timeout=(
                None if total_timeout is None else max(0, began + total_timeout - clock())))


async def make_request_playwright(
    url: str,
    timeout_request: int = 15,
    max_attempt: int = 3,
    wait_seconds: float = 2,
    no_retry_status_codes: list[int] | None = None,
    force_response: bool = False,
    exception_sleep: Optional[float] = None,
    jitter: float = 0.1,
    retry_status_codes: list[int] | None = None,
    total_timeout: Optional[float] = _DEFAULT_TOTAL_TIMEOUT,
    rate_limit: Optional[float] = None,
) -> Optional[Response]:
    """Playwright client for JS-rendered pages.

    The page is opened by the Chromium that is installed, which says so: its
    real version and system, without "Headless", in English, and
    navigator.webdriver is false. A script that looks for a browser without a
    window still finds it, by its plugins or its WebGL.

    Use when httpx2/curl_cffi return empty shells from Angular SPAs or
    JS-heavy sites. Same Response shape as the other clients.

    `wait_seconds` upper-bounds the post-DOMContentLoaded wait for
    network activity to settle. Pages with persistent traffic
    (analytics, polling, websockets) are cut off at `wait_seconds`
    and we proceed with the partial render.

    A browser follows redirects, so a page left on a 3xx is a cookie challenge
    still running: it has up to `timeout_request` more to load the real page.

    Fails like the other clients: None, or an exception for a mistake in the
    call. Retried like them too: network errors, a browser that crashes or
    hangs, 408, 429, 5xx and `retry_status_codes`. The whole call lasts
    `total_timeout` seconds at most; None for no limit. `rate_limit`, pages per
    second of the site, is shared with `make_request`.
    """
    return await _or_none(_request_playwright(
        _req_loop_state(),
        url,
        keep_cookies=False,
        retry=Retry(
            attempts=max_attempt,
            exception_sleep=exception_sleep,
            jitter=jitter,
            retry_status_codes=retry_status_codes or (),
            no_retry_status_codes=no_retry_status_codes or (),
        ),
        timeout_request=timeout_request,
        wait_seconds=wait_seconds,
        total_timeout=total_timeout,
        rate_limit=rate_limit,
    ), force_response)
