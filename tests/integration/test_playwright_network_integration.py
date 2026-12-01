"""Real-Chromium integration tests for Network Response Capture.

Note on SSE (``text/event-stream``):
    ``Playwright._should_read_body`` intentionally skips body capture for
    ``text/event-stream`` responses (``_STREAMING_CONTENT_TYPES``), so SSE
    payload streaming is not supported and is not claimed as covered here.
"""
from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager

import pytest

pytest.importorskip("playwright.async_api")

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.optics import Optics  # noqa: E402
from tests.mock_servers.network_fixture_server import start_network_server  # noqa: E402

pytestmark = pytest.mark.black_box


@pytest.fixture(scope="module")
def network_server():
    server = start_network_server()
    try:
        yield server.base_url
    finally:
        server.stop()


@contextmanager
def _optics_browser(base_url: str):
    capabilities: dict[str, object] = {
        "headless": True,
        "element_timeout_ms": 3000,
    }
    channel = os.environ.get("OPTICS_TEST_BROWSER_CHANNEL")
    if channel:
        capabilities["channel"] = channel

    app = Optics(
        {
            "driver_sources": [
                {
                    "playwright": {
                        "enabled": True,
                        "capabilities": capabilities,
                    }
                }
            ],
            "elements_sources": [
                {"playwright_find_element": {"enabled": True}},
                {"playwright_page_source": {"enabled": True}},
                {"playwright_screenshot": {"enabled": True}},
            ],
        }
    )
    try:
        app.launch_app(base_url)
        yield app
    finally:
        app.close_and_terminate_app()


def _wait_until_buffered(driver, url_substring: str, timeout_s: float = 5.0) -> None:
    """Wait until a matching response is buffered without consuming it."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if any(url_substring in entry.url for entry in driver.get_network_responses()):
            return
        time.sleep(0.02)
    raise AssertionError(f"Timed out waiting for '{url_substring}' to appear in driver buffer")


def test_fetch_response_capture_and_jsonpath_assertion(network_server):
    with _optics_browser(network_server) as app:
        app.clear_network_responses()
        app.execute_script("fetch('/api/network/users').then(r => r.json())")
        captured = app.wait_for_network_response("/api/network/users", timeout="5")
        assert captured["url"].endswith("/api/network/users")
        assert captured["method"] == "GET"
        assert captured["status"] == 200
        assert "application/json" in captured["content_type"]
        assert len(captured["body"]["users"]) == 2

        app.execute_script("fetch('/api/network/users').then(r => r.json())")
        asserted = app.assert_network_response(
            url_pattern="/api/network/users",
            expected_status="200",
            jsonpath="$.users[0].name",
            expected_value="Alice",
            timeout="5",
        )
        assert asserted["body"]["users"][1]["name"] == "Bob"


def test_xhr_response_capture(network_server):
    with _optics_browser(network_server) as app:
        app.clear_network_responses()
        app.execute_script(
            "const xhr = new XMLHttpRequest();"
            "xhr.open('GET', '/api/network/slow', true);"
            "xhr.send();"
        )
        captured = app.wait_for_network_response("/api/network/slow", timeout="5")
        assert captured["status"] == 200
        assert captured["body"] == {"ok": True, "delayed": True}


def test_post_request_capture(network_server):
    with _optics_browser(network_server) as app:
        app.clear_network_responses()
        app.execute_script(
            "fetch('/api/network/orders', {"
            "  method: 'POST',"
            "  headers: {'Content-Type': 'application/json'},"
            "  body: JSON.stringify({item: 'widget'})"
            "}).then(r => r.json())"
        )
        captured = app.wait_for_network_response("/api/network/orders", method="POST", timeout="5")
        assert captured["status"] == 201
        assert captured["method"] == "POST"
        assert captured["body"]["status"] == "accepted"
        assert captured["body"]["item"] == "widget"
        assert captured["body"]["order_id"].startswith("ord-")


def test_url_matching_modes_and_non_matching_ignored(network_server):
    with _optics_browser(network_server) as app:
        app.clear_network_responses()
        app.execute_script("fetch('/api/network/plain-text').then(r => r.text())")
        app.execute_script("fetch('/api/network/users').then(r => r.json())")

        sub = app.wait_for_network_response("/api/network/users", timeout="5")
        assert sub["url"].endswith("/api/network/users")

        regex = app.wait_for_network_response(r"regex:/api/network/plain-\w+$", timeout="5")
        assert regex["body"] == "OK"

        app.execute_script("fetch('/api/network/users').then(r => r.json())")
        exact = app.wait_for_network_response(f"exact:{network_server}/api/network/users", timeout="5")
        assert exact["url"] == f"{network_server}/api/network/users"

        with pytest.raises(OpticsError) as caught:
            app.wait_for_network_response("/api/network/unrelated", timeout="0.3")
        assert caught.value.code == Code.E0401


def test_status_filtering_returns_matching_status(network_server):
    with _optics_browser(network_server) as app:
        app.clear_network_responses()
        app.execute_script("fetch('/api/network/status-variant?code=404').then(r => r.json())")
        app.execute_script("fetch('/api/network/status-variant?code=200').then(r => r.json())")

        ok = app.wait_for_network_response("/api/network/status-variant", expected_status="200", timeout="5")
        assert ok["status"] == 200
        assert ok["body"]["variant_code"] == 200

        err = app.wait_for_network_response("/api/network/status-variant", expected_status="404", timeout="5")
        assert err["status"] == 404
        assert err["body"]["variant_code"] == 404


def test_stored_response_assertions_json_and_plaintext(network_server):
    with _optics_browser(network_server) as app:
        app.clear_network_responses()
        app.execute_script("fetch('/api/network/users').then(r => r.json())")
        users_resp = app.wait_for_network_response("/api/network/users", timeout="5")
        users_json = json.dumps(users_resp)

        res = app.assert_network_response(
            response=users_json,
            expected_status="200",
            contains_text="Alice",
            jsonpath="$.users[1].name",
            expected_value="Bob",
        )
        assert res["status"] == 200

        app.execute_script("fetch('/api/network/plain-text').then(r => r.text())")
        plain_resp = app.wait_for_network_response("/api/network/plain-text", timeout="5")
        plain_json = json.dumps(plain_resp)

        plain_checked = app.assert_network_response(
            response=plain_json,
            jsonpath="$.body",
            expected_value="OK",
        )
        assert plain_checked["status"] == 200


def test_wait_for_network_response_timeout(network_server):
    with _optics_browser(network_server) as app:
        app.clear_network_responses()
        started = time.monotonic()
        with pytest.raises(OpticsError) as caught:
            app.wait_for_network_response("/api/network/never-occurs", timeout="0.4")
        elapsed = time.monotonic() - started
        assert caught.value.code == Code.E0401
        assert elapsed < 3.0


def test_freshness_since_skips_stale_response(network_server):
    with _optics_browser(network_server) as app:
        app.clear_network_responses()
        app.execute_script("fetch('/api/network/status-variant?code=200').then(r => r.json())")
        first = app.wait_for_network_response("/api/network/status-variant", timeout="5")
        since_ts = first["timestamp"] + 0.001

        app.execute_script("fetch('/api/network/status-variant?code=201').then(r => r.json())")
        fresh = app.wait_for_network_response("/api/network/status-variant", since=str(since_ts), timeout="5")
        assert fresh["status"] == 201
        assert fresh["timestamp"] >= since_ts


def test_clear_network_responses_removes_buffered_and_allows_new(network_server):
    with _optics_browser(network_server) as app:
        driver = app.action_keyword.driver.current_instance
        app.execute_script("fetch('/api/network/not-found').then(r => r.json())")
        app.wait_for_network_response("/api/network/not-found", timeout="5")

        app.execute_script("fetch('/api/network/not-found').then(r => r.json())")
        _wait_until_buffered(driver, "/api/network/not-found")
        app.clear_network_responses()

        with pytest.raises(OpticsError) as caught:
            app.wait_for_network_response("/api/network/not-found", timeout="0.3")
        assert caught.value.code == Code.E0401

        app.execute_script("fetch('/api/network/not-found').then(r => r.json())")
        after_clear = app.wait_for_network_response("/api/network/not-found", timeout="5")
        assert after_clear["status"] == 404


def test_cleanup_and_listener_lifecycle(network_server):
    with _optics_browser(network_server) as app:
        driver = app.action_keyword.driver.current_instance
        app.execute_script("window.location.reload()")
        app.clear_network_responses()

        app.execute_script("fetch('/api/network/users').then(r => r.json())")
        first = app.wait_for_network_response("/api/network/users", timeout="5")
        assert first["status"] == 200
        # Repeated navigation must not attach duplicate response listeners.
        with pytest.raises(OpticsError) as caught:
            app.wait_for_network_response("/api/network/users", timeout="0.3")
        assert caught.value.code == Code.E0401

        # Popup/new-page responses are captured via the shared BrowserContext listener.
        app.execute_script("window.open('/popup', '_blank')")
        popup_resp = app.wait_for_network_response("/api/network/plain-text", timeout="5")
        assert popup_resp["body"] == "OK"

    # Private-state assertions are necessary here because no public API exposes
    # detached context/page listeners or internal buffer memory after termination.
    assert driver._network_context is None
    assert len(driver._network_pages) == 0
    assert len(driver._network_responses) == 0
    assert driver._network_body_bytes == 0


def test_sse_response_capture_non_blocking_and_subsequent_fetch(network_server):
    with _optics_browser(network_server) as app:
        app.clear_network_responses()
        try:
            app.execute_script("window._sse = new EventSource('/api/network/stream');")
            sse_resp = app.wait_for_network_response("/api/network/stream", expected_status="200", timeout="5")
            assert sse_resp["status"] == 200
            assert "text/event-stream" in sse_resp["content_type"]
            assert sse_resp["body"] is None
            assert sse_resp["body_ok"] is True

            # Wait completed while the EventSource stream remains open (0=CONNECTING, 1=OPEN).
            ready_state = app.execute_script("return window._sse.readyState")
            assert ready_state in (0, 1)

            # A subsequent normal fetch must still be captured and asserted while SSE stays open.
            app.execute_script("fetch('/api/network/users').then(r => r.json())")
            users_resp = app.assert_network_response(
                url_pattern="/api/network/users",
                expected_status="200",
                jsonpath="$.users[0].name",
                expected_value="Alice",
                timeout="5",
            )
            assert users_resp["status"] == 200
        finally:
            app.execute_script("if (window._sse) { window._sse.close(); }")
