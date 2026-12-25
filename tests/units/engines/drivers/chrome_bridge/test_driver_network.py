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
        # Each closed tab and the tab that opened it.
        self.closed: dict[int, int | None] = {}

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
        if tab in self.closed:
            opener = {} if self.closed[tab] is None else {"openerTabId": self.closed[tab]}
            raise FakeError("no_tab", f"Tab {tab} is closed.", tabId=tab, **opener)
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
        driver.terminate()

    assert (refused.value.code, driver.supports("wait_for_response")) == (Code.E0105, False)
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
    network.on_press.append(lambda: network.send(7, "r1"))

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
        # The press still counts there.
        response = driver.wait_for_response("/api/orders", None, None, 2)
        driver.terminate()

    assert response["body"] == {"n": 2}


SESSION = "https://shop.test/api/session"


def _in_sign_in_popup(network: FakeNetwork, caps: dict[str, Any] = CAPTURE) -> Chrome:
    """A run whose first press opened popup 8 from tab 7, and which is on the popup now."""
    network.click_result = {"notices": [{"kind": "popup", "tabId": 8, "openerTabId": 7}]}
    driver = Chrome({"capabilities": caps})
    driver.launch_app()
    driver.press_element(BUTTON)
    network.click_result = {}
    return driver


@pytest.mark.parametrize("caps", [ATTACH, CAPTURE], ids=["without capture", "with capture"])
def test_a_press_after_the_popup_closed_itself_goes_to_its_opener(broker, caps):
    network = FakeNetwork()
    with FakeExtensionHost(label="Work", handler=network.handler) as host:
        driver = _in_sign_in_popup(network, caps)
        network.closed[8] = 7
        driver.press_element(BUTTON)
        driver.terminate()

    assert sent(host, "page.click")[-1] == ("page.click", 7)


@pytest.mark.parametrize("opener_asks", ["before the wait", "during the wait", "after a look at the opener", "on a press there"])
def test_a_wait_after_the_popup_closed_itself_claims_the_openers_response(broker, opener_asks):
    network = FakeNetwork()
    takes = []

    def handler(method: str, params: dict[str, Any]) -> Any:
        if method == "network.take" and opener_asks == "during the wait":
            takes.append(params["tabId"])
            if len(takes) == 2:
                network.closed[8] = 7
            if len(takes) == 4:
                network.send(7, "me", SESSION, body='{"signed_in": true}')
        return network.handler(method, params)

    with FakeExtensionHost(label="Work", handler=handler):
        driver = _in_sign_in_popup(network)
        # Allow, in the popup: its answer closes the popup once the press is over, and the opener asks who signed in.
        driver.press_element(BUTTON)
        if opener_asks != "during the wait":
            network.closed[8] = 7
        if opener_asks == "on a press there":
            network.on_press.append(lambda: network.send(7, "me", SESSION, body='{"signed_in": true}'))
            driver.press_element(BUTTON)
        elif opener_asks != "during the wait":
            network.send(7, "me", SESSION, body='{"signed_in": true}')
        if opener_asks == "after a look at the opener":
            driver.page_source()
        response = driver.wait_for_response("/api/session", None, None, 3)
        driver.terminate()

    assert response["body"] == {"signed_in": True}


def test_back_on_the_opener_a_request_from_before_the_last_action_is_not_claimed(broker):
    network = FakeNetwork()
    with FakeExtensionHost(label="Work", handler=network.handler):
        driver = _in_sign_in_popup(network)
        # The opener polls while the run signs in; the press on Allow comes after it.
        network.send(7, "poll", SESSION)
        driver.press_element(BUTTON)
        network.closed[8] = 7
        with pytest.raises(OpticsError) as missed:
            driver.wait_for_response("/api/session", None, None, 0.5)
        driver.terminate()

    assert (missed.value.code, "within 0.5s" in missed.value.message) == (Code.E0401, True)


@pytest.mark.parametrize("popup_error", [None, FakeError("not_scriptable", "Cannot access a chrome:// URL")],
                         ids=["the run reads the popup", "Chrome lets no extension debug the popup"])
def test_the_response_to_the_press_that_opened_a_popup_is_claimed_once_when_the_popup_closes_itself(broker, popup_error):
    network = FakeNetwork()
    network.on_press.append(lambda: network.send(7, "r1"))

    def handler(method: str, params: dict[str, Any]) -> Any:
        if method == "network.arm" and params["tabId"] == 8 and popup_error is not None:
            raise popup_error
        return network.handler(method, params)

    with FakeExtensionHost(label="Work", handler=handler):
        driver = _in_sign_in_popup(network)
        network.closed[8] = 7
        response = driver.wait_for_response("/api/orders", None, None, 2)
        with pytest.raises(OpticsError) as again:
            driver.wait_for_response("/api/orders", None, None, 0)
        driver.terminate()

    assert (response["body"], again.value.code) == ({"n": 2}, Code.E0401)


def test_a_claimed_response_is_not_claimed_again_after_a_popup_no_action_opened_came_and_went(broker):
    network = FakeNetwork()
    network.on_press.append(lambda: network.send(7, "r1"))
    notices: list[dict[str, Any]] = []

    def handler(method: str, params: dict[str, Any]) -> Any:
        result = network.handler(method, params)
        return {**result, "notices": [notices.pop()]} if method == "page.source" and notices else result

    with FakeExtensionHost(label="Work", handler=handler) as host:
        driver = Chrome({"capabilities": CAPTURE})
        driver.launch_app()
        driver.press_element(BUTTON)
        driver.wait_for_response("/api/orders", None, None, 2)
        # The page opens a popup by itself, and the popup closes.
        notices.append({"kind": "popup", "tabId": 8, "openerTabId": 7})
        driver.page_source()
        network.closed[8] = 7
        with pytest.raises(OpticsError) as again:
            driver.wait_for_response("/api/orders", None, None, 0)
        network.send(7, "r2", body='{"n": 3}')
        later = driver.wait_for_response("/api/orders", None, None, 2)
        driver.terminate()

    assert ("network.arm", 8) in sent(host)
    assert (again.value.code, later["body"]) == (Code.E0401, {"n": 3})


def test_a_request_the_first_page_sent_while_a_popup_opened_another_is_claimed_when_both_have_closed(broker):
    network = FakeNetwork()
    with FakeExtensionHost(label="Work", handler=network.handler):
        driver = _in_sign_in_popup(network)
        # The press in the popup makes the first page ask who signed in, then opens a second popup.
        network.on_press.append(lambda: network.send(7, "me", SESSION, body='{"signed_in": true}'))
        network.click_result = {"notices": [{"kind": "popup", "tabId": 9, "openerTabId": 8}]}
        driver.press_element(BUTTON)
        network.closed.update({8: 7, 9: 8})
        response = driver.wait_for_response("/api/session", None, None, 2)
        driver.terminate()

    assert response["body"] == {"signed_in": True}


def test_back_on_the_opener_after_an_action_on_a_popup_chrome_would_not_debug_the_wait_says_so(broker):
    network = FakeNetwork()
    with FakeExtensionHost(label="Work", handler=network.handler):
        driver = _in_sign_in_popup(network)
        # The opener polls before the last action, whose start Chrome did not tell.
        network.send(7, "poll", SESSION)
        network.arm_error = FakeError("not_scriptable", "Cannot access a chrome:// URL")
        driver.press_element(BUTTON)
        network.closed[8] = 7
        driver.page_source()
        with pytest.raises(OpticsError) as unknown:
            driver.wait_for_response("/api/session", None, None, 0.5)
        # The next action on the opener counts from its own start.
        network.arm_error = None
        network.on_press.append(lambda: network.send(7, "me", SESSION, body='{"signed_in": true}'))
        driver.press_element(BUTTON)
        response = driver.wait_for_response("/api/session", None, None, 2)
        driver.terminate()

    assert unknown.value.code == Code.E0105
    assert "Cannot access a chrome:// URL" in unknown.value.message
    assert response["body"] == {"signed_in": True}


@pytest.mark.parametrize("refused", [{7}, {7, 8}], ids=["the opener", "the opener and the popup"])
def test_a_wait_back_on_an_opener_chrome_would_not_debug_says_why_it_cannot_read_it(broker, refused):
    network = FakeNetwork()

    def handler(method: str, params: dict[str, Any]) -> Any:
        if method == "network.arm" and params["tabId"] in refused:
            raise FakeError("not_scriptable", f"Chrome lets no extension debug tab {params['tabId']}.")
        return network.handler(method, params)

    with FakeExtensionHost(label="Work", handler=handler):
        driver = _in_sign_in_popup(network)
        network.closed[8] = 7
        with pytest.raises(OpticsError) as why:
            driver.wait_for_response("/api/session", None, None, 0.5)
        driver.terminate()

    assert why.value.code == Code.E0105
    assert "Chrome lets no extension debug tab 7." in why.value.message


def test_a_wait_on_a_tab_chrome_would_not_debug_says_when_the_browser_is_gone(broker):
    network = FakeNetwork()
    network.arm_error = FakeError("not_scriptable", "Cannot access a chrome:// URL")

    def handler(method: str, params: dict[str, Any]) -> Any:
        if method == "network.take":
            raise FakeError("not_connected", "The browser is not connected.")
        return network.handler(method, params)

    with FakeExtensionHost(label="Work", handler=handler):
        driver = Chrome({"capabilities": CAPTURE})
        driver.launch_app()
        with pytest.raises(OpticsError) as gone:
            driver.wait_for_response("/api/orders", None, None, 0.5)
        driver.terminate()

    assert gone.value.code == Code.E0106


@pytest.mark.parametrize("caps", [ATTACH, CAPTURE], ids=["without capture", "with capture"])
def test_a_run_whose_only_tab_closed_fails_its_press_and_launches_again(broker, caps):
    network = FakeNetwork()
    active = [7, 9]

    def handler(method: str, params: dict[str, Any]) -> Any:
        if method == "tabs.active":
            return {"tab": {"id": active.pop(0), "title": "Shop", "url": "https://shop.test/"}}
        return network.handler(method, params)

    with FakeExtensionHost(label="Work", handler=handler) as host:
        driver = Chrome({"capabilities": caps})
        driver.launch_app()
        network.closed[7] = None
        with pytest.raises(OpticsError) as gone:
            driver.press_element(BUTTON)
        driver.launch_app()
        driver.press_element(BUTTON)
        driver.terminate()

    assert gone.value.code == Code.E0106
    assert sent(host, "page.click")[-1] == ("page.click", 9)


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
