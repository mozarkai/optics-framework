"""Tests for SeleniumDriver cross-driver parity: caption->field, viewport % taps, BiDi logs, and network capture."""

import base64
import threading
from types import SimpleNamespace

import pytest

pytest.importorskip("selenium")

from selenium.common.exceptions import WebDriverException  # noqa: E402
from selenium.webdriver.common.bidi import browsing_context as bidi_context  # noqa: E402
from selenium.webdriver.common.bidi import log as bidi_log  # noqa: E402
from selenium.webdriver.common.bidi import network as bidi_network  # noqa: E402

from optics_framework.common.config_handler import Config, ConfigHandler  # noqa: E402
from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.common.eventSDK import EventSDK  # noqa: E402
from optics_framework.common.session_logs import KEPT_RECORDS  # noqa: E402
from optics_framework.common.utils import SpecialKey  # noqa: E402
from optics_framework.engines.drivers.selenium import SeleniumDriver  # noqa: E402
from optics_framework.engines.elementsources.selenium_find_element import SeleniumFindElement  # noqa: E402

pytestmark = pytest.mark.white_box


class _FakeElement:
    def __init__(self, tag="input"):
        self.tag_name = tag
        self.cleared = 0
        self.sent: list[object] = []

    def clear(self):
        self.cleared += 1

    def send_keys(self, value):
        self.sent.append(value)


class _FakeNetwork:
    def __init__(self, body_map=None, get_data_hook=None):
        self.handlers: dict[str, list] = {}
        self.body_map = body_map or {}
        self.get_data_hook = get_data_hook

    def add_data_collector(self, **_kwargs):
        return {"collector": "col-1"}

    def add_event_handler(self, event, callback, contexts=None):
        self.handlers.setdefault(event, []).append(callback)
        return len(self.handlers[event])

    def get_data(self, data_type, collector, request):
        if self.get_data_hook is not None:
            return self.get_data_hook(request)
        return self.body_map.get(request)

    def emit(self, event, payload):
        for cb in self.handlers.get(event, []):
            cb(payload)


class _FakeLogModule:
    def __init__(self, sink, fail=False):
        self.sink = sink
        self.fail = fail

    def add_event_handler(self, event, callback, contexts=None):
        if self.fail:
            raise WebDriverException("BiDi log subscription failed")
        self.sink.append(callback)
        return len(self.sink)


class _FakeWebDriver:
    def __init__(self, browser="firefox", bidi=True, body_map=None, get_data_hook=None):
        self.capabilities = {"browserName": browser}
        if bidi:
            self.capabilities["webSocketUrl"] = "ws://127.0.0.1:9999/session"
        self.current_window_handle = "ctx-1"
        self.window_handles = ["ctx-1"]
        self.network = _FakeNetwork(body_map=body_map, get_data_hook=get_data_hook)
        self._websocket_connection = object() if bidi else None
        self.log_callbacks: list = []
        self.scripts: list[tuple[str, tuple]] = []
        self.field_resolution: dict | None = None
        self.viewport = {"width": 1200, "height": 800}
        self.found_elements: list = []

    def execute_script(self, script, *args):
        self.scripts.append((script, args))
        if "innerWidth" in script:
            return self.viewport
        if "el.closest" in script and self.field_resolution is not None:
            return self.field_resolution
        return None

    def find_elements(self, by, value):
        return list(self.found_elements)

    def get_window_size(self):
        return {"width": 9999, "height": 9999}

    def execute(self, command, params):
        raise WebDriverException("GET_LOG unsupported")

    def quit(self):
        pass


def _driver(browser="chrome", caps=None):
    base_caps = {"browserName": browser}
    if caps:
        base_caps.update(caps)
    return SeleniumDriver({"capabilities": base_caps}, event_sdk=EventSDK(ConfigHandler(Config())))


def test_press_percentage_coordinates_uses_viewport_repeats_and_shares_one_boundary():
    driver = _driver()
    fake = _FakeWebDriver(browser="chrome", bidi=False)
    driver.driver = fake
    captured: list[tuple[int, int, str | None]] = []
    action_calls: list[int] = []
    orig_started = driver._network.action_started

    def track_action():
        action_calls.append(1)
        orig_started()

    driver._network.action_started = track_action
    driver._press_coordinates_once = lambda x, y, event_name=None: captured.append((x, y, event_name))

    driver.press_percentage_coordinates(25.0, 50.0, repeat=3, event_name="tap_center")

    assert captured == [
        (300, 400, None),
        (300, 400, None),
        (300, 400, "tap_center"),
    ]
    assert len(action_calls) == 1


def test_enter_and_clear_text_resolve_caption_to_field():
    driver = _driver()
    fake = _FakeWebDriver(browser="chrome", bidi=False)
    caption = _FakeElement(tag="label")
    field = _FakeElement(tag="input")
    fake.field_resolution = {"field": field, "reason": "label", "text": "Email"}
    driver.driver = fake

    driver.enter_text_element(caption, "ava@example.com")
    driver.enter_text_element(caption, SpecialKey.ENTER)
    driver.clear_text_element(caption)

    assert caption.cleared == 0
    assert caption.sent == []
    assert field.cleared == 2
    assert field.sent[0] == "ava@example.com"


def test_selenium_find_element_warns_when_locator_is_ambiguous(caplog):
    driver = _driver()
    fake = _FakeWebDriver(browser="chrome", bidi=False)
    first, second = _FakeElement("button"), _FakeElement("button")
    fake.found_elements = [first, second]
    driver.driver = fake
    source = SeleniumFindElement(driver=driver)

    with caplog.at_level("WARNING"):
        located = source.locate("Submit", index=1)

    assert located is second
    assert any("matches 2 elements" in rec.message for rec in caplog.records)


def test_bidi_logs_work_across_browsers_and_bound_pending_buffer(monkeypatch):
    fake = _FakeWebDriver(browser="firefox", bidi=True)
    monkeypatch.setattr("optics_framework.engines.drivers.selenium.webdriver.Remote", lambda **_: fake)
    monkeypatch.setattr(bidi_log, "Log", lambda _conn: _FakeLogModule(fake.log_callbacks))

    driver = _driver(browser="firefox")
    driver.start_session()
    try:
        assert driver.supports("read_logs") is True
        for i in range(KEPT_RECORDS + 50):
            entry = bidi_log.ConsoleLogEntry(type_="console", level="warn", text=f"msg-{i}", timestamp=1_796_000_000_000)
            for cb in fake.log_callbacks:
                cb(entry)
        js_err = bidi_log.JavascriptLogEntry(type_="javascript", level="error", text="ReferenceError: x", timestamp=1_796_000_001_000)
        for cb in fake.log_callbacks:
            cb(js_err)

        records = driver.read_logs(since_last_call=True)
        assert len(records) == KEPT_RECORDS
        assert records[0]["message"] == "msg-51"
        assert (records[-1]["source"], records[-1]["level"], records[-1]["message"]) == (
            "pageerror", "error", "ReferenceError: x"
        )
        assert driver.read_logs(since_last_call=True) == []
    finally:
        driver.terminate()


def test_supports_read_logs_requires_active_subscription_after_startup(monkeypatch):
    fake = _FakeWebDriver(browser="firefox", bidi=True)
    monkeypatch.setattr("optics_framework.engines.drivers.selenium.webdriver.Remote", lambda **_: fake)
    monkeypatch.setattr(bidi_log, "Log", lambda _conn: _FakeLogModule(fake.log_callbacks, fail=True))

    driver = _driver(browser="firefox", caps={"webSocketUrl": True})
    assert driver.supports("read_logs") is True
    driver.start_session()
    try:
        assert driver.supports("read_logs") is False
    finally:
        driver.terminate()


def test_bidi_network_capture_handles_redirects_out_of_order_and_child_frames(monkeypatch):
    payload = base64.b64encode(b'{"orderId": 42}').decode("ascii")
    fake = _FakeWebDriver(
        browser="firefox",
        bidi=True,
        body_map={
            "req-2": {"bytes": {"type": "base64", "value": payload}},
            "req-3": {"bytes": {"type": "string", "value": '{"child": true}'}},
            "req-bad": {"invalid": True},
        },
    )
    monkeypatch.setattr("optics_framework.engines.drivers.selenium.webdriver.Remote", lambda **_: fake)
    monkeypatch.setattr(bidi_log, "Log", lambda _conn: _FakeLogModule(fake.log_callbacks))

    tree = [
        SimpleNamespace(
            context="ctx-1",
            children=[SimpleNamespace(context="iframe-1", children=[])],
        )
    ]
    monkeypatch.setattr(bidi_context, "BrowsingContext", lambda _conn: SimpleNamespace(get_tree=lambda: tree))

    driver = _driver(browser="firefox")
    driver.start_session()
    try:
        assert driver.supports("wait_for_response") is True
        # Stale request started before an action is ignored once the action runs.
        fake.network.emit(
            "before_request_sent",
            bidi_network.BeforeRequestSentParameters(
                context="ctx-1",
                request={"request": "req-1", "url": "https://app.test/api/orders", "method": "GET"},
            ),
        )
        driver.scroll("down")

        # Redirected final 200 (redirect_count=1) must keep its body; 302 itself is marked redirect.
        fake.network.emit(
            "before_request_sent",
            bidi_network.BeforeRequestSentParameters(
                context="ctx-1",
                request={"request": "req-redir", "url": "https://app.test/api/old", "method": "GET"},
            ),
        )
        fake.network.emit(
            "response_completed",
            bidi_network.ResponseCompletedParameters(
                context="ctx-1",
                request={"request": "req-redir", "url": "https://app.test/api/old", "method": "GET"},
                response={"url": "https://app.test/api/old", "status": 302, "headers": []},
            ),
        )
        redir_resp = driver.wait_for_response("/api/old", method="GET", status=302, timeout_s=2.0)
        assert redir_resp["reason"] == "redirect"

        fake.network.emit(
            "before_request_sent",
            bidi_network.BeforeRequestSentParameters(
                context="ctx-1",
                request={"request": "req-2", "url": "https://app.test/api/orders", "method": "POST"},
            ),
        )
        fake.network.emit(
            "response_completed",
            bidi_network.ResponseCompletedParameters(
                context="ctx-1",
                redirect_count=1,
                request={"request": "req-2", "url": "https://app.test/api/orders", "method": "POST"},
                response={
                    "url": "https://app.test/api/orders",
                    "status": 201,
                    "headers": [
                        {"name": "Content-Type", "value": {"type": "string", "value": "application/json"}},
                        {"name": "Set-Cookie", "value": {"type": "string", "value": "sid=secret"}},
                    ],
                },
            ),
        )
        matched = driver.wait_for_response("/api/orders", method="POST", status=None, timeout_s=2.0)
        assert matched["status"] == 201
        assert matched["body"] == {"orderId": 42}
        assert "reason" not in matched
        assert matched["headers"]["set-cookie"] == "***"

        # Out-of-order completion + child iframe context correlates and resolves to top-level ctx-1.
        fake.network.emit(
            "response_completed",
            bidi_network.ResponseCompletedParameters(
                context="iframe-1",
                request={"request": "req-3", "url": "https://app.test/api/child", "method": "GET"},
                response={
                    "url": "https://app.test/api/child",
                    "status": 200,
                    "headers": [{"name": "Content-Type", "value": {"type": "string", "value": "application/json"}}],
                },
            ),
        )
        fake.network.emit(
            "before_request_sent",
            bidi_network.BeforeRequestSentParameters(
                context="iframe-1",
                request={"request": "req-3", "url": "https://app.test/api/child", "method": "GET"},
            ),
        )
        child_resp = driver.wait_for_response("/api/child", method="GET", status=200, timeout_s=2.0)
        assert child_resp["body"] == {"child": True}

        # Invalid bytes envelope yields body=None with reason="unavailable".
        fake.network.emit(
            "before_request_sent",
            bidi_network.BeforeRequestSentParameters(
                context="ctx-1",
                request={"request": "req-bad", "url": "https://app.test/api/bad", "method": "GET"},
            ),
        )
        fake.network.emit(
            "response_completed",
            bidi_network.ResponseCompletedParameters(
                context="ctx-1",
                request={"request": "req-bad", "url": "https://app.test/api/bad", "method": "GET"},
                response={"url": "https://app.test/api/bad", "status": 200, "headers": []},
            ),
        )
        bad_resp = driver.wait_for_response("/api/bad", method="GET", status=200, timeout_s=2.0)
        assert bad_resp["body"] is None
        assert bad_resp["reason"] == "unavailable"
    finally:
        driver.terminate()


def test_stop_bidi_capture_cancels_inflight_read_and_restarts_cleanly(monkeypatch):
    entered = threading.Event()
    release = threading.Event()

    def slow_get_data(_request_id):
        entered.set()
        release.wait(timeout=2.0)
        return {"bytes": {"type": "string", "value": "{}"}}

    fake1 = _FakeWebDriver(browser="firefox", bidi=True, get_data_hook=slow_get_data)
    payload2 = base64.b64encode(b'{"restarted": true}').decode("ascii")
    fake2 = _FakeWebDriver(browser="firefox", bidi=True, body_map={"req-next": {"bytes": {"type": "base64", "value": payload2}}})
    sessions = iter([fake1, fake2])
    monkeypatch.setattr("optics_framework.engines.drivers.selenium.webdriver.Remote", lambda **_: next(sessions))
    monkeypatch.setattr(bidi_log, "Log", lambda _conn: _FakeLogModule([]))

    driver = _driver(browser="firefox")
    driver.start_session()
    fake1.network.emit(
        "before_request_sent",
        bidi_network.BeforeRequestSentParameters(
            context="ctx-1",
            request={"request": "req-slow", "url": "https://app.test/api/slow", "method": "GET"},
        ),
    )
    fake1.network.emit(
        "response_completed",
        bidi_network.ResponseCompletedParameters(
            context="ctx-1",
            request={"request": "req-slow", "url": "https://app.test/api/slow", "method": "GET"},
            response={"url": "https://app.test/api/slow", "status": 200, "headers": []},
        ),
    )
    assert entered.wait(timeout=2.0)
    release.set()
    driver.terminate()

    driver.start_session()
    try:
        fake2.network.emit(
            "before_request_sent",
            bidi_network.BeforeRequestSentParameters(
                context="ctx-1",
                request={"request": "req-next", "url": "https://app.test/api/next", "method": "GET"},
            ),
        )
        fake2.network.emit(
            "response_completed",
            bidi_network.ResponseCompletedParameters(
                context="ctx-1",
                request={"request": "req-next", "url": "https://app.test/api/next", "method": "GET"},
                response={
                    "url": "https://app.test/api/next",
                    "status": 200,
                    "headers": [{"name": "Content-Type", "value": {"type": "string", "value": "application/json"}}],
                },
            ),
        )
        res = driver.wait_for_response("/api/next", method="GET", status=200, timeout_s=2.0)
        assert res["body"] == {"restarted": True}
    finally:
        driver.terminate()


def test_wait_for_response_without_bidi_raises_e0105():
    driver = _driver(browser="chrome", caps={"webSocketUrl": False})
    driver.driver = SimpleNamespace(capabilities={"browserName": "chrome"})

    assert driver.supports("wait_for_response") is False
    with pytest.raises(OpticsError) as exc:
        driver.wait_for_response("/api/orders", None, None, 1.0)
    assert exc.value.code == Code.E0105
