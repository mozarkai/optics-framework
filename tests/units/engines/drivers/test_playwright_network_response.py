"""Network response capture through the public Playwright driver and page events."""
import asyncio
from types import SimpleNamespace

import pytest

pytest.importorskip("playwright")

from playwright.async_api import Error as PlaywrightError  # noqa: E402

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.engines.drivers import playwright as pw_driver  # noqa: E402
from optics_framework.engines.drivers.playwright import Playwright  # noqa: E402


class FakeResponse:
    """A completed response, a failed body, or a stream that remains open."""

    def __init__(self, url, status=200, method="GET", body=b'{"ok": true}', headers=None, body_error=None, streaming=False):
        self.url, self.status = url, status
        self.request = SimpleNamespace(method=method)
        self._headers = headers if headers is not None else {"content-type": "application/json"}
        self.headers = {k: v for k, v in self._headers.items() if k != "set-cookie"}
        self._body, self._body_error, self._streaming = body, body_error, streaming
        self.body_reads = 0

    async def all_headers(self):
        return dict(self._headers)

    async def body(self):
        self.body_reads += 1
        if self._body_error is not None:
            raise self._body_error
        if self._streaming:
            await asyncio.Event().wait()
        return self._body


class Page:
    def __init__(self, context):
        self.context = context
        self.listeners = {}
        self.closed = False

    def on(self, event, callback):
        self.listeners[event] = callback

    def emit(self, response):
        self.context.listeners["response"](response)

    def is_closed(self):
        return self.closed


class Browser:
    """The browser process boundary: contexts and pages with ordinary event listeners."""

    async def start(self):
        return self

    @property
    def chromium(self):
        return self

    async def launch(self, **options):
        self.pages, self.listeners = [], {}
        return self

    async def new_context(self, **options):
        return self

    async def new_page(self):
        page = Page(self)
        self.pages.append(page)
        if "page" in self.listeners:
            self.listeners["page"](page)
        return page

    def on(self, event, callback):
        self.listeners[event] = callback

    def set_default_timeout(self, timeout):
        pass

    async def close(self):
        for page in self.pages:
            page.closed = True

    async def stop(self):
        pass


@pytest.fixture
def driver(monkeypatch):
    monkeypatch.setattr(pw_driver, "async_playwright", Browser)
    driver = Playwright({})
    driver.launch_app()
    yield driver
    driver.terminate()


def emit(driver, *responses):
    async def send():
        for response in responses:
            driver.page.emit(response)
    driver.run(send())


def test_a_seen_response_is_returned(driver):
    emit(driver, FakeResponse("https://app.test/api/user", status=201, method="POST",
                              headers={"content-type": "application/json", "set-cookie": "session=test; HttpOnly"}))
    assert driver.wait_for_network_response(r"/api/user$", 1.0) == {
        "url": "https://app.test/api/user", "method": "POST", "status_code": 201,
        "headers": {"content-type": "application/json", "set-cookie": "session=test; HttpOnly"}, "body": {"ok": True},
    }


def test_the_most_recent_matching_response_wins(driver):
    emit(driver, FakeResponse("https://app.test/api/items", body=b'{"n": 1}'),
         FakeResponse("https://app.test/api/items", body=b'{"n": 2}'))
    assert driver.wait_for_network_response("api/items", 1.0)["body"] == {"n": 2}


def test_a_response_arriving_during_the_wait_is_returned(driver, monkeypatch):
    async def arrive_on_poll(delay):
        driver.page.emit(FakeResponse("https://app.test/api/late"))
    monkeypatch.setattr(pw_driver, "asyncio", SimpleNamespace(**{**vars(asyncio), "sleep": arrive_on_poll}))
    assert driver.wait_for_network_response("api/late", 1.0)["url"] == "https://app.test/api/late"


def test_a_wait_that_times_out_fails_naming_the_urls_seen(driver):
    emit(driver, FakeResponse("https://app.test/api/other"))
    with pytest.raises(OpticsError, match="api/wanted") as raised:
        driver.wait_for_network_response("api/wanted", 0)
    assert raised.value.code == Code.E0401
    assert "https://app.test/api/other" in str(raised.value)


@pytest.mark.parametrize("pattern, timeout", [("[unclosed", 1), ("api", -1), ("api", float("nan")), ("api", float("inf"))])
def test_invalid_wait_parameters_are_rejected_without_element_fallback(driver, pattern, timeout):
    with pytest.raises(OpticsError, match="pattern|timeout") as raised:
        driver.wait_for_network_response(pattern, timeout)
    assert raised.value.code == Code.E0403


@pytest.mark.parametrize("response, expected", [
    (FakeResponse("https://app.test/api/gone", body_error=PlaywrightError("Target closed")), ""),
    (FakeResponse("https://app.test/page", body=b"plain text", headers={"content-type": "text/plain"}), "plain text"),
])
def test_unreadable_and_non_json_bodies(driver, response, expected):
    emit(driver, response)
    assert driver.wait_for_network_response("app.test", 1.0)["body"] == expected


def test_the_buffer_evicts_old_responses_and_keeps_the_latest(driver):
    emit(driver, *(FakeResponse(f"https://app.test/r/{i}") for i in range(150)))
    assert driver.wait_for_network_response(r"/r/50$", 1.0)["body"] == {"ok": True}
    assert driver.wait_for_network_response(r"/r/149$", 1.0)["body"] == {"ok": True}
    with pytest.raises(OpticsError, match="No network response") as raised:
        driver.wait_for_network_response(r"/r/49$", 0)
    assert raised.value.code == Code.E0401


def test_metadata_of_an_open_stream_does_not_read_the_body(driver):
    response = FakeResponse("https://app.test/events", headers={"content-type": "text/event-stream"}, streaming=True)
    emit(driver, response)
    found = driver.wait_for_network_response("events", 0, include_body=False)
    assert found["status_code"] == 200
    assert found["headers"] == {"content-type": "text/event-stream"}
    assert found["body"] is None
    assert response.body_reads == 0


def test_body_dependent_waits_on_an_open_stream_fail_with_an_assertion_timeout(driver):
    emit(driver, FakeResponse("https://app.test/events", streaming=True))
    with pytest.raises(OpticsError, match="body did not finish") as raised:
        driver.wait_for_network_response("events", 0.01)
    assert raised.value.code == Code.E0401
    assert driver.wait_for_network_response("events", 0, include_body=False)["status_code"] == 200


def test_large_bodies_are_capped_and_marked(driver):
    emit(driver, FakeResponse("https://app.test/large", body=b"x" * 1_000_001))
    found = driver.wait_for_network_response("large", 1.0)
    assert found["body"] == "x" * 1_000_000
    assert found["body_truncated"] is True


def test_header_retrieval_uses_the_same_deadline_as_the_body(driver, fake_time, monkeypatch):
    class SlowHeadersResponse(FakeResponse):
        async def all_headers(self):
            fake_time.now += 2
            return await super().all_headers()

    monkeypatch.setattr(pw_driver, "time", fake_time)
    emit(driver, SlowHeadersResponse("https://app.test/api/slow-headers"))
    with pytest.raises(OpticsError, match="body did not finish") as raised:
        driver.wait_for_network_response("slow-headers", 1)
    assert raised.value.code == Code.E0401


def test_responses_from_other_tabs_are_captured_but_not_from_a_previous_session(driver):
    driver.launch_other_app(None)
    emit(driver, FakeResponse("https://app.test/popup"))
    assert driver.wait_for_network_response("popup", 1.0)["body"] == {"ok": True}
    driver.terminate()
    driver.launch_app()
    with pytest.raises(OpticsError, match="The page got: none") as raised:
        driver.wait_for_network_response("popup", 0)
    assert raised.value.code == Code.E0401
