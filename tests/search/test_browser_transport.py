"""The browser transport (fli/search/_browser.py), offline.

The page is a fake with the Playwright calls ``_one_load`` makes; the results answer is a real one
Google's page fetched for itself in a browser on 2026-12-21 (BOI->WDH 2027-05-27, business, one
adult: the HTTP transport's page carried no row for it), so the decode path is the real one.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from fli.core.errors import classify_error
from fli.models import (
    Airport,
    FlightSearchFilters,
    FlightSegment,
    MaxStops,
    PassengerInfo,
    SeatType,
    SortBy,
    TripType,
)
from fli.search import SearchDates, SearchFlights, _browser
from fli.search._browser import BrowserOptions, has_rows, merge_frames
from fli.search._tfs import FULL_LIST_TFU, extract_payload, page_url
from fli.search._wire import iter_wrb_chunks
from fli.search.exceptions import BrowserNoAnswerError, SearchParseError, SearchRejectedError

FIXTURES = Path(__file__).parent / "fixtures"
ANSWER = (FIXTURES / "browser_results_boi_wdh_business.bin").read_bytes()
INLINE_PAGE = (FIXTURES / "search_page_jfk_lhr_nonstop_ds1.html").read_text()
REFUSED = b')]}\'\n\n[["wrb.fr",null,null,null,null,[13]]]'
EMPTY_PAGE = "<html><body>no AF_initDataCallback here</body></html>"


def _filters(
    origin=Airport.BOI, destination=Airport.WDH, seat=SeatType.BUSINESS
) -> FlightSearchFilters:
    day = (datetime.now() + timedelta(days=45)).strftime("%Y-%m-%d")
    return FlightSearchFilters(
        trip_type=TripType.ONE_WAY,
        passenger_info=PassengerInfo(adults=1),
        flight_segments=[
            FlightSegment(
                departure_airport=[[origin, 0]], arrival_airport=[[destination, 0]], travel_date=day
            )
        ],
        stops=MaxStops.ANY,
        seat_type=seat,
        sort_by=SortBy.CHEAPEST,
    )


class FakePage:
    """The Playwright page calls ``_one_load`` makes: on, goto, content, wait_for_timeout."""

    def __init__(self, html: str, answer: bytes | None = None, answer_after_ms: int = 0):
        """Serve ``html``; answer the results request at once or after ``answer_after_ms``."""
        self.html, self.answer, self.answer_after_ms = html, answer, answer_after_ms
        self.listeners: list = []
        self.handlers: dict = {}
        self.finish = True  # the answer's request finishes as soon as it is answered
        self.waited_ms = 0
        self.gone_to: str | None = None

    def on(self, event, handler):
        assert event in ("response", "requestfinished", "requestfailed")
        self.handlers.setdefault(event, []).append(handler)
        if event == "response":
            self.listeners.append(handler)

    def goto(self, url, **_):
        self.gone_to = url
        if self.answer is not None and self.answer_after_ms == 0:
            self._answer()

    def content(self):
        return self.html

    def wait_for_timeout(self, ms):
        self.waited_ms += ms
        if (
            self.answer is not None
            and self.answer_after_ms
            and self.waited_ms >= self.answer_after_ms
        ):
            self._answer()
            self.answer = None

    def _answer(self):
        body = self.answer
        response = SimpleNamespace(
            url="https://www.google.com/_/FlightsFrontendUi/data/travel.frontend.flights."
            "FlightsFrontendService/GetShoppingResults?rt=c",
            body=lambda: body,
        )
        for handler in self.listeners:
            handler(response)
        if self.finish:
            for handler in self.handlers.get("requestfinished", []):
                handler(SimpleNamespace(url=response.url))


class FakeContext:
    def __init__(self, page):
        """Hand out ``page``."""
        self.page = page

    def new_page(self):
        return self.page


def test_the_page_address_asks_for_the_full_list():
    url = page_url("x", "USD")
    assert f"tfu={FULL_LIST_TFU}" in url
    assert url.startswith("https://www.google.com/travel/flights?tfs=x&")


def test_the_environment_turns_the_browser_on(monkeypatch):
    monkeypatch.delenv(_browser.ENV_CDP_ENDPOINT, raising=False)
    monkeypatch.delenv(_browser.ENV_BROWSER, raising=False)
    assert BrowserOptions.from_env() is None
    assert SearchFlights().browser is None

    monkeypatch.setenv(_browser.ENV_CDP_ENDPOINT, "http://chrome:9222")
    monkeypatch.setenv(_browser.ENV_TIMEOUT, "30")
    options = BrowserOptions.from_env()
    assert options == BrowserOptions(cdp_endpoint="http://chrome:9222", timeout_s=30.0)
    assert SearchFlights().browser == options
    assert SearchDates().browser == options

    monkeypatch.delenv(_browser.ENV_CDP_ENDPOINT)
    monkeypatch.setenv(_browser.ENV_BROWSER, "launch")
    assert BrowserOptions.from_env().launch is True


def test_a_page_still_navigating_is_read_again():
    page = FakePage(INLINE_PAGE)
    real = page.content
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("Unable to retrieve content because the page is navigating")
        return real()

    page.content = flaky
    page.wait_for_load_state = lambda *a, **k: None
    options = BrowserOptions(inline_grace_s=0.3)
    payloads = _browser._one_load(FakeContext(page), "https://example/search", options)
    assert len(calls) == 2 and has_rows(payloads[0])


def test_a_page_with_rows_that_asks_nothing_more_is_read_after_a_short_grace():
    page = FakePage(INLINE_PAGE)
    payloads = _browser._one_load(
        FakeContext(page), "https://example/search", BrowserOptions(inline_grace_s=0.3)
    )
    assert len(payloads) == 1 and has_rows(payloads[0])
    assert page.waited_ms > 0  # it gave the page its grace to ask for more


def test_the_pages_own_fuller_answer_follows_its_rows():
    """SEA->LHR business, 2026-12-21: 29-40 rows inline, 95 in the page's own answer."""
    page = FakePage(INLINE_PAGE, ANSWER, answer_after_ms=500)
    payloads = _browser._one_load(FakeContext(page), "https://example/search", BrowserOptions())
    assert has_rows(payloads[0]) and payloads[1:] == list(iter_wrb_chunks(ANSWER))


def test_rows_whose_own_answer_is_refused_every_time_are_the_answer():
    made = []

    class Browser:
        def new_context(self, **_):
            page = FakePage(INLINE_PAGE, REFUSED)
            made.append(page)
            ctx = FakeContext(page)
            ctx.close = lambda: None
            return ctx

    payloads = _browser._attempts(
        Browser(), "https://example/search", BrowserOptions(attempts=2), None
    )
    assert len(made) == 2 and len(payloads) == 1 and has_rows(payloads[0])


def test_an_empty_page_is_read_from_its_own_results_answer():
    page = FakePage(EMPTY_PAGE, ANSWER, answer_after_ms=1000)
    payloads = _browser._one_load(
        FakeContext(page), "https://example/search", BrowserOptions(timeout_s=5)
    )
    assert payloads == list(iter_wrb_chunks(ANSWER))
    assert any(has_rows(p) for p in payloads)


def test_a_page_that_asks_nothing_is_a_retryable_no_answer_not_an_empty_result():
    page = FakePage(EMPTY_PAGE)
    with pytest.raises(BrowserNoAnswerError) as caught:
        _browser._one_load(
            FakeContext(page), "https://example/search", BrowserOptions(timeout_s=0.3)
        )
    assert classify_error(caught.value).retryable


def test_a_refused_answer_is_a_retryable_rejection():
    page = FakePage(EMPTY_PAGE, REFUSED)
    with pytest.raises(SearchRejectedError) as caught:
        _browser._one_load(FakeContext(page), "https://example/search", BrowserOptions(timeout_s=5))
    assert caught.value.code == 13 and caught.value.retryable
    assert classify_error(caught.value).retryable


def test_every_attempt_gets_a_fresh_context_and_the_last_failure_is_raised():
    made = []

    class Browser:
        def new_context(self, **_):
            page = FakePage(EMPTY_PAGE, REFUSED if not made else ANSWER)
            made.append(page)
            ctx = FakeContext(page)
            ctx.close = lambda: None
            return ctx

    payloads = _browser._attempts(
        Browser(), "https://example/search", BrowserOptions(timeout_s=5, attempts=2), None
    )
    assert len(made) == 2 and any(has_rows(p) for p in payloads)

    made.clear()

    class Refusing(Browser):
        def new_context(self, **_):
            page = FakePage(EMPTY_PAGE, REFUSED)
            made.append(page)
            ctx = FakeContext(page)
            ctx.close = lambda: None
            return ctx

    with pytest.raises(SearchRejectedError):
        _browser._attempts(
            Refusing(), "https://example/search", BrowserOptions(timeout_s=5, attempts=3), None
        )
    assert len(made) == 3


def test_search_reads_the_flights_the_browser_caught(monkeypatch):
    asked = []

    def fake_fetch(url, options):
        asked.append((url, options))
        return list(iter_wrb_chunks(ANSWER))

    monkeypatch.setattr(_browser, "fetch_payloads", fake_fetch)
    options = BrowserOptions(cdp_endpoint="http://chrome:9222", mode="always")
    # tests/cli/conftest.py leaves SearchFlights.__new__ patched: no constructor kwargs
    search = SearchFlights()
    search.browser = options
    flights = search.search(_filters())
    assert asked and asked[0][1] is options and f"tfu={FULL_LIST_TFU}" in asked[0][0]
    # The answer's frames re-send one board: 8 itineraries, each once, Windhoek at the end of every
    # one.
    assert len(flights) == 8
    assert len({_browser.flight_key(f) for f in flights}) == 8
    assert all(f.legs[-1].arrival_airport == Airport.WDH for f in flights)
    assert min(f.price for f in flights) == 7644


def test_a_browser_refusal_reaches_the_caller_as_retryable(monkeypatch):
    def refused(url, options):
        raise SearchRejectedError(13, retryable=True)

    monkeypatch.setattr(_browser, "fetch_payloads", refused)
    search = SearchFlights()
    search.browser = BrowserOptions(cdp_endpoint="http://chrome:9222", mode="always")
    with pytest.raises(SearchRejectedError) as caught:
        search.search(_filters())
    assert classify_error(caught.value).retryable


def test_frames_merge_with_the_later_frame_winning():
    def flight(number, price):
        leg = SimpleNamespace(
            airline="UA", flight_number=number, departure_datetime="2027-05-27T12:00"
        )
        return SimpleNamespace(legs=[leg], price=price)

    first = [flight("1", 900), flight("2", 800)]
    second = [flight("1", 850)]
    merged = merge_frames([first, second])
    assert sorted((f.legs[0].flight_number, f.price) for f in merged) == [("1", 850), ("2", 800)]
    # One frame: unchanged, as the HTTP transport reads it.
    assert merge_frames([first]) == first
    assert merge_frames([]) == []


def test_the_advertised_websocket_is_reached_through_the_given_address(monkeypatch):
    import io
    import json as _json

    def fake_open(url, timeout):
        assert url == "http://trip-browser-google:9222/json/version"
        body = {"webSocketDebuggerUrl": "ws://chrome:9222/devtools/browser/abc"}
        return io.BytesIO(_json.dumps(body).encode())

    monkeypatch.setattr(_browser.urllib.request, "urlopen", fake_open)
    got = _browser._ws_url("http://trip-browser-google:9222/")
    assert got == "ws://trip-browser-google:9222/devtools/browser/abc"
    assert _browser._ws_url("ws://x:1/devtools/browser/y") == "ws://x:1/devtools/browser/y"


def test_an_answer_whose_body_is_gone_is_a_retryable_no_answer():
    page = FakePage(EMPTY_PAGE)

    def gone():
        raise RuntimeError("Protocol error (Network.getResponseBody): No data found for resource")

    class Answer:
        url = "https://www.google.com/_/FlightsFrontendUi/data/x/GetShoppingResults?rt=c"
        body = staticmethod(gone)

    real_goto = page.goto

    def goto(url, **kw):
        real_goto(url, **kw)
        for handler in page.listeners:
            handler(Answer())
        for handler in page.handlers.get("requestfinished", []):
            handler(Answer())

    page.goto = goto
    with pytest.raises(BrowserNoAnswerError) as caught:
        _browser._one_load(FakeContext(page), "https://example/search", BrowserOptions(timeout_s=1))
    assert "couldn't be read" in str(caught.value) and classify_error(caught.value).retryable


def test_an_answer_still_streaming_past_its_bound_is_a_retryable_no_answer():
    page = FakePage(EMPTY_PAGE, ANSWER)
    page.finish = False
    options = BrowserOptions(timeout_s=5, stream_timeout_s=0.3)
    with pytest.raises(BrowserNoAnswerError) as caught:
        _browser._one_load(FakeContext(page), "https://example/search", options)
    assert "still arriving" in str(caught.value) and classify_error(caught.value).retryable


# ---- fallback: the page first, the browser only where the page carries no flight ----------------


def _page_with_rows():
    return extract_payload(INLINE_PAGE)


@pytest.mark.parametrize(
    "page,browser_used",
    [
        ("rows", False),  # a search Google has worked out: the one-second page read is the answer
        ("empty", True),  # a page without rows: the browser tells "not worked out" from "none"
        ("failed", True),  # a refused page read (throttled, the bot check): the browser reads it
    ],
)
def test_fallback_reads_the_page_first_and_the_browser_only_where_needed(
    monkeypatch, page, browser_used
):
    asked = []
    monkeypatch.setattr(
        _browser, "fetch_payloads", lambda url, options: asked.append(url) or ["from the browser"]
    )

    def read_page():
        if page == "failed":
            raise SearchParseError("Search page carried no ds:1 payload")
        return _page_with_rows() if page == "rows" else [None, None, None, None]

    got = _browser.page_or_browser(read_page, "https://example/search", BrowserOptions())
    assert bool(asked) is browser_used
    assert got == (["from the browser"] if browser_used else [_page_with_rows()])


def test_always_reads_every_search_in_the_browser(monkeypatch):
    monkeypatch.setattr(_browser, "fetch_payloads", lambda url, options: ["from the browser"])

    def read_page():
        raise AssertionError("no page read in mode always")

    options = BrowserOptions(mode="always")
    assert _browser.page_or_browser(read_page, "https://x", options) == ["from the browser"]


def test_a_browser_address_given_as_a_callable_is_asked_only_when_the_browser_is_needed(
    monkeypatch,
):
    started = []

    def start():
        started.append(1)
        return "http://chrome:9222"

    monkeypatch.setattr(_browser, "fetch_payloads", lambda url, options: ["browser"])
    options = BrowserOptions(cdp_endpoint=start)
    _browser.page_or_browser(_page_with_rows, "https://x", options)
    assert started == []  # the page read answered: no browser started


def test_a_mode_that_isnt_one_is_refused(monkeypatch):
    with pytest.raises(ValueError):
        BrowserOptions(mode="sometimes")
    monkeypatch.setenv(_browser.ENV_CDP_ENDPOINT, "http://chrome:9222")
    monkeypatch.setenv(_browser.ENV_MODE, "always")
    assert BrowserOptions.from_env().mode == "always"
