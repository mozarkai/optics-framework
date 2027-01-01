"""Wait For Response on the chrome driver against a real broker and fake extension hosts: what counts and what a run reads."""
from __future__ import annotations

import json
import time
from typing import Any

import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.engines.drivers.chrome import Chrome
from optics_framework.engines.drivers.chrome_bridge.locator import ChromeElement
from optics_framework.engines.drivers.chrome_network import NETWORK_BUFFERS

from .conftest import FakeError, FakeExtensionHost

ORDERS = "https://shop.test/api/orders"
ATTACH = {"tab": "active", "auto_setup": False, "auto_launch": False, "settle_timeout_ms": 0}
CAPTURE = {**ATTACH, "capture_responses": True}
BUTTON = ChromeElement.from_bridge({"ref": "r1", "selector": "#go"})


class FakeNetwork:
    """The extension's side of the run's tabs: arming takes Chrome's clock, and a press makes the page send requests."""

    def __init__(self) -> None:
        self.clock = 100.0
        self.cutoff: dict[int, float] = {}
        self.armed: set[int] = set()
        self.events: dict[int, list[tuple[int, dict[str, Any]]]] = {}
        self.next_seq: dict[int, int] = {}
        self.bodies: dict[str, Any] = {}
        self.on_press: list[Any] = []
        self.click_result: dict[str, Any] = {}
        self.arm_error: FakeError | None = None

    def send(self, tab: int, request_id: str, url: str = ORDERS, *, began: float | None = None, body: Any = '{"n": 2}',
             headers: dict[str, str] | None = None) -> None:
        """One fetch on ``tab``, all its events at once; ``began`` backdates its start. An unarmed tab keeps none."""
        self.clock += 1
        if tab not in self.armed:
            return
        stamp = self.clock if began is None else began
        head = {"content-type": "application/json", **(headers or {})}
        for method, params in (
            ("Network.requestWillBeSent", {"timestamp": stamp, "type": "Fetch", "request": {"method": "GET", "url": url}}),
            ("Network.responseReceived", {"response": {"url": url, "status": 200, "headers": head}}),
            ("Network.dataReceived", {"dataLength": len(body) if isinstance(body, str) else 1}),
            ("Network.loadingFinished", {}),
        ):
            seq = self.next_seq.get(tab, 0)
            self.events.setdefault(tab, []).append((seq, {"method": method, "params": {"requestId": request_id, **params}}))
            self.next_seq[tab] = seq + 1
        self.bodies[request_id] = body

    def arm(self, tab: int) -> dict[str, Any]:
        self.clock += 1
        self.cutoff[tab] = self.clock
        self.armed.add(tab)
        self.events[tab] = []
        return {"cutoff": self.clock, "nextSeq": self.next_seq.get(tab, 0)}

    def handler(self, method: str, params: dict[str, Any]) -> Any:
        tab = params.get("tabId")
        if method == "tabs.active":
            return {"tab": {"id": 7, "title": "Shop", "url": "https://shop.test/"}}
        if method == "network.arm":
            if self.arm_error is not None:
                raise self.arm_error
            return self.arm(tab)
        if method == "tabs.disown":
            # Handing a tab back ends its capture.
            self.armed.discard(tab)
            self.events.pop(tab, None)
        if method == "network.take":
            return {"events": [event for seq, event in self.events.get(tab, []) if seq >= params["sinceSeq"]], "nextSeq": self.next_seq.get(tab, 0)}
        if method == "network.body":
            return {"body": self.bodies.get(params["requestId"])}
        if method == "page.click":
            for press in self.on_press:
                press()
            return self.click_result
        return {}


def sent(host: FakeExtensionHost, prefix: str = "") -> list[tuple[str, Any]]:
    return [(msg["method"], msg["params"].get("tabId")) for msg in host.received if msg["method"].startswith(prefix)]


def test_a_wait_claims_the_response_to_the_request_a_press_sent_and_masks_its_cookie(broker):
    network = FakeNetwork()
    network.on_press.append(lambda: network.send(7, "r1", headers={"set-cookie": "sid=c00kie"}))
    with FakeExtensionHost(label="Work", handler=network.handler) as host:
        driver = Chrome({"capabilities": CAPTURE})
        driver.launch_app()
        driver.press_element(BUTTON)
        response = driver.wait_for_response("/api/orders", "GET", 200, 2)
        driver.terminate()

    assert (response["url"], response["body"], response["headers"]["set-cookie"]) == (ORDERS, {"n": 2}, "***")
    clicks = [method for method, _ in sent(host) if method in ("network.arm", "page.click")]
    # The launch arms the tab it attached to, and the press arms it again before it clicks.
    assert clicks == ["network.arm", "network.arm", "page.click"]
    arm = next(msg["params"] for msg in host.received if msg["method"] == "network.arm")
    assert {key: arm[key] for key in NETWORK_BUFFERS} == NETWORK_BUFFERS


def test_the_calls_a_press_made_are_listed_before_a_wait_reads_them(broker):
    network = FakeNetwork()
    network.on_press.append(lambda: network.send(7, "r1", f"{ORDERS}?ticket=private-word"))
    with FakeExtensionHost(label="Work", handler=network.handler):
        driver = Chrome({"capabilities": CAPTURE})
        driver.launch_app()
        before = driver.network_calls()
        driver.press_element(BUTTON)
        listed = driver.network_calls()
        response = driver.wait_for_response("/api/orders", None, None, 2)
        driver.terminate()

    assert (before, listed) == ([], [{"method": "GET", "status": 200, "url": ORDERS, "type": "application/json"}])
    assert response["body"] == {"n": 2}


def test_slow_bodies_neither_shorten_nor_delay_the_list_of_calls_and_a_wait_still_reads_them(broker, monkeypatch):
    from optics_framework.engines.drivers import chrome_network

    now = [1000.0]
    monkeypatch.setattr(chrome_network, "monotonic", lambda: now[0])
    network = FakeNetwork()
    network.on_press.append(lambda: [network.send(7, f"r{n}", f"https://shop.test/api/item/{n}") for n in range(3)])

    def handler(method: str, params: dict[str, Any]) -> Any:
        if method == "network.body":
            now[0] += 3  # two of these take longer than one read of the tab may
        return network.handler(method, params)

    with FakeExtensionHost(label="Work", handler=handler):
        driver = Chrome({"capabilities": CAPTURE})
        driver.launch_app()
        driver.press_element(BUTTON)
        listed, listed_at = [call["url"] for call in driver.network_calls()], now[0]
        body = driver.wait_for_response("/api/item/0", None, None, 0)["body"]
        driver.terminate()

    assert listed == [f"https://shop.test/api/item/{n}" for n in range(3)]
    assert listed_at == 1000.0, "the list waited for a body"
    assert body == {"n": 2}


def test_a_wait_reads_only_the_newest_200_responses_that_a_polling_page_left(broker):
    network = FakeNetwork()
    with FakeExtensionHost(label="Work", handler=network.handler) as host:
        driver = Chrome({"capabilities": CAPTURE})
        driver.launch_app()
        driver.press_element(BUTTON)
        for n in range(201):
            network.send(7, f"r{n}", f"https://shop.test/api/poll/{n}")
        listed = driver.network_calls()
        driver.wait_for_response("/api/poll/200", None, None, 0)
        driver.terminate()

    read = [msg["params"]["requestId"] for msg in host.received if msg["method"] == "network.body"]
    assert (len(listed), read) == (200, [f"r{n}" for n in range(1, 201)])


def test_a_list_of_calls_that_chrome_does_not_hand_over_in_time_is_an_error_not_a_shorter_list(broker):
    network = FakeNetwork()

    def handler(method: str, params: dict[str, Any]) -> Any:
        if method == "network.take":
            raise FakeError("timeout", "network.take did not finish within limit")
        return network.handler(method, params)

    with FakeExtensionHost(label="Work", handler=handler):
        driver = Chrome({"capabilities": CAPTURE})
        driver.launch_app()
        driver.press_element(BUTTON)
        with pytest.raises(OpticsError, match="did not hand over this tab's requests in time") as late:
            driver.network_calls()
        driver.terminate()

    assert late.value.code == Code.E0401


def test_a_request_that_began_before_the_press_is_not_claimed_though_its_events_come_after(broker):
    network = FakeNetwork()
    network.on_press.append(lambda: network.send(7, "early", began=network.cutoff[7] - 0.5))
    with FakeExtensionHost(label="Work", handler=network.handler):
        driver = Chrome({"capabilities": CAPTURE})
        driver.launch_app()
        driver.press_element(BUTTON)
        with pytest.raises(OpticsError) as missed:
            driver.wait_for_response("/api/orders", None, None, 0.5)
        driver.terminate()

    assert missed.value.code == Code.E0401
    assert "No response to '/api/orders' came within 0.5s" in missed.value.message


def test_a_launch_arms_the_tab_it_opens_before_the_page_loads(broker):
    network = FakeNetwork()

    def handler(method: str, params: dict[str, Any]) -> Any:
        if method == "tabs.create":
            armed = network.arm(9)
            # The page fetches its orders as it loads.
            network.send(9, "load")
            return {"tab": {"id": 9, "title": "Shop", "url": params["url"]}, "loaded": True, "network": armed}
        return network.handler(method, params)

    with FakeExtensionHost(label="Work", handler=handler) as host:
        driver = Chrome({"capabilities": {"auto_setup": False, "auto_launch": False, "settle_timeout_ms": 0, "capture_responses": True}})
        driver.launch_app("https://shop.test/")
        response = driver.wait_for_response("/api/orders", None, None, 2)
        driver.terminate()

    create = next(msg["params"] for msg in host.received if msg["method"] == "tabs.create")
    assert (create["url"], create["network"]) == ("https://shop.test/", NETWORK_BUFFERS)
    assert sent(host, "network.arm") == []
    assert response["body"] == {"n": 2}


def test_without_capture_responses_the_driver_neither_offers_the_wait_nor_arms_a_tab(broker):
    network = FakeNetwork()
    with FakeExtensionHost(label="Work", handler=network.handler) as host:
        driver = Chrome({"capabilities": ATTACH})
        driver.launch_app()
        driver.press_element(BUTTON)
        with pytest.raises(OpticsError) as refused:
            driver.wait_for_response("/api/orders", None, None, 1)
        with pytest.raises(OpticsError, match="capture_responses: true") as unlisted:
            driver.network_calls()
        driver.terminate()

    assert (refused.value.code, driver.supports("wait_for_response")) == (Code.E0105, False)
    assert (unlisted.value.code, driver.supports("network_calls")) == (Code.E0105, False)
    assert "capture_responses: true" in refused.value.message
    assert sent(host, "network.") == []
    assert Chrome({"capabilities": CAPTURE}).supports("wait_for_response") is True


def test_a_tab_chrome_lets_no_extension_debug_still_takes_the_press_and_the_wait_says_why(broker):
    network = FakeNetwork()
    network.arm_error = FakeError("not_scriptable", "Cannot access a chrome:// URL")
    with FakeExtensionHost(label="Work", handler=network.handler) as host:
        driver = Chrome({"capabilities": CAPTURE})
        driver.launch_app()
        driver.press_element(BUTTON)
        with pytest.raises(OpticsError) as refused:
            driver.wait_for_response("/api/orders", None, None, 1)
        with pytest.raises(OpticsError, match="Cannot access a chrome:// URL"):
            driver.network_calls()
        driver.terminate()

    assert "page.click" in [method for method, _ in sent(host)]
    assert refused.value.code == Code.E0105
    assert "Cannot access a chrome:// URL" in refused.value.message


def test_a_body_chrome_no_longer_keeps_is_reported_unavailable(broker):
    network = FakeNetwork()
    network.on_press.append(lambda: network.send(7, "evicted", body=None))
    with FakeExtensionHost(label="Work", handler=network.handler):
        driver = Chrome({"capabilities": CAPTURE})
        driver.launch_app()
        driver.press_element(BUTTON)
        response = driver.wait_for_response("/api/orders", None, 200, 2)
        driver.terminate()

    assert (response["body"], response["reason"]) == (None, "unavailable")


def test_a_press_that_moves_the_run_to_a_popup_arms_the_popup(broker):
    network = FakeNetwork()
    network.click_result = {"notices": [{"kind": "popup", "tabId": 8, "openerTabId": 7}]}
    with FakeExtensionHost(label="Work", handler=network.handler) as host:
        driver = Chrome({"capabilities": CAPTURE})
        driver.launch_app()
        driver.press_element(BUTTON)
        network.send(8, "popup", "https://shop.test/api/session", body=json.dumps({"signed_in": True}))
        response = driver.wait_for_response("/api/session", None, None, 2)
        driver.terminate()

    assert sent(host, "network.arm")[-1] == ("network.arm", 8)
    assert response["body"] == {"signed_in": True}


def test_a_run_that_attaches_again_after_it_ended_arms_the_tab_again(broker):
    network = FakeNetwork()
    with FakeExtensionHost(label="Work", handler=network.handler):
        driver = Chrome({"capabilities": CAPTURE})
        driver.launch_app()
        driver.terminate()
        driver.launch_app()
        # The page polls its orders by itself, with no action of the run.
        network.send(7, "poll")
        response = driver.wait_for_response("/api/orders", None, None, 2)
        driver.terminate()

    assert response["body"] == {"n": 2}


def test_a_popup_the_run_moves_to_while_a_press_looks_for_its_element_counts_the_press(broker):
    network = FakeNetwork()
    network.on_press.append(lambda: network.send(8, "popup", "https://shop.test/api/session", body=json.dumps({"signed_in": True})))
    # The popup opened after the last action; the press finds no button on the opener and moves to the popup.
    notices = [{"kind": "popup", "tabId": 8, "openerTabId": 7}]

    def handler(method: str, params: dict[str, Any]) -> Any:
        if method == "page.locate":
            return {"elements": [{"ref": "r1", "selector": "#go"}] if params["tabId"] == 8 else []}
        if method == "dialog.get":
            return {"notices": [notices.pop()] if notices else []}
        return network.handler(method, params)

    with FakeExtensionHost(label="Work", handler=handler):
        driver = Chrome({"capabilities": CAPTURE})
        driver.launch_app()
        driver.press_element("css=#go")
        response = driver.wait_for_response("/api/session", None, None, 2)
        driver.terminate()

    assert response["body"] == {"signed_in": True}


def test_a_zero_second_wait_claims_a_response_that_already_came(broker):
    network = FakeNetwork()
    network.on_press.append(lambda: network.send(7, "r1"))
    with FakeExtensionHost(label="Work", handler=network.handler):
        driver = Chrome({"capabilities": CAPTURE})
        driver.launch_app()
        driver.press_element(BUTTON)
        response = driver.wait_for_response("/api/orders", None, None, 0)
        started = time.monotonic()
        with pytest.raises(OpticsError) as missed:
            driver.wait_for_response("/api/never", None, None, 0)
        waited = time.monotonic() - started
        driver.terminate()

    assert response["body"] == {"n": 2}
    assert (missed.value.code, waited < 1.0) == (Code.E0401, True)


def test_a_wait_ends_at_its_timeout_though_bodies_read_slowly_and_leaves_the_rest_for_the_next_wait(broker):
    network = FakeNetwork()
    network.on_press.append(lambda: [network.send(7, f"r{n}", f"https://shop.test/api/item/{n}") for n in range(3)])

    def handler(method: str, params: dict[str, Any]) -> Any:
        if method == "network.body":
            # Each body takes 0.7 s to read; like the extension, a read stops at its timeoutMs, never under 500 ms.
            limit = max(0.5, params.get("timeoutMs", 5000) / 1000)
            time.sleep(min(0.7, limit))
            if limit < 0.7:
                raise FakeError("timeout", f"network.body did not finish within {limit * 1000:.0f} ms")
        return network.handler(method, params)

    with FakeExtensionHost(label="Work", handler=handler):
        driver = Chrome({"capabilities": CAPTURE})
        driver.launch_app()
        driver.press_element(BUTTON)
        started = time.monotonic()
        with pytest.raises(OpticsError) as missed:
            driver.wait_for_response("/api/never", None, None, 1)
        waited = time.monotonic() - started
        # A body read the timeout cut short is read again, not reported unavailable.
        bodies = [driver.wait_for_response(f"/api/item/{n}", None, None, 10)["body"] for n in range(3)]
        driver.terminate()

    assert (missed.value.code, waited < 2.0) == (Code.E0401, True)
    assert bodies == [{"n": 2}] * 3


def test_a_slow_network_take_is_bounded_by_the_wait_deadline_and_raises_the_shared_timeout(broker):
    network = FakeNetwork()
    take_timeouts: list[int] = []

    def handler(method: str, params: dict[str, Any]) -> Any:
        if method == "network.take":
            take_timeouts.append(params.get("timeoutMs", 0))
            raise FakeError("timeout", "network.take did not finish within limit")
        return network.handler(method, params)

    with FakeExtensionHost(label="Work", handler=handler):
        driver = Chrome({"capabilities": CAPTURE})
        driver.launch_app()
        driver.press_element(BUTTON)
        with pytest.raises(OpticsError) as missed:
            driver.wait_for_response("/api/never", None, None, 0.4)
        driver.terminate()

    assert take_timeouts
    assert max(take_timeouts) <= 450
    assert missed.value.code == Code.E0401
    assert "No response to '/api/never' came within 0.4s" in missed.value.message


def test_deferred_events_from_a_timed_out_wait_are_cleared_by_the_next_action(broker, monkeypatch):
    from optics_framework.common import network_capture
    from optics_framework.engines.drivers import chrome_network

    now = [1000.0]
    monkeypatch.setattr(chrome_network, "monotonic", lambda: now[0])
    monkeypatch.setattr(network_capture.time, "monotonic", lambda: now[0])
    network = FakeNetwork()
    # Two responses arrive after the first press on tab 7 (clock > 100); the first wait times out on old1's body.
    network.on_press.append(lambda: [network.send(7, "old1", "https://shop.test/api/old/1"), network.send(7, "old2", "https://shop.test/api/old/2")])
    slow = True

    def handler(method: str, params: dict[str, Any]) -> Any:
        if method == "network.body" and slow:
            now[0] += 0.5
            raise FakeError("timeout", "network.body timed out")
        if method == "tabs.create":
            # A new tab has its own renderer monotonic clock, lower than tab 7's.
            network.clock = 10.0
            armed = network.arm(8)
            return {"tab": {"id": 8, "title": "Second", "url": params["url"]}, "loaded": True, "network": armed}
        return network.handler(method, params)

    with FakeExtensionHost(label="Work", handler=handler):
        driver = Chrome({"capabilities": CAPTURE})
        driver.launch_app()
        driver.press_element(BUTTON)
        with pytest.raises(OpticsError, match="No response to '/api/never'"):
            driver.wait_for_response("/api/never", None, None, 0.2)
        # Opening a new tab arms fresh; tab 7's deferred backlog must not replay or match on tab 8.
        slow = False
        driver.launch_other_app("https://shop.test/other")
        with pytest.raises(OpticsError, match="No response to '/api/old/2'") as missed:
            driver.wait_for_response("/api/old/2", None, None, 0.0)
        driver.terminate()

    assert missed.value.code == Code.E0401


def test_a_popup_that_closes_before_arm_is_forgotten_without_killing_the_session(broker):
    network = FakeNetwork()
    network.click_result = {"notices": [{"kind": "popup", "tabId": 8, "openerTabId": 7}]}

    def handler(method: str, params: dict[str, Any]) -> Any:
        if method == "network.arm" and params.get("tabId") == 8:
            raise FakeError("no_tab", "Tab 8 is closed.", tabId=8)
        return network.handler(method, params)

    with FakeExtensionHost(label="Work", handler=handler):
        driver = Chrome({"capabilities": CAPTURE})
        driver.launch_app()
        driver.press_element(BUTTON)
        # Session stays usable on the opener tab.
        assert driver.window_titles() == []
        driver.terminate()


def test_releasing_a_hold_cleans_remaining_tabs_and_retains_transient_failures_for_retry(broker):
    network = FakeNetwork()
    released: list[int] = []
    fail_tab_7 = True

    def handler(method: str, params: dict[str, Any]) -> Any:
        if method == "tabs.create":
            return {"tab": {"id": 8, "title": "Second", "url": params["url"]}, "loaded": True}
        if method == "cdp.release":
            tab_id = params["tabId"]
            if tab_id == 7 and fail_tab_7:
                raise FakeError("timeout", "tab 7 busy")
            released.append(tab_id)
            return {"held": []}
        return network.handler(method, params)

    with FakeExtensionHost(label="Work", handler=handler):
        driver = Chrome({"capabilities": ATTACH})
        driver.launch_app()
        driver.launch_other_app("https://shop.test/two")
        driver.set_network("offline")
        with pytest.raises(OpticsError):
            driver.set_network("online")
        # Tab 8 was still released even though tab 7 failed.
        assert released == [8]
        fail_tab_7 = False
        driver.set_network("online")
        assert released == [8, 7]
        driver.terminate()


def test_mock_response_rejects_header_control_characters(broker):
    from optics_framework.optics import Optics

    with FakeExtensionHost(label="Work", handler=FakeNetwork().handler):
        cfg = {
            "driver_sources": [{"chrome": {"enabled": True, "capabilities": ATTACH}}],
            "elements_sources": [{"chrome_screen": {"enabled": True}}],
        }
        with Optics(cfg) as sdk:
            sdk.launch_app()
            with pytest.raises(OpticsError, match="content_type") as bad:
                sdk.mock_response("/api/orders", "200", "{}", "application/json\r\nX-Evil: 1")
            assert bad.value.code == Code.E0403
