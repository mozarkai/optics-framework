"""Playwright network capture: the listener lifecycle, the bounded buffer, header redaction,
and the retrieval and waiting that read it back."""
import asyncio
import json
import threading
from collections import deque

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


class _SignalingLock:
    """A lock that reports when a second thread blocks on it, so a test can prove the overlap it needs."""

    def __init__(self):
        self._lock = threading.Lock()
        self.contended = threading.Event()

    def acquire(self, blocking=True, timeout=-1):
        if self._lock.locked():
            self.contended.set()
        return self._lock.acquire(blocking, timeout)

    def release(self):
        self._lock.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()


class _PausingDeque(deque):
    """A deque whose iteration pauses after the first item until released, holding the lock across the pause."""

    def __init__(self, iterable=(), *, started, resume, maxlen=None):
        super().__init__(iterable, maxlen=maxlen)
        self._started = started
        self._resume = resume

    def __iter__(self):
        iterator = super().__iter__()
        try:
            first = next(iterator)
        except StopIteration:
            return
        yield first
        self._started.set()
        if not self._resume.wait(timeout=5):
            raise RuntimeError("the paused iteration was never released")
        yield from iterator


class _StepClock:
    """A monotonic clock that advances a fixed step on every read.

    The wait reads it once to set its deadline and once per poll, so a test fixes the exact order of the
    record's arrival, the deadline, and each poll without a real sleep: the poll's read lands well past
    the deadline while the record's arrival stays before it.
    """

    def __init__(self, start=1000.0, step=10.0):
        self.value = start
        self.step = step

    def __call__(self):
        current = self.value
        self.value += self.step
        return current


def capturing_driver():
    """A driver with capture already started, as a step would leave it."""
    driver = Playwright({})
    driver.start_network_capture()
    return driver


async def drain_body_reads(driver):
    """Await the body reads the handler started, until none remain, so a test sees the finished records."""
    while driver._pending_body_reads:
        await asyncio.gather(*list(driver._pending_body_reads), return_exceptions=True)


async def body_read_started(response, timeout=5):
    """Wait, bounded, for a fake body read to begin, so a read that never starts fails the test instead of hanging."""
    await asyncio.wait_for(response.started.wait(), timeout=timeout)


def capture(driver, *responses):
    """Feed responses to the handler the way Playwright's event loop delivers them, then let the body reads finish."""
    async def feed():
        for response in responses:
            await driver._on_response(response)
        await drain_body_reads(driver)
    asyncio.run(feed())


class _TransitionWindowLock:
    """A lock that lets a test drive the exact window the cancellation-registration race lived in.

    It holds the handler inside one chosen critical section until the test releases it, reports when a
    second thread is forced to wait for that section, and then holds the handler back after the section
    until a capture transition has run to completion. A read the handler registers *after* that section
    is therefore registered after the transition's cancellation sweep, which is the bug under test.
    """

    def __init__(self, *, entered, proceed, transition_done, pause_on):
        self._lock = threading.Lock()
        self._entered = entered
        self._proceed = proceed
        self._transition_done = transition_done
        self._pause_on = pause_on
        self._acquires = 0
        self._releases = 0
        self._count_lock = threading.Lock()
        self.contended = threading.Event()

    def acquire(self, blocking=True, timeout=-1):
        with self._count_lock:
            self._acquires += 1
            should_pause = self._acquires == self._pause_on
        if self._lock.locked():
            self.contended.set()
        got = self._lock.acquire(blocking, timeout)
        if got and should_pause:
            self._entered.set()
            if not self._proceed.wait(timeout=5):
                raise RuntimeError("the paused critical section was never released")
        return got

    def release(self):
        self._lock.release()
        with self._count_lock:
            self._releases += 1
            hold = self._releases == self._pause_on
        if hold and not self._transition_done.wait(timeout=5):
            raise RuntimeError("the capture transition never completed")

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()


class _RecordingSet(set):
    """A task set that remembers what was added, so a test can inspect a task a later sweep has cleared."""

    def __init__(self):
        super().__init__()
        self.added = []

    def add(self, item):
        self.added.append(item)
        super().add(item)


class _LoopThread:
    """A background event loop, so a handler can run concurrently with a transition on the test thread."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self._ready = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True, name="test-network-loop")
        self.thread.start()
        if not self._ready.wait(timeout=5):
            raise RuntimeError("the test loop never started")

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self._ready.set()
        self.loop.run_forever()

    def submit(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def run(self, coro, timeout=5):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout=timeout)

    def stop(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=5)
        self.loop.close()


async def _pending_task(driver):
    """The loop's pending body read, awaited so the read is running before the test proceeds."""
    while not driver._pending_body_reads:
        await asyncio.sleep(0)
    return next(iter(driver._pending_body_reads))


async def _await_task(task):
    """Wait on the loop for ``task`` to finish, so a cancellation scheduled from another thread can land."""
    await asyncio.wait([task])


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
        await body_read_started(response)
        # A new capture begins while the handler is still awaiting the body of the old one.
        driver.start_network_capture()
        response.release.set()
        await handler

    asyncio.run(scenario())

    assert list(driver._network_responses) == []


def test_a_body_read_stopped_by_a_stop_leaves_the_record_without_a_body():
    """The response arrived while capturing, so its record is kept; the abandoned body read leaves it empty."""
    driver = capturing_driver()
    response = BlockingResponse("https://api.test/late", "xhr", body='{"late":true}')

    async def scenario():
        handler = asyncio.ensure_future(driver._on_response(response))
        await body_read_started(response)
        driver.stop_network_capture()
        response.release.set()
        await handler
        await drain_body_reads(driver)

    asyncio.run(scenario())

    records = list(driver._network_responses)
    assert [r["url"] for r in records] == ["https://api.test/late"]
    # The stop cancelled the read, so its body never lands even though it was released afterwards.
    assert records[0]["body"] is None


def test_a_body_read_within_one_capture_is_still_recorded():
    driver = capturing_driver()
    response = BlockingResponse("https://api.test/kept", "xhr", body='{"kept":true}')

    async def scenario():
        handler = asyncio.ensure_future(driver._on_response(response))
        await body_read_started(response)
        response.release.set()
        await handler
        await drain_body_reads(driver)

    asyncio.run(scenario())

    records = list(driver._network_responses)
    assert [r["url"] for r in records] == ["https://api.test/kept"]
    assert records[0]["body"] == '{"kept":true}'


def test_a_snapshot_is_an_independent_copy_of_the_buffer():
    driver = capturing_driver()
    capture(driver, FakeResponse("https://api.test/one"))

    snapshot = driver._snapshot_responses()
    driver.start_network_capture()

    assert [r["url"] for r in snapshot] == ["https://api.test/one"]
    assert list(driver._network_responses) == []


def test_reading_while_another_thread_changes_the_capture_does_not_raise():
    driver = capturing_driver()
    expected = [f"https://api.test/{i}" for i in range(50)]
    capture(driver, *[FakeResponse(url) for url in expected])

    # The reader pauses mid-iteration with the lock held and 50 records still in the buffer, so the
    # writer's capture transition is forced to overlap a populated read instead of an empty one.
    iteration_started = threading.Event()
    resume_iteration = threading.Event()
    lock = _SignalingLock()
    driver._network_lock = lock
    driver._network_responses = _PausingDeque(
        driver._network_responses, started=iteration_started, resume=resume_iteration,
        maxlen=driver.NETWORK_BUFFER_SIZE,
    )

    outcome = {}

    def read():
        try:
            outcome["records"] = driver.network_responses("api.test")
        except Exception as exc:  # noqa: BLE001 - the regression is an exception escaping the read.
            outcome["error"] = exc

    reader = threading.Thread(target=read)
    writer = threading.Thread(target=driver.start_network_capture)
    reader.start()
    try:
        assert iteration_started.wait(timeout=5)
        writer.start()
        # With the shared lock the writer cannot clear the buffer until the snapshot finishes.
        assert lock.contended.wait(timeout=5)
    finally:
        resume_iteration.set()
    reader.join(timeout=5)
    if writer.ident is not None:
        writer.join(timeout=5)

    try:
        assert "error" not in outcome, outcome.get("error")
        assert [record["url"] for record in outcome.get("records", [])] == expected
    finally:
        driver.stop_network_capture()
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


# A record is published before its body is read, so a stream that stays open cannot delay it. These
# cover the arrival of metadata separately from the arrival of the body, using a body read that is
# blocked on an event rather than on a sleep.
def test_a_streaming_response_is_visible_before_its_body_completes():
    driver = capturing_driver()
    response = BlockingResponse("https://api.test/stream", "fetch", status=202,
                                 headers={"content-type": "text/event-stream"}, body="data: one\n\n")

    async def scenario():
        handler = asyncio.ensure_future(driver._on_response(response))
        await body_read_started(response)
        try:
            # The status and headers are readable while the body read is still blocked.
            records = driver.network_responses("stream")
            assert [r["status"] for r in records] == [202]
            assert records[0]["headers"] == {"content-type": "text/event-stream"}
            assert records[0]["body"] is None
        finally:
            response.release.set()
            await handler
            await drain_body_reads(driver)

    asyncio.run(scenario())

    assert list(driver._network_responses)[0]["body"] == "data: one\n\n"


def test_a_status_only_wait_succeeds_while_a_stream_body_stays_open():
    driver = capturing_driver()
    response = BlockingResponse("https://api.test/stream", "fetch", status=204,
                                 headers={"content-type": "text/event-stream"})

    async def scenario():
        handler = asyncio.ensure_future(driver._on_response(response))
        await body_read_started(response)
        try:
            # With the body blocked, a wait for the body would time out; the status-only wait returns it.
            return await driver._wait_for_network_response_async("stream", 1, body_ready=False)
        finally:
            response.release.set()
            await handler
            await drain_body_reads(driver)

    record = asyncio.run(scenario())

    assert record["status"] == 204
    assert "_body_ready" not in record


def test_a_body_wait_returns_only_once_the_body_is_read():
    driver = capturing_driver()
    response = BlockingResponse("https://api.test/orders", "fetch", body='{"ok":true}')

    async def scenario():
        handler = asyncio.ensure_future(driver._on_response(response))
        await body_read_started(response)
        waiter = asyncio.ensure_future(driver._wait_for_network_response_async("orders", 5, body_ready=True))
        # Let the waiter observe the record while its body is still pending: it must not return yet.
        await asyncio.sleep(0)
        assert not waiter.done()
        response.release.set()
        record = await waiter
        await handler
        await drain_body_reads(driver)
        return record

    record = asyncio.run(scenario())

    assert json.loads(record["body"]) == {"ok": True}


def test_a_chunked_text_plain_stream_is_visible_before_its_body_completes():
    driver = capturing_driver()
    response = BlockingResponse("https://api.test/feed", "fetch",
                                 headers={"content-type": "text/plain; charset=utf-8"}, body="line one\n")

    async def scenario():
        handler = asyncio.ensure_future(driver._on_response(response))
        await body_read_started(response)
        try:
            # Not content-type-specific: a chunked text/plain response is served by the same path.
            records = driver.network_responses("feed")
            assert [r["headers"]["content-type"] for r in records] == ["text/plain; charset=utf-8"]
            assert records[0]["body"] is None
        finally:
            response.release.set()
            await handler
            await drain_body_reads(driver)

    asyncio.run(scenario())

    assert list(driver._network_responses)[0]["body"] == "line one\n"


def test_a_finite_text_response_still_captures_its_body():
    driver = capturing_driver()
    response = FakeResponse("https://api.test/notes", "fetch",
                            headers={"content-type": "text/plain"}, body="hello there")

    capture(driver, response)

    assert response.reads == 1
    assert list(driver._network_responses)[0]["body"] == "hello there"


def test_a_body_that_never_arrives_is_cancelled_and_leaves_metadata_usable():
    driver = capturing_driver()
    response = BlockingResponse("https://api.test/hang", "fetch", headers={"content-type": "text/event-stream"})

    async def scenario():
        await driver._on_response(response)
        await body_read_started(response)
        # The response is usable by its status while its body read is still blocked.
        record = await driver._wait_for_network_response_async("hang", 1, body_ready=False)
        assert record["status"] == 200
        task = next(iter(driver._pending_body_reads))
        assert not task.done()
        driver.stop_network_capture()
        # Yield to the loop until the stop's cancellation has been delivered and the read has settled,
        # so this proves the stop cancelled it here rather than leaving it for asyncio.run's teardown.
        for _ in range(100):
            await asyncio.sleep(0)
            if task.done():
                break
        assert task.done()
        assert task.cancelled()
        assert driver._pending_body_reads == set()
        assert driver._capturing is False

    asyncio.run(scenario())


def test_a_transition_overlapping_the_publish_and_register_window_leaks_no_body_read():
    """A capture transition forced to wait for the handler's publish-and-register section cannot leave
    an old-generation read behind: the read it registered is swept, and its body never lands."""
    driver = capturing_driver()
    response = BlockingResponse("https://api.test/late", "fetch", body='{"late":true}')

    entered = threading.Event()
    proceed = threading.Event()
    transition_done = threading.Event()
    lock = _TransitionWindowLock(entered=entered, proceed=proceed, transition_done=transition_done, pause_on=2)
    driver._network_lock = lock
    driver._pending_body_reads = _RecordingSet()

    loop = _LoopThread()
    try:
        handler = loop.submit(driver._on_response(response))
        # The handler is now held inside its second critical section, the one that publishes the record
        # and registers the body read, with the lock in hand.
        assert entered.wait(timeout=5)

        transition = threading.Thread(target=driver.start_network_capture)
        transition.start()
        try:
            # The transition cannot complete its sweep while that section runs: it is forced to wait on
            # it, so it either runs before the section (the generation recheck then drops the response)
            # or after it, finding the registered read. This is the window the race lived in.
            assert lock.contended.wait(timeout=5)
        finally:
            proceed.set()
        transition.join(timeout=5)
        # The handler is held back after that section until the transition has swept and cancelled; let it
        # go now, which lets the lock's post-section hold outlast an old-generation read registered late.
        transition_done.set()
        handler.result(timeout=5)

        # The transition's sweep found the read the handler had just registered and cancelled it.
        assert len(driver._pending_body_reads.added) == 1
        task = driver._pending_body_reads.added[0]
        loop.run(_await_task(task))
        assert task.cancelled()
        assert set(driver._pending_body_reads) == set()
        assert driver._capturing is True
        assert list(driver._network_responses) == []
    finally:
        transition_done.set()
        loop.stop()

    # A new generation captures cleanly, and the abandoned body never enters it.
    capture(driver, FakeResponse("https://api.test/new", "fetch", body='{"new":true}'))
    records = list(driver._network_responses)
    assert [r["url"] for r in records] == ["https://api.test/new"]
    assert records[0]["body"] == '{"new":true}'


def test_a_stop_from_another_thread_cancels_a_pending_body_read():
    """A runner step stops the capture on its own thread while the body read lives on the loop, so the
    cancellation has to be delivered across threads for the read to end."""
    driver = capturing_driver()
    response = BlockingResponse("https://api.test/hang", "fetch", headers={"content-type": "text/event-stream"})

    loop = _LoopThread()
    try:
        loop.run(driver._on_response(response))
        task = loop.run(_pending_task(driver))
        assert not task.done()

        driver.stop_network_capture()

        loop.run(_await_task(task))
        assert task.cancelled()
        assert driver._pending_body_reads == set()
        assert driver._capturing is False
    finally:
        loop.stop()


def test_a_wait_for_the_body_times_out_distinctly_when_the_body_never_arrives():
    """A response that arrived but whose body never became ready is a distinct timeout, not "no response".

    This is the path a JSONPath assertion takes, since it asks the driver for a body-ready response.
    """
    driver = capturing_driver()
    response = BlockingResponse("https://api.test/hang", "fetch", headers={"content-type": "text/event-stream"})

    async def scenario():
        handler = asyncio.ensure_future(driver._on_response(response))
        await body_read_started(response)
        try:
            with pytest.raises(OpticsError) as caught:
                await driver._wait_for_network_response_async("hang", 0.2, body_ready=True)
            return caught.value
        finally:
            response.release.set()
            await handler
            await drain_body_reads(driver)

    error = asyncio.run(scenario())

    assert error.code == Code.E0401
    assert "arrived but its body was not read" in error.message


def test_a_response_arriving_after_the_deadline_is_never_returned():
    """A response stamped after the wait's deadline is not a match, whichever poll observes it.

    Without the arrival stamp the loop returns it on the first poll that finds it, past the deadline;
    the stamp is what keeps a late arrival out even though it is present for every poll.
    """
    driver = capturing_driver()

    async def scenario():
        loop = asyncio.get_running_loop()
        loop.time = _StepClock()
        # The wait's deadline is the clock read plus its timeout; this arrival is many steps past that,
        # so it is after the deadline though the record sits in the buffer for every poll.
        arrived_at = loop.time() + 100.0
        driver._network_responses.append({
            "url": "https://api.test/late", "method": "GET", "status": 200,
            "resource_type": "fetch", "headers": {}, "body": "{}",
            "_body_ready": True, "_arrived_at": arrived_at,
        })
        with pytest.raises(OpticsError) as caught:
            await driver._wait_for_network_response_async("late", 1, body_ready=False)
        return caught.value

    error = asyncio.run(scenario())

    assert error.code == Code.E0401
    assert "No network response matching" in error.message


def test_a_response_arriving_before_the_deadline_is_accepted_when_observed_late():
    """A response stamped before the deadline stays eligible when a later poll, running past it, finds it.

    The buffer starts empty, so the first poll finds nothing and the wait sleeps; the response is then
    delivered, stamped before the deadline, and a later poll that runs past the deadline finds it. A loop
    that tested the deadline before matching would reject it here; the match rests on the arrival stamp,
    not the poll timing.
    """
    driver = capturing_driver()

    async def scenario():
        loop = asyncio.get_running_loop()
        loop.time = _StepClock()
        # Stamped before the wait reads the clock for its deadline, so before it.
        on_time = {
            "url": "https://api.test/orders", "method": "GET", "status": 200,
            "resource_type": "fetch", "headers": {}, "body": '{"ok":true}',
            "_body_ready": True, "_arrived_at": loop.time(),
        }

        async def deliver():
            # Let the wait take its first poll -- empty, so it sleeps -- then deliver the response well
            # before that sleep ends. The next poll finds it, a step past the deadline.
            await asyncio.sleep(0)
            driver._network_responses.append(on_time)

        asyncio.ensure_future(deliver())
        # A timeout a little over one clock step lets the first poll sleep while the next step the finding
        # poll would read is already past the deadline.
        return await driver._wait_for_network_response_async("orders", 15, body_ready=True)

    found = asyncio.run(scenario())

    assert found["url"] == "https://api.test/orders"
    assert found["body"] == '{"ok":true}'
    # The arrival stamp stays internal, like the body-readiness marker.
    assert "_arrived_at" not in found


def test_a_status_only_wait_still_respects_url_matching():
    """Opting out of the body wait does not opt out of the URL match: a non-matching response is not returned."""
    driver = capturing_driver()
    capture(driver, FakeResponse("https://api.test/other", "fetch"))

    async def scenario():
        with pytest.raises(OpticsError) as caught:
            await driver._wait_for_network_response_async("orders", 0.2, body_ready=False)
        return caught.value

    error = asyncio.run(scenario())

    assert error.code == Code.E0401
    assert "No network response matching" in error.message
    assert "arrived but its body" not in error.message


def test_the_body_readiness_marker_is_not_exposed_on_a_pending_record():
    driver = capturing_driver()
    response = BlockingResponse("https://api.test/stream", "fetch", headers={"content-type": "text/event-stream"})

    async def scenario():
        handler = asyncio.ensure_future(driver._on_response(response))
        await body_read_started(response)
        try:
            # The record is handed out while its body read is still pending, and carries no marker.
            records = driver.network_responses("stream")
            assert records
            assert records[0]["body"] is None
            assert all("_body_ready" not in record for record in records)
        finally:
            response.release.set()
            await handler
            await drain_body_reads(driver)

    asyncio.run(scenario())


def test_a_stale_body_from_a_restarted_capture_never_reaches_the_new_generation():
    driver = capturing_driver()
    stale = BlockingResponse("https://api.test/old", "fetch", body='{"old":true}')

    async def scenario():
        handler = asyncio.ensure_future(driver._on_response(stale))
        await body_read_started(stale)
        driver.start_network_capture()
        # The restart discarded the old record and cancelled its read, so this body has nowhere to land.
        stale.release.set()
        await handler
        await drain_body_reads(driver)

    asyncio.run(scenario())
    assert list(driver._network_responses) == []

    capture(driver, FakeResponse("https://api.test/new", "fetch", body='{"new":true}'))
    records = list(driver._network_responses)
    assert [r["url"] for r in records] == ["https://api.test/new"]
    assert records[0]["body"] == '{"new":true}'


def test_the_body_readiness_marker_is_not_exposed_on_a_returned_record():
    driver = capturing_driver()
    capture(driver, FakeResponse("https://api.test/one", "fetch"))

    assert "_body_ready" not in driver.network_responses()[0]
    assert "_body_ready" not in driver.wait_for_network_response("one", 5)


def test_the_arrival_stamp_is_not_exposed_on_a_returned_record():
    driver = capturing_driver()
    capture(driver, FakeResponse("https://api.test/one", "fetch"))

    assert "_arrived_at" not in driver.network_responses()[0]
    assert "_arrived_at" not in driver.wait_for_network_response("one", 5)
