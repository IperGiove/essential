"""The Playwright client, for pages rendered by JavaScript: `make_request_playwright`."""
from __future__ import annotations

from typing import Optional
import asyncio
from loguru import logger

from ._response import Response, _missing
from ._retry import _DEFAULT_TOTAL_TIMEOUT, _with_retry
from ._state import _CLOSE_SECONDS, _close_browser, _in_background, _req_loop_state, _take_browser
from ._url import _can_be_requested

_REDIRECT_STATUS_RANGE = range(300, 400)
# Seconds a browser has to show that it still answers.
_ANSWER_SECONDS = 5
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


async def _get_playwright_browser():
    """Get or create cached Playwright Chromium browser for the current loop.

    In the background: if the caller leaves during the launch the browser is
    for the next one, while a launch interrupted halfway would leave behind a
    driver that nobody can stop.
    """
    getting = _in_background(_cached_browser())
    await asyncio.wait([getting])
    return getting.result()


async def _cached_browser():
    """The browser in the cache slot, or a new one if there is none.

    Auto-refreshes if the cached browser process has died (crash, OOM, OS
    kill). Without this, a single browser crash would poison every
    subsequent make_request_playwright call until the Python process
    restarts.
    """
    state = _req_loop_state()
    async with state["playwright_lock"]:
        # Discard a dead browser before reusing the cache slot.
        cached = state["playwright_browser"]
        if cached is not None and not cached.is_connected():
            logger.debug("Cached Playwright browser is disconnected; refreshing.")
            _in_background(_close_browser(*_take_browser()))

        if state["playwright_browser"] is None:
            try:
                from playwright.async_api import async_playwright
            except ImportError:
                raise _missing("playwright", "scraping")
            # Bound start()+launch(): a hung driver spawn or Chromium launch
            # would otherwise hold playwright_lock forever and deadlock every
            # make_request_playwright caller. On failure, clear any half-built
            # state so we don't leak a driver subprocess or reuse a broken
            # cache slot, then re-raise for the caller's retry path.
            try:
                async with asyncio.timeout(60):
                    state["playwright_instance"] = await async_playwright().start()
                    # Stealth handles fingerprint surface (webdriver flag,
                    # plugins, WebGL, chrome runtime, UA, etc.); browser args
                    # here are only sandbox/IPC concerns for headless runtime.
                    state["playwright_browser"] = await state["playwright_instance"].chromium.launch(
                        headless=True,
                        args=[
                            "--no-sandbox",
                            "--disable-dev-shm-usage",
                        ],
                    )
            except BaseException:
                await _close_browser(*_take_browser())
                raise
        return state["playwright_browser"]


async def _keep_browser(browser) -> bool:
    """Whether the browser still opens a page. If not, it is discarded; unless
    another has already taken its place: a call that finds out late must not
    close that one.

    A script in an endless loop blocks the process of its own page and not the
    browser, where the pages of other callers go on. A browser that hangs is
    still a live process, and is_connected() keeps returning True.

    It holds the lock: the calls that arrive meanwhile wait to know, instead of
    getting a browser that hangs.
    """
    state = _req_loop_state()
    clock = asyncio.get_running_loop().time
    asked = clock()
    async with state["playwright_lock"]:
        if state["playwright_browser"] is not browser:
            return False
        if state["playwright_answered"] > asked:
            return True  # to another call, that asked after this one
        began = clock()
        try:
            async with asyncio.timeout(_ANSWER_SECONDS):
                page = await browser.new_page()
                await page.close()
        except Exception:
            logger.debug("playwright browser wedged, discarding it")
            _in_background(_close_browser(*_take_browser()))
            return False
        state["playwright_answered"] = began
        return True


async def _end_page(browser, opening: asyncio.Task, ended: asyncio.Queue[bool]) -> None:
    """When an attempt has `ended`, close its page, without leaving to the
    others a browser that hangs.

    `ended` says whether the attempt hung. Then the browser is judged first, so
    that the next calls find a good one; otherwise only if the page does not
    close.
    """
    hung = await ended.get()
    if hung and not await _keep_browser(browser):
        opening.cancel()  # its page, if any, goes with the browser
        return
    try:
        async with asyncio.timeout(_CLOSE_SECONDS):
            page = await opening
            await page.close()
    except Exception as e:
        logger.debug(f"page.close() failed (ignored): {e!r}")
        if not hung:
            await _keep_browser(browser)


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


async def make_request_playwright(
    url: str,
    timeout_request: int = 15,
    max_attempt: int = 3,
    wait_seconds: float = 2,
    no_retry_status_codes: list[int] | None = None,
    force_response: bool = False,
    exception_sleep: float = 5,
    jitter: float = 0.1,
    retry_status_codes: list[int] | None = None,
    total_timeout: Optional[float] = _DEFAULT_TOTAL_TIMEOUT,
) -> Optional[Response]:
    """Stealth-driven Playwright client for JS-rendered pages.

    Each new page is wrapped by tf-playwright-stealth, which owns the
    anti-automation surface: navigator.webdriver, navigator.plugins,
    WebGL vendor/renderer, chrome runtime, languages, UA + sec-ch-ua,
    permissions, and a few more. We don't layer our own UA or
    fingerprint hacks on top — stealth is the single source of truth.

    Use when httpx/curl_cffi return empty shells from Angular SPAs or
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
    `total_timeout` seconds at most; None for no limit.
    """
    if not _can_be_requested(url):
        return None

    # set_default_timeout() below governs only Playwright actions issued
    # AFTER it; it never covers browser.new_page(), stealth_async(), or
    # page.close(). A wedged Chromium (a prior page hung the process while
    # is_connected() still reports True) makes those awaits block forever
    # with no bound, deadlocking every caller that shares the browser. Wrap
    # each attempt's whole page lifecycle in one hard wall-clock budget so a
    # single bad site can never hang the process. The budget comfortably
    # exceeds the sum of the inner timeouts (goto and challenge, networkidle
    # after each, content), so it only trips on a genuine hang, not a merely
    # slow page.
    try:
        from playwright_stealth import stealth_async
    except ImportError:
        raise _missing("playwright_stealth", "scraping")
    try:
        from playwright.async_api import Error
    except ImportError:
        raise _missing("playwright", "scraping")

    attempt_budget = 2 * (timeout_request + wait_seconds) + 15

    async def attempt() -> Response:
        browser = await _get_playwright_browser()
        # A task, so that a page opened after the end of the attempt is closed.
        opening = asyncio.create_task(browser.new_page())
        # Made now: a task made at the end, if that is the end of the program,
        # would never run.
        ended: asyncio.Queue[bool] = asyncio.Queue()
        ending = asyncio.create_task(_end_page(browser, opening, ended))
        hung = False
        try:
            async with asyncio.timeout(attempt_budget):
                await asyncio.wait([opening])
                page = opening.result()
                await stealth_async(page)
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

                page_source = await page.content()
                final_url = page.url
                status_code = doc_resp.status if doc_resp else 200

                return Response(
                    status_code=status_code,
                    headers=dict(doc_resp.headers) if doc_resp else {},
                    _content=page_source.encode("utf-8"),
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
            # made at once finds the lock taken, and waits for the judgement.
            ended.put_nowait(hung)
            _in_background(ending)
            task = asyncio.current_task()
            if task is None or not task.cancelling():
                # Before another attempt; who has no more time does not wait.
                await asyncio.wait([ending])

    async def send() -> Response:
        try:
            return await attempt()
        except Exception as e:
            if type(e) is not Exception:
                raise
            # Playwright has no type for the death of its driver.
            raise Error(str(e)) from e

    return await _with_retry(
        send,
        method="GET",
        url=url,
        errors=(Error, OSError),  # OSError: a TimeoutError too, and a launch that fails
        is_permanent=_is_permanent,
        max_attempt=max_attempt,
        total_timeout=total_timeout,
        exception_sleep=exception_sleep,
        jitter=jitter,
        force_response=force_response,
        no_retry_status_codes=no_retry_status_codes,
        retry_status_codes=retry_status_codes,
    )
