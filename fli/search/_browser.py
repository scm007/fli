r"""Browser transport: Google's own search page in a real Chrome, its own results answer read.

Why it exists. Since 2026-08 Google serves its flight results only to a request its search page
signs (``x-goog-batchexecute-bgr``), and the public page inlines them (``ds:1``) only for searches
Google has already worked out. For any other search — an unusual itinerary such as Boise to
Windhoek, measured 2026-12-21 — the page arrives with no rows and fills them a moment later from its
own ``GetShoppingResults`` request. The HTTP transport reads only the page, so it answered "no
flights" for routes Google lists dozens of (upstream issue #260).

When. ``mode="fallback"`` (the default) reads the page over HTTP first, as the HTTP transport does,
and opens the browser only when the page carries no flight or its read fails: a search Google has
worked out stays a one-second page read, and only the others pay for the browser (~50 s for a route
Google computes fresh). ``mode="always"`` reads every search in the browser, for the fullest list.

What it does. A real browser loads the same search URL. The rows the page inlines (its own ``ds:1``,
the blob the HTTP transport reads) come first, then every chunk of the page's own
``GetShoppingResults`` answer, caught as it arrives: that answer is the fuller list (95 itineraries
against 29-40 inline for SEA->LHR business, 2026-12-21). Its frames are progressive re-sends of one
board, so a later frame's row replaces an earlier one's (``merge_frames``). Decoding is the HTTP
transport's, unchanged.

Where the browser comes from. Either an already-running Chrome reached over CDP (``cdp_endpoint``;
what a server with its own browser containers uses — the browser's lifecycle and how many searches
share it stay the caller's), or a Chromium fli launches for the call (``launch``; tests and a
laptop). Each search gets a fresh browser context: no cookie or session is carried from one search
to the next.

Failures are never "no flights". Google refusing the page's own request (``ErrorResponse``, error
13: it happens to a real browser too, now and then) raises :class:`SearchRejectedError` marked
retryable; a page that asked nothing in ``timeout_s`` raises :class:`BrowserNoAnswerError`. Each is
tried ``attempts`` times in a fresh tab first.

Playwright is imported lazily: ``import fli`` works without the ``browser`` extra.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from fli.search._tfs import extract_payload
from fli.search._wire import iter_wrb_chunks
from fli.search.exceptions import (
    BrowserNoAnswerError,
    BrowserUnavailableError,
    SearchClientError,
    SearchRejectedError,
    SearchUnsupportedError,
)

logger = logging.getLogger(__name__)

#: Attach to a running Chrome at this CDP address (``http://host:9222``): browser transport on.
ENV_CDP_ENDPOINT = "FLI_BROWSER_CDP_ENDPOINT"
#: ``launch``: fli starts its own headless Chromium per search (``playwright install chromium``).
ENV_BROWSER = "FLI_BROWSER"
#: ``fallback`` (default: the page first, the browser when it carries no flight) or ``always``.
ENV_MODE = "FLI_BROWSER_MODE"
MODES = ("fallback", "always")
#: Seconds to wait for the page's own results answer.
ENV_TIMEOUT = "FLI_BROWSER_TIMEOUT_S"
#: How many searches one process runs in the browser at once.
ENV_TABS = "FLI_BROWSER_TABS"

#: The page's own request for its results board.
RESULTS_RPC = "GetShoppingResults"
INSTALL_HINT = 'install the browser extra: `pip install "flights[browser]"`'


@dataclass(frozen=True)
class BrowserOptions:
    """Where the browser comes from and how patient to be with it.

    Attributes:
        cdp_endpoint: A running Chrome's CDP address, or a callable that returns it when the browser
            is first needed (a caller that starts its browser on demand). Wins over ``launch``.
        mode: ``fallback`` (the default): read the page over HTTP first, as the HTTP transport does,
            and open the browser only when the page carries no flight (or its read fails): a search
            Google has worked out stays a one-second page read. ``always``: every search in the
            browser, for the fullest list (the page's own answer lists more than its inline rows).
        launch: Start a Chromium for each search instead (headless unless ``headless`` is False).
        headless: For ``launch`` only. Google shows a browser that names itself HeadlessChrome no
            results, so a launched headless browser presents its user agent without "Headless".
        timeout_s: How long to wait for the page's own results answer, per attempt.
        stream_timeout_s: How long that answer may take to arrive whole (it streams), per attempt.
        inline_grace_s: When the page carried rows, how long to wait for it to ask for its fuller
            answer before taking the rows as the whole answer.
        attempts: Fresh tabs to try before raising (a refusal or no answer).
        tabs: How many searches this process runs in the browser at once (a date sweep's or a
            round trip's parallel pages share it).

    """

    cdp_endpoint: str | Callable[[], str] | None = None
    launch: bool = False
    mode: str = "fallback"
    headless: bool = True
    timeout_s: float = 45.0
    stream_timeout_s: float = 180.0
    inline_grace_s: float = 15.0
    attempts: int = 3
    tabs: int = 2

    def __post_init__(self) -> None:
        """Refuse a mode that isn't one."""
        if self.mode not in MODES:
            raise ValueError(f"browser mode must be one of {MODES}, not {self.mode!r}")

    @classmethod
    def from_env(cls) -> BrowserOptions | None:
        """Read the options from the environment; None when the browser transport is off."""
        endpoint = os.environ.get(ENV_CDP_ENDPOINT) or None
        launch = (os.environ.get(ENV_BROWSER) or "").strip().lower() == "launch"
        if not endpoint and not launch:
            return None
        values: dict[str, Any] = {"cdp_endpoint": endpoint, "launch": launch and not endpoint}
        if os.environ.get(ENV_MODE):
            values["mode"] = os.environ[ENV_MODE].strip().lower()
        if os.environ.get(ENV_TIMEOUT):
            values["timeout_s"] = float(os.environ[ENV_TIMEOUT])
        if os.environ.get(ENV_TABS):
            values["tabs"] = max(1, int(os.environ[ENV_TABS]))
        return cls(**values)


_slots_lock = threading.Lock()
_slots: dict[int, threading.BoundedSemaphore] = {}


def _slot(tabs: int) -> threading.BoundedSemaphore:
    with _slots_lock:
        return _slots.setdefault(tabs, threading.BoundedSemaphore(tabs))


def has_rows(payload: Any) -> bool:
    """Whether a ``ds:1``-shaped payload carries any flight row in ``[2]`` or ``[3]``."""
    if not isinstance(payload, list):
        return False
    for index in (2, 3):
        block = payload[index] if index < len(payload) else None
        if isinstance(block, list) and block and isinstance(block[0], list) and block[0]:
            return True
    return False


def fetch_payloads(url: str, options: BrowserOptions) -> list[Any]:
    """Load ``url`` in the browser and return its payloads, in the order they came.

    One payload — the page's inline ``ds:1`` — when the page carries rows; else every chunk of the
    page's own ``GetShoppingResults`` answer (progressive frames of one board: see
    ``merge_frames``). A chunk with no rows is a genuine empty board (Google answered and listed
    nothing).

    Raises:
        SearchRejectedError: Google refused the page's own request on every attempt (retryable).
        BrowserNoAnswerError: The page asked nothing in time on every attempt (retryable).
        BrowserUnavailableError: Playwright is missing or no browser could be reached.

    """
    # Playwright's sync API refuses to run on a thread with a running asyncio loop (an MCP server's)
    # and its objects belong to the thread that made them, so every load runs on a thread of its
    # own.
    with (
        _slot(options.tabs),
        ThreadPoolExecutor(max_workers=1, thread_name_prefix="fli-browser") as pool,
    ):
        return pool.submit(_load, url, options).result()


def page_or_browser(read_page: Callable[[], Any], url: str, options: BrowserOptions) -> list[Any]:
    """Return a search's payloads by ``options.mode``: the page read first in ``fallback``.

    ``read_page`` is the HTTP transport's read of ``url`` (its ``ds:1`` or None). In ``fallback`` a
    page that carries rows is the answer (one second); a page without rows, or a read that failed
    (throttled, the bot check), is loaded in the browser, which tells a search Google hasn't worked
    out yet from one with no flight. In ``always`` the browser reads every search.
    """
    if options.mode == "fallback":
        try:
            inner = read_page()
        except SearchClientError as exc:
            logger.info("The page read failed, the browser reads it: %s", exc)
            inner = None
        if has_rows(inner):
            return [inner]
    return fetch_payloads(url, options)


def _load(url: str, options: BrowserOptions) -> list[Any]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover - depends on the install
        raise SearchUnsupportedError(
            f"The browser transport needs Playwright: {INSTALL_HINT}."
        ) from exc

    with sync_playwright() as pw:
        try:
            if options.cdp_endpoint:
                endpoint = options.cdp_endpoint
                if callable(endpoint):
                    endpoint = endpoint()
                browser = pw.chromium.connect_over_cdp(_ws_url(endpoint), timeout=30_000)
                agent = None
            else:
                browser = pw.chromium.launch(headless=options.headless)
                agent = _plain_agent(browser) if options.headless else None
        except Exception as exc:  # noqa: BLE001 - any launch/attach failure is the same diagnosis
            where = (
                "the caller's browser"
                if callable(options.cdp_endpoint)
                else options.cdp_endpoint or "a launched Chromium"
            )
            raise BrowserUnavailableError(f"No browser at {where}: {exc}") from exc
        try:
            return _attempts(browser, url, options, agent)
        finally:
            # Over CDP this disconnects and leaves the caller's browser running; a launched one is
            # closed.
            try:
                browser.close()
            except Exception:  # noqa: BLE001
                pass


def _ws_url(endpoint: str) -> str:
    """Return the browser's websocket address, reached through the host and port of ``endpoint``.

    Chrome advertises its websocket under the address it sees itself at (behind a proxy or in a
    container: ``ws://chrome:9222/...`` or ``ws://localhost:9223/...``), which the caller may not be
    able to reach. The path is Chrome's; the host and port are the ones the caller was given.
    """
    if not endpoint.startswith(("http://", "https://")):
        return endpoint
    with urllib.request.urlopen(endpoint.rstrip("/") + "/json/version", timeout=10) as response:
        advertised = json.load(response)["webSocketDebuggerUrl"]
    given = urllib.parse.urlparse(endpoint)
    scheme = "wss" if given.scheme == "https" else "ws"
    return urllib.parse.urlparse(advertised)._replace(scheme=scheme, netloc=given.netloc).geturl()


def _plain_agent(browser: Any) -> str | None:
    """Return the launched browser's user agent without "Headless".

    Google's page shows a browser that names itself HeadlessChrome no results.
    """
    try:
        page = browser.new_page()
        try:
            agent = page.evaluate("navigator.userAgent")
        finally:
            page.close()
        return re.sub(r"HeadlessChrome", "Chrome", agent)
    except Exception:  # noqa: BLE001
        return None


class _Incomplete(Exception):
    """A load whose page carried rows but whose own fuller answer failed: the rows, and why."""

    def __init__(self, inline: Any, cause: Exception):
        super().__init__(str(cause))
        self.inline, self.cause = inline, cause


def _attempts(browser: Any, url: str, options: BrowserOptions, agent: str | None) -> list[Any]:
    last: Exception | None = None
    partial: list[Any] | None = None
    for attempt in range(1, max(1, options.attempts) + 1):
        context = browser.new_context(user_agent=agent) if agent else browser.new_context()
        try:
            return _one_load(context, url, options)
        except _Incomplete as exc:
            partial, last = [exc.inline], exc.cause
            logger.info(
                "Browser attempt %d/%d: the page's rows only, its own answer failed: %s",
                attempt,
                options.attempts,
                exc.cause,
            )
        except (SearchRejectedError, BrowserNoAnswerError) as exc:
            last = exc
            logger.info(
                "Browser attempt %d/%d for the search page failed: %s",
                attempt,
                options.attempts,
                exc,
            )
        finally:
            try:
                context.close()
            except Exception:  # noqa: BLE001
                pass
    if partial is not None:
        # Every attempt's own answer failed but the page carried rows: those rows, said in the log.
        logger.warning(
            "Google's page rows only (its own fuller answer failed every attempt): %s", last
        )
        return partial
    assert last is not None
    raise last


def _one_load(context: Any, url: str, options: BrowserOptions) -> list[Any]:
    """Load the page once: its inline rows (if any), then every frame of its own answer.

    Google's page inlines a short list for a search it has worked out (or none) and asks its own
    ``GetShoppingResults`` for the full board: measured 2026-12-21, SEA->LHR business 29-40 rows
    inline against 95 in the page's own answer, Windhoek's return 9 inline against ~250. So the
    answer is always waited for; the inline rows go first and the answer's frames after them
    (``merge_frames``: a later frame's itinerary replaces an earlier one).
    """
    page = context.new_page()
    answers: list[Any] = []
    ended: list[Any] = []  # the results request finished (its whole stream) or failed
    page.on("response", lambda r: answers.append(r) if RESULTS_RPC in r.url else None)
    page.on(
        "requestfinished", lambda q: ended.append(("done", q)) if RESULTS_RPC in q.url else None
    )
    page.on(
        "requestfailed", lambda q: ended.append(("failed", q)) if RESULTS_RPC in q.url else None
    )
    page.goto(url, wait_until="domcontentloaded", timeout=60_000)

    inline = extract_payload(_content(page))
    inlined = has_rows(inline)
    try:
        frames = _own_answer(page, answers, ended, options, inlined)
    except (SearchRejectedError, BrowserNoAnswerError) as exc:
        if inlined:
            raise _Incomplete(inline, exc) from exc
        raise
    return ([inline] if inlined else []) + frames


def _own_answer(
    page: Any, answers: list, ended: list, options: BrowserOptions, inlined: bool
) -> list:
    """Wait for the page's own results answer; its frames ([] if a page with rows asks none)."""
    wait = options.inline_grace_s if inlined else options.timeout_s
    deadline = time.monotonic() + wait
    while not answers and time.monotonic() < deadline:
        page.wait_for_timeout(250)
    if not answers:
        if inlined:  # the page's rows were all it needed: it asked Google for nothing more
            return []
        raise BrowserNoAnswerError(
            f"Google's page carried no flights and asked for none in {options.timeout_s:.0f} s. "
            "This is not an empty result; try again."
        )
    # The answer is a progressive stream (about 50 s for a full list, measured 2026-12-21); its body
    # is whole only once the request has finished, so wait for that, within a bound.
    deadline = time.monotonic() + options.stream_timeout_s
    while not ended and time.monotonic() < deadline:
        page.wait_for_timeout(250)
    if not ended:
        raise BrowserNoAnswerError(
            f"The page's results answer was still arriving after {options.stream_timeout_s:.0f} s."
        )
    if ended[0][0] == "failed":
        raise BrowserNoAnswerError("The page's results request failed in the browser.")
    try:
        body = answers[0].body()
    except Exception as exc:  # noqa: BLE001 - Playwright's "No data found for resource" has no type
        # Measured 2026-12-21 on a headed Chrome: once in 30 searches Chrome no longer held the
        # answer's body (its long progressive stream). Not an empty result: another tab asks again.
        raise BrowserNoAnswerError(f"The page's results answer couldn't be read: {exc}") from exc
    try:
        return list(iter_wrb_chunks(body))
    except SearchRejectedError as exc:
        raise SearchRejectedError(
            exc.code,
            detail=exc.detail,
            hint="Google refused its own page's request in the browser; transient, try again.",
            retryable=True,
        ) from exc


def _content(page: Any, tries: int = 3) -> str:
    """Return the page's HTML; a page still navigating (Google rewrites its URL) is read again."""
    for attempt in range(tries):
        try:
            return page.content()
        except Exception:  # noqa: BLE001 - Playwright's "page is navigating" has no type of its own
            if attempt + 1 == tries:
                raise
            page.wait_for_load_state("domcontentloaded", timeout=30_000)
            page.wait_for_timeout(500)
    return ""


def flight_key(flight: Any) -> tuple:
    """One itinerary: its legs' carrier, flight number and departure."""
    return tuple(
        (
            str(getattr(leg.airline, "name", leg.airline)),
            str(leg.flight_number),
            str(leg.departure_datetime),
        )
        for leg in flight.legs
    )


def merge_frames(frames: list[list[Any]]) -> list[Any]:
    """Merge a results answer's frames: a later frame's itinerary replaces an earlier one.

    The page's own answer re-sends its board as it fills, and a later frame can revise a price
    (down, measured). With a single frame the list is returned unchanged, duplicates and all,
    exactly as the HTTP transport reads it.
    """
    if len(frames) <= 1:
        return list(frames[0]) if frames else []
    merged: dict[tuple, Any] = {}
    for frame in frames:
        for flight in frame:
            key = flight_key(flight)
            merged.pop(key, None)
            merged[key] = flight
    return list(merged.values())
