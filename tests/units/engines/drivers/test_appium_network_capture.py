"""Android Chrome/WebView network response capture through the Appium driver."""
from base64 import b64encode
import json
import time
from xml.etree import ElementTree

from appium import webdriver as appium_webdriver
import pytest
from selenium.common.exceptions import InvalidSessionIdException, WebDriverException
from urllib3.exceptions import ReadTimeoutError, TimeoutError as HTTPTimeout

from optics_framework.api.action_keyword import ActionKeyword
from optics_framework.common.agent_core import runs_on
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.network_capture import BODY_LIMIT
from optics_framework.engines.drivers.appium import _command_executor_and_config
from optics_framework.engines.drivers.appium_network import command_deadline
from optics_framework.helper.execute import run_project
from optics_framework.optics import Optics
from tests.units.fake_appium import AppiumServer, appium_driver, started_driver

ANDROID = {
    "platformName": "Android",
    "appium:automationName": "UiAutomator2",
    "appium:appPackage": "org.optics.checkout",
}
IOS = {"platformName": "iOS", "appium:automationName": "XCUITest", "appium:bundleId": "org.optics.checkout"}


def _cdp_record(webview: str, method: str, params: dict) -> dict:
    return {"message": json.dumps({"webview": webview, "message": {"method": method, "params": params}})}


class FakeChromeDriver:
    """Appium + ChromeDriver state for Android web-context performance logs and CDP calls."""

    def __init__(self, *, webview: str = "tab-1", context: str = "WEBVIEW_org.optics.checkout") -> None:
        self.webview = webview
        self.context_name = context
        self.current_context = "NATIVE_APP"
        self.timestamp = 100.0
        self.perf_batches: list[list[dict]] = []
        self.bodies: dict[str, dict | Exception] = {}
        self.cdp_calls: list[tuple[str, dict]] = []
        self.has_web = True
        self.log_error: Exception | None = None
        self.context_error: Exception | None = None
        self.native_restore_error: Exception | None = None
        self.started_caps: list[dict] = []

    def push_events(self, *events: tuple[str, dict], webview: str | None = None) -> None:
        target = self.webview if webview is None else webview
        self.perf_batches.append([_cdp_record(target, method, params) for method, params in events])

    def _on_new_session(self, caps):
        self.started_caps.append(dict(caps))
        return None

    def _on_get_contexts(self, _args=None):
        if not self.has_web:
            return []
        return [{
            "webviewName": self.context_name,
            "info": {"Android-Package": "org.optics.checkout"},
            "pages": [{"url": "http://127.0.0.1/checkout", "description": '{"attached": true}'}],
        }]

    def _on_context(self, name):
        if name == "NATIVE_APP" and self.native_restore_error is not None:
            raise self.native_restore_error
        if name != "NATIVE_APP" and self.context_error is not None:
            raise self.context_error
        self.current_context = name

    def _on_cdp(self, params):
        cmd, cmd_params = params["cmd"], params.get("params", {})
        self.cdp_calls.append((cmd, cmd_params))
        if cmd == "Performance.getMetrics":
            return {"value": {"metrics": [{"name": "Timestamp", "value": self.timestamp}]}}
        if cmd == "Network.getResponseBody":
            reply = self.bodies.get(cmd_params["requestId"])
            if isinstance(reply, Exception):
                raise reply
            if reply is None:
                raise WebDriverException("No resource with given identifier found")
            return {"value": reply}
        return {"value": {}}

    def _on_get_log(self, params):
        if params["type"] != "performance":
            return {"value": []}
        if self.log_error is not None:
            raise self.log_error
        return {"value": self.perf_batches.pop(0) if self.perf_batches else []}

    def build_server(self) -> AppiumServer:
        return AppiumServer({
            "new_session": self._on_new_session,
            "mobile: getContexts": self._on_get_contexts,
            "context": self._on_context,
            "current_context": lambda: self.current_context,
            "contexts": lambda: ["NATIVE_APP", self.context_name] if self.has_web else ["NATIVE_APP"],
            "window_handles": lambda: [self.webview],
            "current_window_handle": lambda: self.webview,
            "opticsExecuteCdp": self._on_cdp,
            "getLog": self._on_get_log,
        })


def _optics_session(monkeypatch, tmp_path, fake: FakeChromeDriver, capabilities: dict) -> Optics:
    monkeypatch.setattr(appium_webdriver, "Remote", fake.build_server().remote)
    optics = Optics()
    optics.setup(config={
        "driver_sources": [{"appium": {"enabled": True, "url": "http://appium.test:4723", "capabilities": capabilities}}],
        "elements_sources": [{"appium_find_element": {"enabled": True}}],
        "execution_output_path": str(tmp_path),
    })
    optics.launch_app()
    return optics


def _fetch_events(
    req_id: str, url: str, *, method: str = "POST", status: int = 200,
    stamp: float = 101.0, headers: dict | None = None, data_len: int = 32,
) -> list[tuple[str, dict]]:
    return [
        ("Network.requestWillBeSent", {
            "requestId": req_id, "type": "Fetch", "timestamp": stamp, "request": {"method": method},
        }),
        ("Network.responseReceived", {
            "requestId": req_id,
            "response": {"url": url, "status": status, "headers": headers or {"Content-Type": "application/json"}},
        }),
        ("Network.dataReceived", {"requestId": req_id, "dataLength": data_len}),
        ("Network.loadingFinished", {"requestId": req_id}),
    ]


def _stream_event(req_id: str, data: str, *, name: str = "message", event_id: str = "", stamp: float = 101.0) -> tuple[str, dict]:
    return ("Network.eventSourceMessageReceived", {
        "requestId": req_id, "timestamp": stamp, "eventName": name, "eventId": event_id, "data": data,
    })


@pytest.mark.parametrize(
    ("caps", "supported", "error_fragment", "forbid_fragment"),
    [
        pytest.param({**ANDROID, "capture_responses": True}, True, None, None, id="android_enabled"),
        pytest.param(ANDROID, False, "capture_responses: true", None, id="android_default_off"),
        pytest.param({**IOS, "capture_responses": True}, False, "debuggable Android", "capture_responses: true", id="ios_unsupported"),
        pytest.param(
            {**ANDROID, "capture_responses": True, "appium:recreateChromeDriverSessions": True},
            False, "recreateChromeDriverSessions", None, id="recreate_chromedriver_disables",
        ),
    ],
)
def test_capture_capability_gating_and_mcp_support(monkeypatch, caps, supported, error_fragment, forbid_fragment):
    fake = FakeChromeDriver()
    driver = started_driver(monkeypatch, fake.build_server(), caps)
    assert driver.supports("wait_for_response") is supported
    assert runs_on(ActionKeyword.wait_for_response, driver.supports) is supported
    if not supported:
        with pytest.raises(OpticsError) as caught:
            driver.wait_for_response("/api/orders", None, None, 1.0)
        assert caught.value.code == Code.E0105
        assert error_fragment in str(caught.value)
        if forbid_fragment:
            assert forbid_fragment not in str(caught.value)
        if caps.get("appium:recreateChromeDriverSessions"):
            assert "appium:chromeLoggingPrefs" not in fake.started_caps[0]


def test_capture_capability_validation_and_performance_log_merge(monkeypatch):
    server = AppiumServer()
    bad_caps = {**ANDROID, "capture_responses": "yes"}
    with pytest.raises(OpticsError) as bad:
        appium_driver(monkeypatch, server, bad_caps)
    assert bad.value.code == Code.E0501

    fake = FakeChromeDriver()
    mixed_caps = {
        "PlatformName": "Android",
        "appium:automationName": "UiAutomator2",
        "appium:appPackage": "org.optics.checkout",
        "capture_responses": True,
        "chromeLoggingPrefs": {"browser": "WARNING"},
        "appium:chromeLoggingPrefs": {"driver": "INFO"},
    }
    started_driver(monkeypatch, fake.build_server(), mixed_caps)
    wire = fake.started_caps[0]
    assert "capture_responses" not in wire
    assert wire["appium:chromeLoggingPrefs"] == {"browser": "WARNING", "driver": "INFO", "performance": "ALL"}


def test_android_checkout_journey_claims_fresh_responses_and_redacts_secrets(monkeypatch, tmp_path):
    fake = FakeChromeDriver()
    optics = _optics_session(monkeypatch, tmp_path, fake, {**ANDROID, "capture_responses": True})
    secret = "tok-synth-98765"
    optics.add_element("checkout_token", f"@:{secret}")

    # Pre-action batch drained during arm() plus a stale request that started before cutoff and finished after tap.
    fake.push_events(*_fetch_events("pre-drain", "http://127.0.0.1/api/orders", stamp=90.0))
    optics.press_by_coordinates("100", "200")
    assert fake.current_context == "NATIVE_APP"

    encoded_ok = b64encode(b'{"accepted": true, "decision": "order accepted"}').decode("ascii")
    fake.bodies["fresh-ok"] = {"body": encoded_ok, "base64Encoded": True}
    fake.bodies["fresh-409"] = {
        "body": json.dumps({"accepted": False, "decision": "stock rejected", "access_token": secret}),
        "base64Encoded": False,
    }
    fake.push_events(
        *_fetch_events("stale-1", "http://127.0.0.1/api/orders", stamp=100.0),
        *_fetch_events(
            "fresh-ok", "http://127.0.0.1/api/orders?run=1", status=200, stamp=100.5,
            headers={"Content-Type": "application/json", "Set-Cookie": "sid=secret-cookie"},
        ),
        *_fetch_events("fresh-409", "http://127.0.0.1/api/orders?run=2", status=409, stamp=100.8),
    )

    accepted = optics.wait_for_response("/api/orders", method="POST", status="200", timeout="1")
    assert accepted["body"] == {"accepted": True, "decision": "order accepted"}
    assert accepted["headers"]["set-cookie"] == "***"
    assert fake.current_context == "NATIVE_APP"

    with pytest.raises(OpticsError, match="stock rejected") as rejected:
        optics.wait_for_response(
            "/api/orders", method="POST", status="409", path="$",
            condition="$['decision'] == 'order accepted'", timeout="1",
        )
    assert rejected.value.code == Code.E0401
    assert secret not in str(rejected.value)

    # Zero-second wait drains once and fails immediately when nothing remains unclaimed.
    with pytest.raises(OpticsError) as empty_wait:
        optics.wait_for_response("/api/orders", timeout="0")
    assert empty_wait.value.code == Code.E0401

    # A new action clears previous responses and moves the cutoff forward; nested actions arm only once.
    fake.timestamp = 200.0
    metrics_before = sum(1 for cmd, _ in fake.cdp_calls if cmd == "Performance.getMetrics")
    optics.press_by_percentage("50", "50")
    assert sum(1 for cmd, _ in fake.cdp_calls if cmd == "Performance.getMetrics") == metrics_before + 1
    fake.push_events(*_fetch_events("old-after-second-tap", "http://127.0.0.1/api/orders", stamp=150.0))
    with pytest.raises(OpticsError) as after_second:
        optics.wait_for_response("/api/orders", timeout="0")
    assert after_second.value.code == Code.E0401
    optics.close_and_terminate_app()


def test_android_order_stream_journey_claims_fresh_events_in_order_and_checks_their_data(monkeypatch, tmp_path):
    fake = FakeChromeDriver()
    optics = _optics_session(monkeypatch, tmp_path, fake, {**ANDROID, "capture_responses": True})
    stream = "http://127.0.0.1/api/orders/stream"

    # The page opened its stream before the action, and one event arrived before it too.
    fake.push_events(
        ("Network.requestWillBeSent", {
            "requestId": "sse-1", "type": "EventSource", "timestamp": 95.0, "request": {"url": stream, "method": "GET"},
        }),
        _stream_event("sse-1", '{"state": "cart"}', stamp=96.0),
    )
    optics.press_by_coordinates("100", "200")

    fake.push_events(
        # Logged after the action, but it arrived before it.
        _stream_event("sse-1", '{"state": "stale"}', stamp=99.5),
        # A stream whose request the log never showed has no URL to match.
        _stream_event("sse-unseen", '{"state": "lost"}'),
        _stream_event("sse-1", '{"state": "paid"}', stamp=101.0),
        _stream_event("sse-1", '{"state": "packed"}', name="order-status", event_id="7", stamp=101.5),
    )

    paid = optics.wait_for_response("/api/orders/stream", method="EVENT", timeout="1")
    assert paid == {"url": stream, "event": "message", "data": {"state": "paid"}, "id": ""}
    packed = optics.wait_for_response(
        "/api/orders/stream", method="EVENT", path="$.state", condition="$ == 'packed'", timeout="1",
    )
    assert (packed["event"], packed["id"]) == ("order-status", "7")
    assert fake.current_context == "NATIVE_APP"

    with pytest.raises(OpticsError, match="other events: none") as drained:
        optics.wait_for_response("**", method="EVENT", timeout="0")
    assert drained.value.code == Code.E0401

    # The stream outlives the action; an event after the next one is claimed and its data checked.
    fake.timestamp = 200.0
    optics.press_by_percentage("50", "50")
    fake.push_events(_stream_event("sse-1", '{"state": "shipped"}', stamp=201.0))
    with pytest.raises(OpticsError, match="shipped") as late:
        optics.wait_for_response(
            "/api/orders/stream", method="EVENT", path="$.state", condition="$ == 'delivered'", timeout="1",
        )
    assert late.value.code == Code.E0401
    optics.close_and_terminate_app()


def test_response_body_policies_redirect_204_oversized_evicted_and_noise(monkeypatch, tmp_path):
    fake = FakeChromeDriver()
    optics = _optics_session(monkeypatch, tmp_path, fake, {**ANDROID, "capture_responses": True})
    optics.press_by_coordinates("50", "50")

    fake.bodies["redir"] = {"body": '{"ok": true}', "base64Encoded": False}
    fake.push_events(
        ("Network.requestWillBeSent", {
            "requestId": "img-1", "type": "Image", "timestamp": 101.0, "request": {"method": "GET"},
        }),
        ("Network.requestWillBeSent", {
            "requestId": "redir", "type": "Fetch", "timestamp": 101.1, "request": {"method": "POST"},
        }),
        ("Network.requestWillBeSent", {
            "requestId": "redir", "type": "Fetch", "timestamp": 101.2, "request": {"method": "GET"},
            "redirectResponse": {"url": "http://127.0.0.1/api/start", "status": 302, "headers": {}},
        }),
        ("Network.responseReceived", {
            "requestId": "redir",
            "response": {"url": "http://127.0.0.1/api/final", "status": 200, "headers": {"Content-Type": "application/json"}},
        }),
        ("Network.loadingFinished", {"requestId": "redir"}),
        # 204 reported as ERR_ABORTED canceled by Chromium.
        ("Network.requestWillBeSent", {
            "requestId": "empty-204", "type": "XHR", "timestamp": 101.3, "request": {"method": "POST"},
        }),
        ("Network.responseReceived", {
            "requestId": "empty-204",
            "response": {"url": "http://127.0.0.1/api/empty", "status": 204, "headers": {}},
        }),
        ("Network.loadingFailed", {"requestId": "empty-204", "errorText": "net::ERR_ABORTED", "canceled": True}),
        # Oversized body detected from dataReceived skips Network.getResponseBody.
        *_fetch_events("huge-1", "http://127.0.0.1/api/huge", status=200, stamp=101.4, data_len=BODY_LIMIT + 1),
        # Declared Content-Length: 0 skips Network.getResponseBody as empty.
        *_fetch_events(
            "cl-empty", "http://127.0.0.1/api/zero", status=200, stamp=101.45,
            headers={"Content-Type": "application/json", "Content-Length": "0"}, data_len=0,
        ),
        # Declared Content-Length > BODY_LIMIT skips Network.getResponseBody as too large.
        *_fetch_events(
            "cl-huge", "http://127.0.0.1/api/cl-huge", status=200, stamp=101.48,
            headers={"Content-Type": "application/json", "Content-Length": str(BODY_LIMIT + 1)}, data_len=0,
        ),
        # Evicted body (missing in fake.bodies -> WebDriverException) yields unavailable.
        *_fetch_events("evicted-1", "http://127.0.0.1/api/evicted", status=200, stamp=101.5),
    )
    # Include malformed and other-webview records in the same batch.
    fake.perf_batches[0].insert(0, {"message": "not-json"})
    fake.perf_batches[0].append(_cdp_record("other-tab", "Network.requestWillBeSent", {"requestId": "x"}))

    first = optics.wait_for_response("/api/start", method="POST", status="302", timeout="1")
    assert (first["body"], first["reason"]) == (None, "redirect")
    final = optics.wait_for_response("/api/final", method="GET", status="200", timeout="1")
    assert final["body"] == {"ok": True}
    empty = optics.wait_for_response("/api/empty", status="204", timeout="1")
    assert (empty["body"], empty["reason"]) == (None, "empty")
    huge = optics.wait_for_response("/api/huge", status="200", timeout="1")
    assert (huge["body"], huge["reason"]) == (None, "too large")
    zero = optics.wait_for_response("/api/zero", status="200", timeout="1")
    assert (zero["body"], zero["reason"]) == (None, "empty")
    cl_huge = optics.wait_for_response("/api/cl-huge", status="200", timeout="1")
    assert (cl_huge["body"], cl_huge["reason"]) == (None, "too large")
    evicted = optics.wait_for_response("/api/evicted", status="200", timeout="1")
    assert (evicted["body"], evicted["reason"]) == (None, "unavailable")

    fetched_ids = [params["requestId"] for cmd, params in fake.cdp_calls if cmd == "Network.getResponseBody"]
    assert "huge-1" not in fetched_ids
    assert "cl-empty" not in fetched_ids
    assert "cl-huge" not in fetched_ids
    assert "empty-204" not in fetched_ids


def test_timeout_during_body_read_raises_e0401_and_preserves_backlog(monkeypatch, tmp_path):
    fake = FakeChromeDriver()
    optics = _optics_session(monkeypatch, tmp_path, fake, {**ANDROID, "capture_responses": True})
    optics.press_by_coordinates("50", "50")

    fake.bodies["slow-body"] = ReadTimeoutError(None, "http://appium.test:4723", "read timed out")
    fake.push_events(*_fetch_events("slow-body", "http://127.0.0.1/api/orders", status=200, stamp=101.0))

    # A transport timeout while reading the body must fail as E0401, not succeed with body=None/reason="unavailable".
    with pytest.raises(OpticsError) as timed_out:
        optics.wait_for_response("/api/orders", timeout="0")
    assert timed_out.value.code == Code.E0401

    # The pending request and drained record remain intact so a subsequent wait still recovers the body.
    fake.bodies["slow-body"] = {"body": '{"recovered": true}', "base64Encoded": False}
    recovered = optics.wait_for_response("/api/orders", timeout="0")
    assert recovered["body"] == {"recovered": True}


def test_a_stream_opened_behind_a_timed_out_body_read_keeps_its_later_events(monkeypatch, tmp_path):
    fake = FakeChromeDriver()
    optics = _optics_session(monkeypatch, tmp_path, fake, {**ANDROID, "capture_responses": True})
    stream = "http://127.0.0.1/api/orders/stream"
    optics.press_by_coordinates("50", "50")

    # A body read times out, and the same batch logs the page opening its stream after that response.
    fake.bodies["slow-body"] = ReadTimeoutError(None, "http://appium.test:4723", "read timed out")
    fake.push_events(
        *_fetch_events("slow-body", "http://127.0.0.1/api/orders", status=200, stamp=101.0),
        ("Network.requestWillBeSent", {
            "requestId": "sse-1", "type": "EventSource", "timestamp": 101.5, "request": {"url": stream, "method": "GET"},
        }),
    )
    with pytest.raises(OpticsError) as timed_out:
        optics.wait_for_response("/api/orders", timeout="0")
    assert timed_out.value.code == Code.E0401

    # The next action drops what is left of that batch, but not the stream it opened.
    fake.timestamp = 200.0
    optics.press_by_percentage("50", "50")
    fake.push_events(_stream_event("sse-1", '{"state": "shipped"}', stamp=201.0))
    shipped = optics.wait_for_response("/api/orders/stream", method="EVENT", timeout="1")
    assert shipped == {"url": stream, "event": "message", "data": {"state": "shipped"}, "id": ""}
    optics.close_and_terminate_app()


def test_a_stream_another_tab_opens_keeps_its_later_events_for_that_tab(monkeypatch, tmp_path):
    fake = FakeChromeDriver()
    optics = _optics_session(monkeypatch, tmp_path, fake, {**ANDROID, "capture_responses": True})
    stream = "http://127.0.0.1/api/orders/stream"
    optics.press_by_coordinates("50", "50")

    # While the first tab is current, the log shows a second tab opening its stream, an event on it and a fetch.
    fake.bodies["orders-2"] = {"body": '{"orders": []}', "base64Encoded": False}
    fake.push_events(
        ("Network.requestWillBeSent", {
            "requestId": "sse-2", "type": "EventSource", "timestamp": 101.0, "request": {"url": stream, "method": "GET"},
        }),
        _stream_event("sse-2", '{"state": "paid"}', stamp=101.5),
        *_fetch_events("orders-2", "http://127.0.0.1/api/orders", method="GET", stamp=101.5),
        webview="tab-2",
    )
    # The first tab gets neither the other tab's event nor its response.
    with pytest.raises(OpticsError, match="other events: none") as other_event:
        optics.wait_for_response("/api/orders/stream", method="EVENT", timeout="0")
    assert other_event.value.code == Code.E0401
    with pytest.raises(OpticsError, match="other responses: none") as other_response:
        optics.wait_for_response("/api/orders", timeout="0")
    assert other_response.value.code == Code.E0401

    # Back on the second tab, its stream's next event is claimed.
    fake.webview = "tab-2"
    fake.timestamp = 200.0
    optics.press_by_percentage("50", "50")
    fake.push_events(_stream_event("sse-2", '{"state": "shipped"}', stamp=201.0))
    shipped = optics.wait_for_response("/api/orders/stream", method="EVENT", timeout="1")
    assert shipped == {"url": stream, "event": "message", "data": {"state": "shipped"}, "id": ""}
    optics.close_and_terminate_app()


def test_a_redirect_read_after_a_timed_out_body_read_keeps_the_streams_first_url(monkeypatch, tmp_path):
    fake = FakeChromeDriver()
    optics = _optics_session(monkeypatch, tmp_path, fake, {**ANDROID, "capture_responses": True})
    stream = "http://127.0.0.1/api/orders/stream"
    optics.press_by_coordinates("50", "50")

    # A body read on the first tab times out, with a second tab's stream opening still unread behind it.
    fake.bodies["slow-body"] = ReadTimeoutError(None, "http://appium.test:4723", "read timed out")
    fake.push_events(*_fetch_events("slow-body", "http://127.0.0.1/api/orders", status=200, stamp=101.0))
    fake.perf_batches[-1].append(_cdp_record("tab-2", "Network.requestWillBeSent", {
        "requestId": "sse-2", "type": "EventSource", "timestamp": 101.5, "request": {"url": stream, "method": "GET"},
    }))
    with pytest.raises(OpticsError) as timed_out:
        optics.wait_for_response("/api/orders", timeout="0")
    assert timed_out.value.code == Code.E0401

    # The next batch logs the stream's redirect, and a wait on the second tab reads it first.
    fake.push_events(("Network.requestWillBeSent", {
        "requestId": "sse-2", "type": "EventSource", "timestamp": 101.6,
        "request": {"url": "http://127.0.0.1/api/stream-v2", "method": "GET"}, "redirectResponse": {"status": 307},
    }), webview="tab-2")
    fake.webview = "tab-2"
    with pytest.raises(OpticsError) as unarmed:
        optics.wait_for_response("/api/orders/stream", method="EVENT", timeout="0")
    assert unarmed.value.code == Code.E0401

    # The stream keeps its first URL, as EventSource.url does.
    fake.timestamp = 200.0
    optics.press_by_percentage("50", "50")
    fake.push_events(_stream_event("sse-2", '{"state": "shipped"}', stamp=201.0))
    shipped = optics.wait_for_response("/api/orders/stream", method="EVENT", timeout="1")
    assert shipped == {"url": stream, "event": "message", "data": {"state": "shipped"}, "id": ""}
    optics.close_and_terminate_app()


def test_a_wait_on_another_tab_keeps_an_event_a_timed_out_body_read_left_unread(monkeypatch, tmp_path):
    fake = FakeChromeDriver()
    optics = _optics_session(monkeypatch, tmp_path, fake, {**ANDROID, "capture_responses": True})
    stream = "http://127.0.0.1/api/orders/stream"
    fake.push_events(("Network.requestWillBeSent", {
        "requestId": "sse-1", "type": "EventSource", "timestamp": 95.0, "request": {"url": stream, "method": "GET"},
    }))
    optics.press_by_coordinates("50", "50")

    # A body read times out, with an event on the stream and the stream's end still unread behind it.
    fake.bodies["slow-body"] = ReadTimeoutError(None, "http://appium.test:4723", "read timed out")
    fake.push_events(
        *_fetch_events("slow-body", "http://127.0.0.1/api/orders", status=200, stamp=101.0),
        _stream_event("sse-1", '{"state": "paid"}', stamp=101.5),
        ("Network.loadingFinished", {"requestId": "sse-1"}),
    )
    with pytest.raises(OpticsError) as timed_out:
        optics.wait_for_response("/api/orders", timeout="0")
    assert timed_out.value.code == Code.E0401

    # A wait on another tab doesn't end the stream before its event is read.
    fake.webview = "tab-2"
    with pytest.raises(OpticsError) as unarmed:
        optics.wait_for_response("/api/orders/stream", method="EVENT", timeout="0")
    assert unarmed.value.code == Code.E0401

    fake.webview = "tab-1"
    fake.bodies["slow-body"] = {"body": '{"orders": []}', "base64Encoded": False}
    paid = optics.wait_for_response("/api/orders/stream", method="EVENT", timeout="1")
    assert paid == {"url": stream, "event": "message", "data": {"state": "paid"}, "id": ""}
    optics.close_and_terminate_app()


def test_error_paths_native_screen_unarmed_target_and_dead_session(monkeypatch, tmp_path):
    fake = FakeChromeDriver()
    fake.has_web = False
    optics = _optics_session(monkeypatch, tmp_path, fake, {**ANDROID, "capture_responses": True})

    # Native actions must still work when no WebView is present.
    optics.press_by_coordinates("10", "10")

    # Wait on a native-only screen turns web_context's E0201 into E0105 (not fallback-advancing E0201) with details.
    with pytest.raises(OpticsError) as no_web:
        optics.wait_for_response("/api/orders", timeout="1")
    assert no_web.value.code == Code.E0105
    assert "No web content found" in str(no_web.value)

    # Once a web view appears without a prior armed action, wait verifies CDP/log support then times out cleanly.
    fake.has_web = True
    with pytest.raises(OpticsError) as unarmed:
        optics.wait_for_response("/api/orders", timeout="0")
    assert unarmed.value.code == Code.E0401

    # Capture never armed on a web page, so it records no server-sent events: a wait for one is refused at once.
    with pytest.raises(OpticsError, match="server-sent events") as no_events:
        optics.wait_for_response("/api/orders", method="EVENT", timeout="1")
    assert no_events.value.code == Code.E0105

    # Unsupported performance logs raise E0105; a dead session raises E0106.
    fake.log_error = WebDriverException("log type 'performance' is not supported")
    with pytest.raises(OpticsError) as no_log:
        optics.wait_for_response("/api/orders", timeout="1")
    assert no_log.value.code == Code.E0105
    assert "performance" in str(no_log.value)

    fake.log_error = InvalidSessionIdException("session ended")
    with pytest.raises(OpticsError) as dead:
        optics.wait_for_response("/api/orders", timeout="1")
    assert dead.value.code == Code.E0106


def test_remote_caller_hides_driver_error_and_keeps_ssrf_guard_with_deadline(monkeypatch):
    monkeypatch.setenv("OPTICS_DRIVER_ALLOWED_HOSTS", "appium.test")
    fake = FakeChromeDriver()
    fake.has_web = False
    driver = started_driver(monkeypatch, fake.build_server(), {**ANDROID, "capture_responses": True}, remote_caller=True)
    with pytest.raises(OpticsError) as caught:
        driver.wait_for_response("/api/orders", None, None, 1.0)
    assert caught.value.code == Code.E0105
    assert "No web content found" not in str(caught.value)

    executor, client_config = _command_executor_and_config(
        "https://hub.example.com/wd/hub?token=abc",
        30,
        remote=True,
        addresses=("93.184.216.34",),
        capture_responses=True,
    )
    assert client_config is None
    # SSRF guard still refuses cross-origin redirect targets even with capture_responses enabled.
    with pytest.raises(OpticsError) as ssrf:
        executor._request("GET", "http://127.0.0.1:4723/session")
    assert ssrf.value.code == Code.E0501

    # Unexpired command_deadline caps the request timeout and restores the base timeout afterwards.
    seen_timeouts: list[tuple[str, float]] = []

    def fake_request(self, method, url, body=None):
        seen_timeouts.append((url, self._client_config.timeout))
        return {"value": None}

    monkeypatch.setattr("appium.webdriver.appium_connection.AppiumConnection._request", fake_request)
    with command_deadline(time.monotonic() + 2.0):
        executor._request("GET", "https://hub.example.com/wd/hub/session")
    assert len(seen_timeouts) == 1
    assert seen_timeouts[0][0].endswith("?token=abc")
    assert 0 < seen_timeouts[0][1] <= 2.0
    assert executor._client_config.timeout == 30

    # Expired command_deadline stops the request before hitting the network and preserves base timeout.
    with command_deadline(time.monotonic() - 1.0):
        with pytest.raises(HTTPTimeout, match="deadline exceeded"):
            executor._request("GET", "https://hub.example.com/wd/hub/session")
    assert executor._client_config.timeout == 30


def test_execute_runner_captures_and_stores_android_response(monkeypatch, tmp_path):
    monkeypatch.setenv("OPTICS_SKIP_PREFLIGHT", "1")
    fake = FakeChromeDriver()
    server = fake.build_server()
    orig_tap = server.answers.get("tap")

    def on_tap(positions):
        fake.bodies["ord-42"] = {"body": '{"id": "ord-42", "ok": true}', "base64Encoded": False}
        fake.push_events(*_fetch_events("ord-42", "http://127.0.0.1/api/orders", status=200, stamp=101.0))
        if callable(orig_tap):
            orig_tap(positions)

    server.answers["tap"] = on_tap
    monkeypatch.setattr(appium_webdriver, "Remote", server.remote)

    (tmp_path / "config.yaml").write_text(
        "save_captures: false\n"
        "driver_sources:\n"
        "  - appium:\n"
        "      enabled: true\n"
        "      url: http://127.0.0.1:4723\n"
        "      capabilities:\n"
        "        platformName: Android\n"
        "        appium:automationName: UiAutomator2\n"
        "        appium:appPackage: org.optics.checkout\n"
        "        capture_responses: true\n"
        "elements_sources:\n"
        "  - appium_find_element: {enabled: true}\n",
        encoding="utf-8",
    )
    (tmp_path / "test_cases.csv").write_text("test_case,test_step\nCheckout,PlaceOrder\n", encoding="utf-8")
    (tmp_path / "modules.csv").write_text(
        "module_name,module_step,param_1,param_2,param_3,param_4,param_5,param_6\n"
        "PlaceOrder,Launch App\n"
        "PlaceOrder,Press By Coordinates,100,200\n"
        "PlaceOrder,Wait For Response,/api/orders,POST,200,path=$.id,condition=$ == 'ord-42',store_as=order\n",
        encoding="utf-8",
    )

    assert run_project(str(tmp_path), use_printer=False) is True
    case = ElementTree.parse(tmp_path / "execution_output" / "junit_output.xml").find(".//testcase")
    assert case is not None
    assert case.get("status") == "PASS"
