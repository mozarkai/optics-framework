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
    """The BiDi network module of a session: its handlers, intercepts, mocks, and bodies."""

    def __init__(self):
        import threading

        self.handlers = {}
        self.read = []
        self.dropped = []
        self.intercepts = []
        self.removed_intercepts = []
        self.provided = []
        self.continued = []
        self.intercept_calls = 0
        self.answered = threading.Event()

    def add_data_collector(self, data_types, max_encoded_data_size):
        return {"collector": "collector-1"}

    def add_event_handler(self, event, callback):
        self.handlers[event] = callback

    def add_intercept(self, phases=None, contexts=None, url_patterns=None):
        self.intercept_calls += 1
        intercept_id = f"intercept-{self.intercept_calls}"
        self.intercepts.append(intercept_id)
        return {"intercept": intercept_id}

    def remove_intercept(self, intercept):
        self.removed_intercepts.append(intercept)

    def provide_response(self, **kwargs):
        self.provided.append(kwargs)
        self.answered.set()

    def continue_request(self, **kwargs):
        self.continued.append(kwargs)
        self.answered.set()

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


def test_an_older_selenium_raises_e0105_naming_the_version_it_needs(monkeypatch):
    monkeypatch.setattr(selenium, "__version__", "4.49.0")
    source = BidiNetworkSource()
    source.attach(SimpleNamespace())

    with pytest.raises(OpticsError) as caught:
        source.wait("window", "/api/orders", None, None, 1)

    assert caught.value.code == Code.E0105
    assert "selenium 4.50 or later" in str(caught.value)
    assert "4.49.0 is installed" in str(caught.value)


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


def _start_capturing_selenium(monkeypatch, browser_name="chrome"):
    from optics_framework.common.config_handler import Config, ConfigHandler
    from optics_framework.common.eventSDK import EventSDK

    authenticators = []

    class _Browser:
        current_window_handle = "window"
        capabilities = {"browserName": browser_name, "webSocketUrl": "ws://127.0.0.1:9515/s1"}

        def __init__(self):
            self.session_id = "s1"
            self.window_handles = ["window", "tab2"]
            self.network = _Network()
            self.browsing_context = _Contexts()
            self.removed = []
            self.switch_to = SimpleNamespace(window=self._switch)

        def _switch(self, handle):
            self.current_window_handle = handle

        def execute_script(self, script):
            return time.time() * 1000

        def add_virtual_authenticator(self, options):
            self._authenticator_id = f"auth-{self.current_window_handle}"
            authenticators.append((self.current_window_handle, options.to_dict()))

        def remove_virtual_authenticator(self):
            self.removed.append((self.current_window_handle, getattr(self, "_authenticator_id", None)))

        def quit(self):
            pass

    browser = _Browser()
    monkeypatch.setattr("optics_framework.engines.drivers.selenium.webdriver.Remote", lambda **_: browser)
    caps = {"browserName": browser_name, "capture_responses": True}
    driver = SeleniumDriver({"capabilities": caps}, event_sdk=EventSDK(ConfigHandler(Config())))
    driver.start_session()
    return driver, browser, authenticators


def test_bidi_mock_answers_newest_matching_fetch_handles_preflight_and_waits_from_local_body(monkeypatch):
    driver, browser, _ = _start_capturing_selenium(monkeypatch)
    handlers = browser.network.handlers
    try:
        driver.mock_response("**/api/*", 200, "late", "text/plain")
        driver.mock_response("/api/orders", 503, '{"error": "down"}', "application/json")
        driver.mock_response("/api/orders", 503, '{"error": "newest"}', "application/json")
        assert browser.network.intercepts == ["intercept-1"]

        driver._network.action_started()
        browser.network.answered.clear()
        handlers["before_request_sent"]({**_sent("r-match"), "isBlocked": True})
        assert browser.network.answered.wait(timeout=2)
        reply = browser.network.provided[-1]
        assert reply["status_code"] == 503
        assert reply["reason_phrase"] == "Service Unavailable"
        assert base64.b64decode(reply["body"]["value"]) == b'{"error": "newest"}'

        # Mocked completion uses the recorded local bytes rather than BiDi getData.
        handlers["response_completed"](_completed("r-match", status=503))
        waited = driver.wait_for_response("/api/orders", None, None, 1)
        assert waited["status"] == 503
        assert waited["body"] == {"error": "newest"}
        assert "r-match" not in browser.network.read

        # Cross-origin preflight OPTIONS receives 204 CORS approval; non-fetch passes through via continue_request.
        browser.network.answered.clear()
        handlers["before_request_sent"]({
            "context": "window",
            "redirectCount": 0,
            "isBlocked": True,
            "request": {
                "request": "r-cors",
                "url": "http://localhost:8080/api/cross",
                "method": "OPTIONS",
                "goog:resourceType": "Preflight",
                "headers": [
                    {"name": "Origin", "value": {"type": "string", "value": "http://127.0.0.1:8080"}},
                    {"name": "Access-Control-Request-Method", "value": {"type": "string", "value": "POST"}},
                    {"name": "Access-Control-Request-Headers", "value": {"type": "string", "value": "content-type"}},
                ],
            },
        })
        assert browser.network.answered.wait(timeout=2)
        preflight = browser.network.provided[-1]
        preflight_headers = {h["name"]: h["value"]["value"] for h in preflight["headers"]}
        assert preflight["status_code"] == 204
        assert preflight_headers["Access-Control-Allow-Origin"] == "http://127.0.0.1:8080"
        assert preflight_headers["Access-Control-Allow-Methods"] == "POST"

        browser.network.answered.clear()
        handlers["before_request_sent"]({
            "context": "window",
            "redirectCount": 0,
            "isBlocked": True,
            "request": {"request": "r-doc", "url": "http://shop.test/index.html", "method": "GET", "goog:resourceType": "Document"},
        })
        assert browser.network.answered.wait(timeout=2)
        assert browser.network.continued == [{"request": "r-doc"}]

        driver.clear_mocks()
        assert browser.network.removed_intercepts == ["intercept-1"]
    finally:
        driver.terminate()


def test_bidi_execute_decodes_remote_values_from_script_execute():
    from optics_framework.engines.drivers.selenium_network import bidi_execute

    driver = SimpleNamespace(
        current_window_handle="w1",
        script=SimpleNamespace(execute=lambda fn: {"type": "number", "value": 7}),
    )
    assert bidi_execute(driver, "return 7") == 7


def test_selenium_mock_requires_capture_responses_and_session():
    driver = SeleniumDriver({"capabilities": {"browserName": "chrome"}}, event_sdk=MagicMock())
    assert driver.supports("mock_response") is False
    assert driver.supports("clear_mocks") is False
    with pytest.raises(OpticsError) as mock_err:
        driver.mock_response("/api/orders", 200, "{}", "application/json")
    with pytest.raises(OpticsError) as clear_err:
        driver.clear_mocks()
    assert (mock_err.value.code, clear_err.value.code) == (Code.E0105, Code.E0105)
    assert "capture_responses: true" in str(mock_err.value)

    cap_driver = SeleniumDriver({"capabilities": CAPTURING}, event_sdk=MagicMock())
    assert cap_driver.supports("mock_response") is True
    with pytest.raises(OpticsError) as unstarted:
        cap_driver.mock_response("/api/orders", 200, "{}", "application/json")
    assert unstarted.value.code == Code.E0102


@pytest.mark.parametrize("browser_name", ["chrome", "microsoftedge", "firefox"])
def test_selenium_virtual_authenticator_adds_ctap2_device_once_per_window_and_cleans_up(monkeypatch, browser_name):
    driver, browser, authenticators = _start_capturing_selenium(monkeypatch, browser_name=browser_name)
    assert driver.supports("use_virtual_authenticator") is True
    expected_opts = {
        "protocol": "ctap2",
        "transport": "internal",
        "hasResidentKey": True,
        "hasUserVerification": True,
        "isUserConsenting": True,
        "isUserVerified": True,
    }
    try:
        driver.use_virtual_authenticator()
        driver.use_virtual_authenticator()
        browser.switch_to.window("tab2")
        driver.use_virtual_authenticator()
        assert authenticators == [("window", expected_opts), ("tab2", expected_opts)]
    finally:
        driver.terminate()
    assert browser.removed == [("window", "auth-window"), ("tab2", "auth-tab2")]


def test_selenium_virtual_authenticator_rejects_unsupported_browsers_and_errors(monkeypatch):
    from selenium.common.exceptions import WebDriverException

    safari = SeleniumDriver({"capabilities": {"browserName": "safari"}}, event_sdk=MagicMock())
    assert safari.supports("use_virtual_authenticator") is False
    with pytest.raises(OpticsError) as err:
        safari.use_virtual_authenticator()
    assert err.value.code == Code.E0105

    driver, browser, _ = _start_capturing_selenium(monkeypatch, browser_name="chrome")
    monkeypatch.setattr(browser, "add_virtual_authenticator", MagicMock(side_effect=WebDriverException("unknown command: webauthn")))
    try:
        with pytest.raises(OpticsError) as unsupported:
            driver.use_virtual_authenticator()
        assert unsupported.value.code == Code.E0105
    finally:
        driver.terminate()
