"""End-to-end network-response journeys against the fixture site in headless Chromium.

These drive the public :class:`optics_framework.optics.Optics` SDK against a real Playwright
browser: the page's own ``fetch`` calls are what the framework observes, never an independent
request the test itself makes.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
from uuid import uuid4

import pytest

playwright_api = pytest.importorskip("playwright.async_api")

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.optics import Optics  # noqa: E402

pytestmark = pytest.mark.black_box

CONFIG = {
    "driver_sources": [
        {"playwright": {"enabled": True, "capabilities": {"headless": True, "element_timeout_ms": 5000}}}
    ],
    "elements_sources": [
        {"playwright_find_element": {"enabled": True}},
        {"playwright_page_source": {"enabled": True}},
        {"playwright_screenshot": {"enabled": True}},
    ],
}


@pytest.fixture(scope="module", autouse=True)
def _require_chromium():
    """Skip the module when Chromium is not installed for Playwright; CI is expected to have it."""
    async def launch():
        async with playwright_api.async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            await browser.close()

    try:
        asyncio.run(launch())
    except Exception as e:
        if os.environ.get("CI"):
            raise
        pytest.skip(f"Chromium is not installed for Playwright: {e}")


@pytest.fixture
def browser_session(mock_api_server):
    """A real browser on the fixture page, opened and closed through the public SDK."""
    optics = Optics()
    optics.setup(config=CONFIG)
    optics.launch_app(f"{mock_api_server}/net")
    try:
        yield optics
    finally:
        optics.quit()


def _urls(records):
    return [record["url"] for record in records]


def test_captures_a_fetch_response(browser_session):
    browser_session.start_network_capture()
    browser_session.press_element("#load-orders")
    browser_session.wait_for_network_response("/net/orders", timeout="10")

    orders = [record for record in browser_session.get_network_responses() if "/net/orders" in record["url"]]

    assert len(orders) == 1
    record = orders[0]
    assert record["url"].endswith("/net/orders?tag=orders")
    assert record["method"] == "GET"
    assert record["status"] == 200
    assert record["resource_type"] == "fetch"
    assert json.loads(record["body"]) == {"order": {"id": 42, "items": [{"name": "pen"}], "paid": True}}


def test_filters_responses_by_url(browser_session):
    browser_session.start_network_capture()
    browser_session.press_element("#load-orders")
    browser_session.press_element("#load-notes")
    browser_session.wait_for_network_response("/net/orders", timeout="10")
    browser_session.wait_for_network_response("/net/notes", timeout="10")

    everything = _urls(browser_session.get_network_responses())
    assert any("/net/orders" in url for url in everything)
    assert any("/net/notes" in url for url in everything)

    orders = browser_session.get_network_responses("/net/orders")
    notes = browser_session.get_network_responses("/net/notes")

    assert len(orders) == 1
    assert "/net/orders" in orders[0]["url"]
    assert len(notes) == 1
    assert "/net/notes" in notes[0]["url"]
    # The match is a case-insensitive substring, as the keyword documents.
    assert len(browser_session.get_network_responses("/NET/ORDERS")) == 1
    # A pattern that matches nothing yields no records.
    assert browser_session.get_network_responses("/net/never") == []


def test_asserts_http_status(browser_session):
    browser_session.start_network_capture()
    browser_session.press_element("#load-teapot")

    assert browser_session.assert_network_response("/net/teapot", status="418", timeout="10") is True

    with pytest.raises(OpticsError) as failure:
        browser_session.assert_network_response("/net/teapot", status="200", timeout="5")
    assert failure.value.code == Code.E0401


def test_asserts_json_body_values(browser_session):
    browser_session.start_network_capture()
    browser_session.press_element("#load-orders")

    assert browser_session.assert_network_response("/net/orders", json_path="order.id", expected="42", timeout="10") is True
    assert browser_session.assert_network_response(
        "/net/orders", json_path="order.items[0].name", expected="pen", timeout="10"
    ) is True
    assert browser_session.assert_network_response("/net/orders", json_path="order.paid", expected="true", timeout="10") is True

    with pytest.raises(OpticsError) as mismatch:
        browser_session.assert_network_response("/net/orders", json_path="order.id", expected="99", timeout="5")
    assert mismatch.value.code == Code.E0401

    # The JSON number 42 is not the string "42": the expected text is read as JSON, so quoting names the string.
    with pytest.raises(OpticsError) as typed:
        browser_session.assert_network_response("/net/orders", json_path="order.id", expected='"42"', timeout="5")
    assert typed.value.code == Code.E0401


def test_wait_resolves_for_a_request_made_after_the_wait_starts(browser_session):
    browser_session.start_network_capture()

    outcome = {}
    wait_started = threading.Event()

    def wait():
        wait_started.set()
        outcome["record"] = browser_session.wait_for_network_response("/net/slow", timeout="15")

    waiter = threading.Thread(target=wait, name="network-wait")
    waiter.start()
    assert wait_started.wait(timeout=5) is True

    # The delayed button fires its fetch ~500 ms after the press, so the wait above is already running.
    browser_session.press_element("#load-delayed")
    waiter.join(timeout=20)

    assert waiter.is_alive() is False
    record = outcome["record"]
    assert "/net/slow" in record["url"]
    assert record["status"] == 200
    assert json.loads(record["body"]) == {"slow": True}


def test_wait_times_out_when_no_response_matches(browser_session):
    browser_session.start_network_capture()
    pattern = f"/net/absent-{uuid4().hex}"
    with pytest.raises(OpticsError) as failure:
        browser_session.wait_for_network_response(pattern, timeout="1")
    assert failure.value.code == Code.E0401


def test_stopping_capture_keeps_earlier_records_and_ignores_later_requests(browser_session):
    browser_session.start_network_capture()
    browser_session.press_element("#load-orders")
    browser_session.wait_for_network_response("/net/orders", timeout="10")

    browser_session.stop_network_capture()
    kept = browser_session.get_network_responses()
    assert any("/net/orders" in url for url in _urls(kept))

    browser_session.press_element("#load-late")
    # A later request is not recorded: waiting on it times out rather than returning a record.
    with pytest.raises(OpticsError) as failure:
        browser_session.wait_for_network_response("/net/late", timeout="1")
    assert failure.value.code == Code.E0401

    after = browser_session.get_network_responses()
    assert after == kept
    assert all("/net/late" not in url for url in _urls(after))


def test_starting_capture_again_clears_earlier_records(browser_session):
    browser_session.start_network_capture()
    browser_session.press_element("#load-orders")
    browser_session.wait_for_network_response("/net/orders", timeout="10")
    assert browser_session.get_network_responses()

    browser_session.start_network_capture()  # documented: a second start discards earlier records
    assert browser_session.get_network_responses() == []

    browser_session.press_element("#load-notes")
    browser_session.wait_for_network_response("/net/notes", timeout="10")
    fresh = _urls(browser_session.get_network_responses())
    assert any("/net/notes" in url for url in fresh)
    assert all("/net/orders" not in url for url in fresh)


def test_quit_closes_the_browser_and_clears_capture_state(mock_api_server):
    optics = Optics()
    optics.setup(config=CONFIG)
    optics.launch_app(f"{mock_api_server}/net")
    # Read the driver the session holds (as the existing browser-teardown test does) to check its cleanup.
    driver = optics.session_manager.get_session(optics.session_id).driver.active_instance
    browser = driver._browser

    try:
        optics.start_network_capture()
        optics.press_element("#load-orders")
        optics.wait_for_network_response("/net/orders", timeout="10")
        assert driver._network_responses  # a response was recorded while capturing
    finally:
        # The browser must close even when a capture or wait above fails, or the session leaks.
        optics.quit()

    assert not browser.is_connected()
    assert driver._capturing is False
    assert not driver._network_responses
    assert not driver._watched_pages
