"""The Selenium driver's WebDriver BiDi source for Wait For Response, without a browser."""
import base64
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("selenium")

import selenium  # noqa: E402

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.engines.drivers import selenium_network  # noqa: E402
from optics_framework.engines.drivers.selenium import SeleniumDriver  # noqa: E402
from optics_framework.engines.drivers.selenium_network import (  # noqa: E402
    BidiNetworkSource,
    _headers,
    _is_fetch_or_xhr,
    has_bidi_network,
)

ORDERS = "http://shop.test/api/orders"
CAPTURING = {"browserName": "chrome", "capture_responses": True}


@pytest.fixture(autouse=True)
def _capturing_selenium(monkeypatch):
    """The fake session sends its events as dicts, so the installed Selenium's event classes play no part."""
    monkeypatch.setattr(selenium, "__version__", "4.51.0")


class _Network:
    """The BiDi network module of a session: its handlers, and the bodies the source read or let go."""

    def __init__(self):
        self.handlers = {}
        self.read = []
        self.dropped = []

    def add_data_collector(self, data_types, max_encoded_data_size):
        return {"collector": "collector-1"}

    def add_event_handler(self, event, callback):
        self.handlers[event] = callback

    def get_data(self, data_type, collector, request, disown):
        self.read.append(request)
        return {"bytes": {"type": "base64", "value": base64.b64encode(b'{"n": 1}').decode()}}

    def disown_data(self, data_type, collector, request):
        self.dropped.append(request)


class _Contexts:
    def __init__(self):
        self.handlers = {}
        self.events_before_reply = []

    def add_event_handler(self, event, callback):
        self.handlers[event] = callback

    def get_tree(self, max_depth=None):
        """The browser sends the events it had before its reply."""
        while self.events_before_reply:
            self.events_before_reply.pop(0)()
        return {"contexts": []}


@pytest.fixture
def session():
    driver = SimpleNamespace(
        network=_Network(), browsing_context=_Contexts(), current_window_handle="window",
        capabilities={"webSocketUrl": "ws://127.0.0.1:9515/session/1"},
        execute_script=lambda script: time.time() * 1000,  # the browser's Date.now(), on this machine's clock
    )
    source = BidiNetworkSource()
    source.attach(driver)
    yield source, driver
    source.detach()


def _request(request_id, url=ORDERS, **fields):
    return {"request": request_id, "url": url, "method": "GET", "goog:resourceType": "Fetch", **fields}


def _sent(request_id, context="window", **fields):
    return {"context": context, "redirectCount": 0, "request": _request(request_id, **fields)}


def _completed(request_id, context="window", status=200, **fields):
    headers = [{"name": "Content-Type", "value": {"type": "string", "value": "application/json"}}]
    return {**_sent(request_id, context, **fields), "response": {"url": ORDERS, "status": status, "headers": headers}}


def test_a_completion_handled_before_its_start_is_still_captured(session):
    source, driver = session
    handlers = driver.network.handlers
    source.capture.action_started()
    # Selenium runs each event's callback on a thread of its own, so the two can arrive in either order.
    handlers["response_completed"](_completed("r1"))
    handlers["before_request_sent"](_sent("r1"))

    response = source.wait("window", "/api/orders", None, None, 2)

    assert (response["status"], response["body"]) == (200, {"n": 1})
    assert driver.network.read == ["r1"]


def test_a_document_that_leaves_ends_only_the_answers_it_had_begun_to_get(session):
    source, driver = session
    handlers = driver.network.handlers
    source.capture.action_started()
    # The next document's request comes first here: Selenium hands each event to a thread of its own.
    for request_id, status, stamp in (("login", 200, 1000), ("next page", 201, 3000)):
        handlers["before_request_sent"](_sent(request_id))
        handlers["response_started"]({**_completed(request_id, status=status), "timestamp": stamp})
    handlers["before_request_sent"](_sent("cancelled"))
    handlers["response_started"]({**_completed("cancelled"), "timestamp": 1500})
    handlers["fetch_error"](_sent("cancelled"))
    handlers["before_request_sent"](_sent("unanswered"))
    driver.browsing_context.handlers["navigation_committed"]({"context": "window", "timestamp": 2000})

    login = source.wait("window", "/api/orders", None, None, 2)
    assert (login["status"], login["body"], login["reason"]) == (200, None, "unavailable")
    with pytest.raises(OpticsError):
        source.wait("window", "/api/orders", None, None, 0.2)
    handlers["response_completed"](_completed("next page", status=201))
    assert source.wait("window", "/api/orders", None, None, 2)["body"] == {"n": 1}
    assert driver.network.read == ["next page"]


def test_events_that_come_just_after_the_page_left_still_count(session):
    source, driver = session
    handlers = driver.network.handlers
    source.capture.action_started()
    handlers["before_request_sent"](_sent("cancelled"))
    for request_id, status, stamp in (("cancelled", 200, 1000), ("login", 201, 1500)):
        handlers["response_started"]({**_completed(request_id, status=status), "timestamp": stamp})
    driver.browsing_context.handlers["navigation_committed"]({"context": "window", "timestamp": 2000})
    # Selenium hands each event to a thread of its own, so these two can come after it.
    handlers["fetch_error"](_sent("cancelled"))
    handlers["before_request_sent"](_sent("login"))

    assert source.wait("window", "/api/orders", None, None, 2)["status"] == 201
    with pytest.raises(OpticsError):
        source.wait("window", "/api/orders", None, None, 0.2)


def test_a_browser_that_does_not_report_navigations_still_captures(monkeypatch):
    contexts = _Contexts()

    def add_event_handler(event, callback):
        if event == "navigation_committed":
            raise ValueError(f"unknown event {event}")
        contexts.handlers[event] = callback

    monkeypatch.setattr(contexts, "add_event_handler", add_event_handler)
    driver = SimpleNamespace(
        network=_Network(), browsing_context=contexts, current_window_handle="window",
        capabilities={"webSocketUrl": "ws://127.0.0.1:9515/session/1"}, execute_script=lambda script: time.time() * 1000,
    )
    source = BidiNetworkSource()
    source.attach(driver)
    driver.network.handlers["before_request_sent"](_sent("r1"))
    driver.network.handlers["response_completed"](_completed("r1"))

    assert source.wait("window", "/api/orders", None, None, 2)["body"] == {"n": 1}
    source.detach()


def test_an_action_waits_for_the_events_the_browser_sent_before_it(session):
    source, driver = session
    handlers = driver.network.handlers
    # The last action's request is still on its way to Selenium when the next action begins.
    on_the_way = [
        lambda: handlers["before_request_sent"](_sent("r1")),
        lambda: handlers["response_completed"](_completed("r1")),
    ]
    driver.browsing_context.events_before_reply = on_the_way
    source.action_started()
    for arrive in on_the_way:  # what no round trip waited for comes after the cut-off
        arrive()

    with pytest.raises(OpticsError) as caught:
        source.wait("window", "/api/orders", None, None, 0.3)
    assert caught.value.code == Code.E0401


@pytest.mark.parametrize(("stamped_s", "claimed"), [(-1, False), (1, True)], ids=["before the action", "after it"])
def test_the_browsers_stamp_decides_whether_a_late_request_counts(session, stamped_s, claimed):
    source, driver = session
    handlers = driver.network.handlers
    stamp = time.time() * 1000 + stamped_s * 1000
    source.action_started()
    # Chrome stamps a request when the page makes it, and its events can come after the next action began.
    handlers["before_request_sent"]({**_sent("r1"), "timestamp": stamp})
    handlers["response_completed"]({**_completed("r1"), "timestamp": stamp + 5})

    if claimed:
        assert source.wait("window", "/api/orders", None, None, 2)["body"] == {"n": 1}
    else:
        with pytest.raises(OpticsError) as caught:
            source.wait("window", "/api/orders", None, None, 0.3)
        assert caught.value.code == Code.E0401
        # Reported like a request whose events came before the action: seen, but no wait claims it.
        assert f"other responses: GET 200 {ORDERS}." in str(caught.value)


def test_a_request_the_action_made_counts_on_a_clock_that_ticks_every_15_ms(monkeypatch):
    """A wall clock that reads the time as of its last 15.625 ms tick, as time.time() does on Windows before 3.13."""
    tick_s = 0.015625
    now_s = [1000 * tick_s - 0.0001]  # the clock is read just before a tick, so the reading lags by almost one
    monkeypatch.setattr(selenium_network, "_wall_ms", lambda: now_s[0] // tick_s * tick_s * 1000)
    monkeypatch.setattr(selenium_network, "_wall_resolution_ms", lambda: tick_s * 1000)
    driver = SimpleNamespace(
        network=_Network(), browsing_context=_Contexts(), current_window_handle="window",
        capabilities={"webSocketUrl": "ws://127.0.0.1:9515/session/1"}, execute_script=lambda script: now_s[0] * 1000,
    )
    source = BidiNetworkSource()
    source.attach(driver)
    try:
        now_s[0] = 1001 * tick_s + 0.0001  # the action begins just after the next tick
        source.action_started()
        stamp = now_s[0] * 1000 + 3  # and the page makes its request 3 ms later
        driver.network.handlers["before_request_sent"]({**_sent("r1"), "timestamp": stamp})
        driver.network.handlers["response_completed"]({**_completed("r1"), "timestamp": stamp + 5})

        assert source.wait("window", "/api/orders", None, None, 2)["body"] == {"n": 1}
    finally:
        source.detach()


@pytest.mark.parametrize("round_trips", [
    pytest.param([80, 2, 2, 2, 2], id="one is slow"),
    pytest.param([2, RuntimeError("the page is loading")], id="one fails"),
])
def test_one_bad_reading_of_the_browsers_clock_does_not_let_an_earlier_request_count(monkeypatch, round_trips):
    now_ms, took_ms = [1_000_000.0], iter(round_trips)

    def browser_clock(script):
        read, took = now_ms[0], next(took_ms)
        if isinstance(took, Exception):
            raise took
        now_ms[0] += took
        return read

    monkeypatch.setattr(selenium_network, "_wall_ms", lambda: now_ms[0])
    monkeypatch.setattr(selenium_network, "_wall_resolution_ms", lambda: 0)
    driver = SimpleNamespace(
        network=_Network(), browsing_context=_Contexts(), current_window_handle="window",
        capabilities={"webSocketUrl": "ws://127.0.0.1:9515/session/1"}, execute_script=browser_clock,
    )
    source = BidiNetworkSource()
    source.attach(driver)
    try:
        stamp = now_ms[0]
        now_ms[0] += 20
        source.action_started()  # 20 ms after the request, whose events come later still
        driver.network.handlers["before_request_sent"]({**_sent("r1"), "timestamp": stamp})
        driver.network.handlers["response_completed"]({**_completed("r1"), "timestamp": stamp + 5})

        with pytest.raises(OpticsError) as caught:
            source.wait("window", "/api/orders", None, None, 0.3)
        assert caught.value.code == Code.E0401
    finally:
        source.detach()


def test_a_frames_request_counts_for_its_window(session):
    source, driver = session
    driver.browsing_context.handlers["context_created"]({"context": "frame", "parent": "window"})
    source.capture.action_started()
    driver.network.handlers["before_request_sent"](_sent("r1", context="frame"))
    driver.network.handlers["response_completed"](_completed("r1", context="frame"))

    assert source.wait("window", "/api/orders", None, None, 2)["body"] == {"n": 1}


def test_a_page_load_is_not_captured_and_its_body_is_let_go(session):
    source, driver = session
    source.capture.action_started()
    page = {"goog:resourceType": "Document"}
    driver.network.handlers["before_request_sent"](_sent("r1", **page))
    driver.network.handlers["response_completed"](_completed("r1", **page))

    with pytest.raises(OpticsError) as caught:
        source.wait("window", "/api/orders", None, None, 0.3)

    assert caught.value.code == Code.E0401
    assert driver.network.dropped == ["r1"]


def test_a_closed_window_drops_its_responses(session):
    source, driver = session
    driver.browsing_context.handlers["context_created"]({"context": "tab", "parent": None})
    source.capture.action_started()
    driver.network.handlers["before_request_sent"](_sent("r1", context="tab"))
    driver.browsing_context.handlers["context_destroyed"]({"context": "tab", "parent": None})
    driver.network.handlers["response_completed"](_completed("r1", context="tab"))

    with pytest.raises(OpticsError):
        source.wait("tab", "/api/orders", None, None, 0.3)
    assert driver.network.dropped == ["r1"]


@pytest.mark.parametrize(("request_fields", "captured"), [
    ({"goog:resourceType": "Fetch"}, True),
    ({"goog:resourceType": "XHR"}, True),
    ({"goog:resourceType": "EventSource", "destination": ""}, False),
    ({"goog:resourceType": "Ping", "destination": "", "initiatorType": "fetch"}, False),
    # Firefox has no resource type: fetch() and XMLHttpRequest have an empty destination.
    ({"destination": "", "initiatorType": "fetch"}, True),
    ({"destination": "", "initiatorType": "xmlhttprequest"}, True),
    ({"destination": "", "initiatorType": "beacon"}, False),
    ({"destination": "document", "initiatorType": None}, False),
], ids=["chrome fetch", "chrome xhr", "chrome event source", "chrome beacon", "firefox fetch", "firefox xhr",
        "firefox beacon", "firefox page"])
def test_only_fetch_and_xhr_requests_are_captured(request_fields, captured):
    assert _is_fetch_or_xhr(request_fields) is captured


def test_header_names_are_lowercased_and_repeated_headers_joined():
    response = {"headers": [
        {"name": "Content-Type", "value": {"type": "string", "value": "application/json"}},
        {"name": "Vary", "value": {"type": "string", "value": "Accept"}},
        {"name": "vary", "value": {"type": "base64", "value": base64.b64encode(b"Origin").decode()}},
    ]}

    assert _headers(response) == {"content-type": "application/json", "vary": "Accept, Origin"}


@pytest.mark.parametrize(("version", "supported"), [("4.49.0", False), ("4.50.0", True), ("4.51.0", True)])
def test_bidi_network_needs_selenium_4_50(monkeypatch, version, supported):
    monkeypatch.setattr(selenium, "__version__", version)
    driver = SeleniumDriver({"capabilities": CAPTURING}, event_sdk=MagicMock())

    assert has_bidi_network() is supported
    assert driver.supports("wait_for_response") is supported
    assert driver._get_browser_options("chrome").enable_bidi is supported


def test_a_server_without_bidi_raises_e0105_and_is_not_offered():
    from selenium.common.exceptions import WebDriverException

    class _ClassicOnly:
        current_window_handle = "window"
        capabilities: dict = {}

        @property
        def network(self):
            raise WebDriverException("Unable to find url to connect to from capabilities")

    driver = SeleniumDriver({"capabilities": CAPTURING}, event_sdk=MagicMock())
    driver.driver = _ClassicOnly()
    driver._network_source.attach(driver.driver)

    assert driver.supports("wait_for_response") is False
    with pytest.raises(OpticsError) as caught:
        driver.wait_for_response("/api/orders", None, None, 1)
    assert caught.value.code == Code.E0105
    assert "WebDriver BiDi" in str(caught.value)


def test_a_remote_caller_never_connects_to_a_private_bidi_url_its_server_hands_back(monkeypatch):
    """The server picks webSocketUrl, so a public WebDriver server could point Optics at the cloud metadata host."""
    from optics_framework.common.config_handler import Config, ConfigHandler
    from optics_framework.common.eventSDK import EventSDK

    connected = []

    class _Session:
        session_id = "s1"
        current_window_handle = "window"
        capabilities = {"browserName": "chrome", "webSocketUrl": "ws://169.254.169.254/session/s1/se/bidi"}

        @property
        def network(self):
            connected.append(self.capabilities["webSocketUrl"])
            return _Network()

    monkeypatch.setenv("OPTICS_DRIVER_ALLOWED_HOSTS", "grid.test:4444")
    monkeypatch.setattr("optics_framework.engines.drivers.selenium.webdriver.Remote", lambda **_: _Session())
    driver = SeleniumDriver({"url": "http://grid.test:4444/wd/hub", "capabilities": CAPTURING},
                            event_sdk=EventSDK(ConfigHandler(Config(remote_caller=True))))
    driver.start_session()

    with pytest.raises(OpticsError) as caught:
        driver.wait_for_response("/api/orders", None, None, 1)
    assert (connected, caught.value.code, driver.supports("wait_for_response")) == ([], Code.E0105, False)
    assert "169.254.169.254" in str(caught.value)


def test_each_isolated_case_stops_the_capture_of_the_session_it_ends(monkeypatch):
    """case_isolation quits the session before each test case; the capture of the old one must not outlive it."""
    import threading

    from optics_framework.common.config_handler import Config, ConfigHandler
    from optics_framework.common.eventSDK import EventSDK

    def session():
        return SimpleNamespace(
            session_id="s1", current_window_handle="window", network=_Network(), browsing_context=_Contexts(),
            capabilities={"browserName": "chrome", "webSocketUrl": "ws://127.0.0.1:9515/session/s1"},
            execute_script=lambda script: time.time() * 1000, quit=lambda: None,
        )

    monkeypatch.setattr("optics_framework.engines.drivers.selenium.webdriver.Remote", lambda **_: session())
    driver = SeleniumDriver({"capabilities": CAPTURING}, event_sdk=EventSDK(ConfigHandler(Config())))
    for _ in range(3):
        driver.start_isolated_case()
    capturing = [thread for thread in threading.enumerate() if thread.name == "optics-selenium-network"]
    driver.terminate()

    assert len(capturing) == 1
    assert not any(thread.name == "optics-selenium-network" for thread in threading.enumerate())


@pytest.mark.parametrize("act", [
    lambda driver: driver.set_network("offline"),
    lambda driver: driver.long_press((5, 5), 0),
    lambda driver: driver.drag((5, 5), (9, 9)),
], ids=["set network", "long press", "drag"])
def test_an_action_that_can_send_a_request_makes_earlier_requests_stale(monkeypatch, act):
    from optics_framework.common.config_handler import Config, ConfigHandler
    from optics_framework.common.eventSDK import EventSDK

    browser = SimpleNamespace(
        session_id="s1", current_window_handle="window", window_handles=["window"], network=_Network(),
        browsing_context=_Contexts(), capabilities={"browserName": "chrome", "webSocketUrl": "ws://127.0.0.1:9515/s1"},
        execute_script=lambda script: time.time() * 1000, execute=lambda *args, **kwargs: {"value": None},
        quit=lambda: None,
    )
    browser.w3c = True
    monkeypatch.setattr("optics_framework.engines.drivers.selenium.webdriver.Remote", lambda **_: browser)
    driver = SeleniumDriver({"capabilities": CAPTURING}, event_sdk=EventSDK(ConfigHandler(Config())))
    driver.start_session()
    handlers = browser.network.handlers
    try:
        handlers["before_request_sent"](_sent("r1"))
        act(driver)
        handlers["response_completed"](_completed("r1"))
        with pytest.raises(OpticsError) as caught:
            driver.wait_for_response("/api/orders", None, None, 0.3)
    finally:
        driver.terminate()
    assert caught.value.code == Code.E0401
