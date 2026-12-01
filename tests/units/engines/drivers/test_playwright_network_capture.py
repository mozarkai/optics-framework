"""Playwright network capture: the listener lifecycle, the bounded buffer, header redaction,
and the retrieval and waiting that read it back."""
import asyncio
import threading

import pytest

pytest.importorskip("playwright")

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.engines.drivers.playwright import Playwright  # noqa: E402


class FakeRequest:
    """A request holding only what the capture reads from it."""

    def __init__(self, resource_type, method="GET"):
        self.resource_type = resource_type
        self.method = method


class FakeResponse:
    """A response that counts its body reads and can fail one on demand."""

    def __init__(self, url, resource_type="xhr", status=200, headers=None, body="{}", method="GET", raises=None):
        self.url = url
        self.request = FakeRequest(resource_type, method)
        self.status = status
        self.headers = {"content-type": "application/json"} if headers is None else headers
        self._body = body
        self._raises = raises
        self.reads = 0

    async def text(self):
        self.reads += 1
        if self._raises:
            raise self._raises
        return self._body


class BlockingResponse(FakeResponse):
    """A response whose body read blocks until released, so a capture change can land mid-read."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def text(self):
        self.reads += 1
        self.started.set()
        await self.release.wait()
        return self._body


class FakePage:
    """A page that records the listeners the driver adds to it."""

    def __init__(self):
        self.listeners = {}

    def on(self, event, handler):
        self.listeners.setdefault(event, []).append(handler)


def capturing_driver():
    """A driver with capture already started, as a step would leave it."""
    driver = Playwright({})
    driver.start_network_capture()
    return driver


def capture(driver, *responses):
    """Feed responses to the handler the way Playwright's event loop delivers them."""
    async def feed():
        for response in responses:
            await driver._on_response(response)
    asyncio.run(feed())


def test_watching_a_page_twice_registers_one_response_listener():
    driver = Playwright({})
    page = FakePage()

    driver._watch(page)
    driver._watch(page)

    assert len(page.listeners["response"]) == 1


def test_a_response_is_ignored_while_capture_is_stopped():
    driver = Playwright({})

    capture(driver, FakeResponse("https://api.test/one"))

    assert list(driver._network_responses) == []


def test_xhr_and_fetch_responses_are_captured_with_their_text_body():
    driver = capturing_driver()

    capture(driver,
            FakeResponse("https://api.test/xhr", "xhr", body='{"a":1}'),
            FakeResponse("https://api.test/fetch", "fetch", status=201, method="POST", body='{"b":2}'))

    records = list(driver._network_responses)
    assert [r["url"] for r in records] == ["https://api.test/xhr", "https://api.test/fetch"]
    assert [r["resource_type"] for r in records] == ["xhr", "fetch"]
    assert [r["body"] for r in records] == ['{"a":1}', '{"b":2}']
    assert (records[1]["method"], records[1]["status"]) == ("POST", 201)


def test_an_eventsource_response_is_captured_without_reading_its_stream():
    driver = capturing_driver()
    response = FakeResponse("https://api.test/stream", "eventsource", headers={"content-type": "text/event-stream"})

    capture(driver, response)

    assert response.reads == 0
    assert list(driver._network_responses)[0]["body"] is None


@pytest.mark.parametrize("resource_type", ["document", "image", "stylesheet", "script", "font", "media"])
def test_unrelated_resource_types_are_ignored(resource_type):
    driver = capturing_driver()

    capture(driver, FakeResponse("https://api.test/asset", resource_type))

    assert list(driver._network_responses) == []


def test_a_binary_body_is_not_read():
    driver = capturing_driver()
    response = FakeResponse("https://api.test/blob", "fetch", headers={"content-type": "application/octet-stream"})

    capture(driver, response)

    assert response.reads == 0
    assert list(driver._network_responses)[0]["body"] is None


def test_an_unreadable_body_does_not_stop_the_capture():
    driver = capturing_driver()
    broken = FakeResponse("https://api.test/broken", "xhr", raises=RuntimeError("body unavailable"))
    healthy = FakeResponse("https://api.test/healthy", "xhr", body='{"ok":true}')

    capture(driver, broken, healthy)

    records = list(driver._network_responses)
    assert [r["url"] for r in records] == ["https://api.test/broken", "https://api.test/healthy"]
    assert records[0]["body"] is None
    assert records[1]["body"] == '{"ok":true}'


def test_the_buffer_keeps_only_the_newest_responses():
    driver = capturing_driver()
    extra = driver.NETWORK_BUFFER_SIZE + 20

    capture(driver, *[FakeResponse(f"https://api.test/{i}") for i in range(extra)])

    records = list(driver._network_responses)
    assert len(records) == driver.NETWORK_BUFFER_SIZE
    assert records[0]["url"] == f"https://api.test/{extra - driver.NETWORK_BUFFER_SIZE}"
    assert records[-1]["url"] == f"https://api.test/{extra - 1}"


def test_stopping_capture_keeps_the_responses_already_recorded():
    driver = capturing_driver()
    capture(driver, FakeResponse("https://api.test/before"))

    driver.stop_network_capture()
    capture(driver, FakeResponse("https://api.test/after"))

    assert [r["url"] for r in driver._network_responses] == ["https://api.test/before"]


def test_starting_capture_again_discards_the_older_responses():
    driver = capturing_driver()
    capture(driver, FakeResponse("https://api.test/old"))

    driver.start_network_capture()
    capture(driver, FakeResponse("https://api.test/new"))

    assert [r["url"] for r in driver._network_responses] == ["https://api.test/new"]


def test_a_body_read_across_a_capture_restart_does_not_leak_into_the_new_capture():
    driver = capturing_driver()
    response = BlockingResponse("https://api.test/late", "xhr", body='{"late":true}')

    async def scenario():
        handler = asyncio.ensure_future(driver._on_response(response))
        await response.started.wait()
        # A new capture begins while the handler is still awaiting the body of the old one.
        driver.start_network_capture()
        response.release.set()
        await handler

    asyncio.run(scenario())

    assert list(driver._network_responses) == []


def test_a_body_read_across_a_stop_is_not_recorded():
    driver = capturing_driver()
    response = BlockingResponse("https://api.test/late")

    async def scenario():
        handler = asyncio.ensure_future(driver._on_response(response))
        await response.started.wait()
        driver.stop_network_capture()
        response.release.set()
        await handler

    asyncio.run(scenario())

    assert list(driver._network_responses) == []


def test_a_body_read_within_one_capture_is_still_recorded():
    driver = capturing_driver()
    response = BlockingResponse("https://api.test/kept", "xhr", body='{"kept":true}')

    async def scenario():
        handler = asyncio.ensure_future(driver._on_response(response))
        await response.started.wait()
        response.release.set()
        await handler

    asyncio.run(scenario())

    assert [r["url"] for r in driver._network_responses] == ["https://api.test/kept"]


def test_a_snapshot_is_an_independent_copy_of_the_buffer():
    driver = capturing_driver()
    capture(driver, FakeResponse("https://api.test/one"))

    snapshot = driver._snapshot_responses()
    driver.start_network_capture()

    assert [r["url"] for r in snapshot] == ["https://api.test/one"]
    assert list(driver._network_responses) == []


def test_reading_while_another_thread_changes_the_capture_does_not_raise():
    driver = capturing_driver()
    capture(driver, *[FakeResponse(f"https://api.test/{i}") for i in range(50)])

    stop = threading.Event()
    # Set once the worker has run a full capture transition, so the reads below overlap live churn
    # instead of racing a worker thread that may not have executed its first iteration yet.
    first_transition = threading.Event()

    def churn():
        while not stop.is_set():
            driver.start_network_capture()
            driver.stop_network_capture()
            first_transition.set()

    worker = threading.Thread(target=churn)
    worker.start()
    try:
        # A started thread is not a thread that has run: wait for its first stop transition so a fast
        # main thread cannot signal stop before the worker touches the capture state.
        assert first_transition.wait(timeout=5) is True
        # Without a shared lock a clear mid-iteration would raise "deque mutated during iteration".
        for _ in range(1000):
            driver.network_responses("api.test")
    finally:
        stop.set()
        worker.join()

    assert driver._capturing is False


def test_closing_a_watched_page_removes_it_from_the_watched_pages():
    driver = Playwright({})
    page = FakePage()
    driver._watch(page)
    assert driver._watched_pages == [page]

    asyncio.run(driver._on_page_closed(page))

    assert driver._watched_pages == []


def test_driver_cleanup_clears_the_capture_state():
    driver = capturing_driver()
    page = FakePage()
    driver._watch(page)
    capture(driver, FakeResponse("https://api.test/one"))

    asyncio.run(driver._cleanup_resources())

    assert driver._capturing is False
    assert list(driver._network_responses) == []
    assert driver._watched_pages == []


def test_authentication_headers_are_dropped_from_a_record():
    driver = capturing_driver()
    headers = {
        "content-type": "application/json",
        "authorization": "Bearer secret",
        "proxy-authorization": "Basic secret",
        "set-cookie": "session=abc",
        "cookie": "session=abc",
        "x-auth-token": "tok",
        "x-request-id": "keep-me",
    }

    capture(driver, FakeResponse("https://api.test/secure", "fetch", headers=headers))

    captured = list(driver._network_responses)[0]["headers"]
    assert captured == {"content-type": "application/json", "x-request-id": "keep-me"}


def test_all_captured_responses_are_returned_in_capture_order():
    driver = capturing_driver()
    capture(driver, FakeResponse("https://api.test/first"), FakeResponse("https://api.test/second", "fetch"))

    assert [record["url"] for record in driver.network_responses()] == [
        "https://api.test/first", "https://api.test/second"]


def test_filtering_is_a_case_insensitive_substring_match():
    driver = capturing_driver()
    capture(driver, FakeResponse("https://API.Test/Users/42"), FakeResponse("https://api.test/orders"))

    assert [record["url"] for record in driver.network_responses("users")] == ["https://API.Test/Users/42"]


def test_an_absent_or_empty_pattern_returns_every_response():
    driver = capturing_driver()
    capture(driver, FakeResponse("https://api.test/a"), FakeResponse("https://api.test/b", "fetch"))

    assert len(driver.network_responses()) == 2
    assert len(driver.network_responses("")) == 2


def test_returned_records_are_independent_copies():
    driver = capturing_driver()
    capture(driver, FakeResponse("https://api.test/one", "fetch",
                                 headers={"content-type": "application/json", "x-keep": "1"}))

    first = driver.network_responses()[0]
    first["url"] = "mutated"
    first["headers"]["x-keep"] = "mutated"
    first["headers"]["injected"] = "yes"

    again = driver.network_responses()[0]
    assert again["url"] == "https://api.test/one"
    assert again["headers"] == {"content-type": "application/json", "x-keep": "1"}


def test_reading_does_not_change_the_buffer():
    driver = capturing_driver()
    capture(driver, FakeResponse("https://api.test/one"))

    driver.network_responses()
    driver.network_responses("one")

    assert len(driver._network_responses) == 1


def test_a_wait_returns_at_once_when_a_matching_response_exists():
    driver = capturing_driver()
    capture(driver, FakeResponse("https://api.test/ready", "fetch", body='{"ok":true}'))

    record = driver.wait_for_network_response("ready", 5)

    assert record["url"] == "https://api.test/ready"
    assert record["body"] == '{"ok":true}'


def test_a_wait_returns_a_copy_that_does_not_touch_the_buffer():
    driver = capturing_driver()
    capture(driver, FakeResponse("https://api.test/ready", "fetch",
                                 headers={"content-type": "application/json", "x-keep": "1"}))

    record = driver.wait_for_network_response("ready", 5)
    record["url"] = "mutated"
    record["headers"]["x-keep"] = "mutated"

    kept = list(driver._network_responses)[0]
    assert kept["url"] == "https://api.test/ready"
    assert kept["headers"]["x-keep"] == "1"


def test_a_wait_returns_once_the_matching_response_arrives():
    driver = capturing_driver()

    async def run_wait():
        loop = asyncio.get_running_loop()
        loop.call_later(0.05, lambda: asyncio.ensure_future(driver._on_response(FakeResponse("https://api.test/late"))))
        return await driver._wait_for_network_response_async("late", 5)

    assert asyncio.run(run_wait())["url"] == "https://api.test/late"


def test_a_response_arriving_before_the_deadline_is_returned():
    driver = capturing_driver()

    async def run_wait():
        loop = asyncio.get_running_loop()
        loop.call_later(0.3, lambda: asyncio.ensure_future(driver._on_response(FakeResponse("https://api.test/just-in-time", "fetch"))))
        return await driver._wait_for_network_response_async("just-in-time", 2)

    assert asyncio.run(run_wait())["url"] == "https://api.test/just-in-time"


def test_a_wait_that_times_out_raises_e0401():
    driver = capturing_driver()

    with pytest.raises(OpticsError) as caught:
        driver.wait_for_network_response("never-seen", 0.2)

    assert caught.value.code == Code.E0401
    assert "0.2s" in caught.value.message
    assert "never-seen" not in caught.value.message


def test_the_timeout_error_names_observed_hosts_without_credentials():
    driver = capturing_driver()
    capture(driver, FakeResponse("https://user:secret@api.test/x?token=abc"))

    with pytest.raises(OpticsError) as caught:
        driver.wait_for_network_response("never-seen", 0.2)

    message = caught.value.message
    # The hosts the error names are compared by equality, not by a URL substring test, so the check
    # cannot be mistaken for a URL sanitization that a host like "https://api.test.evil" would pass.
    assert message.partition("URLs seen: ")[2] == "https://api.test"
    assert "secret" not in message
    assert "token" not in message
    assert "abc" not in message


def test_the_timeout_error_does_not_expose_a_secret_in_the_supplied_pattern():
    driver = capturing_driver()
    capture(driver, FakeResponse("https://api.test/x"))

    with pytest.raises(OpticsError) as caught:
        driver.wait_for_network_response("https://api.test/gone?token=abc123", 0.2)

    message = caught.value.message
    assert "abc123" not in message
    assert "gone" not in message
    assert "0.2s" in message


def test_an_empty_pattern_is_rejected():
    driver = capturing_driver()

    for pattern in ("", "   "):
        with pytest.raises(OpticsError) as caught:
            driver.wait_for_network_response(pattern, 1)
        assert caught.value.code == Code.E0403


@pytest.mark.parametrize("timeout", [0, -1, -0.5])
def test_a_non_positive_timeout_is_rejected(timeout):
    driver = capturing_driver()

    with pytest.raises(OpticsError) as caught:
        driver.wait_for_network_response("anything", timeout)

    assert caught.value.code == Code.E0403


@pytest.mark.parametrize("timeout", [float("nan"), float("inf")])
def test_a_non_finite_timeout_is_rejected(timeout):
    driver = capturing_driver()

    with pytest.raises(OpticsError) as caught:
        driver.wait_for_network_response("anything", timeout)

    assert caught.value.code == Code.E0403


@pytest.mark.parametrize("timeout", [True, False])
def test_a_boolean_timeout_is_rejected(timeout):
    driver = capturing_driver()

    with pytest.raises(OpticsError) as caught:
        driver.wait_for_network_response("anything", timeout)

    assert caught.value.code == Code.E0403
