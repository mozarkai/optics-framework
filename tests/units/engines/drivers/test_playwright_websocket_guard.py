"""Remote-caller websocket guard: handshakes the HTTP route guard never sees."""
import asyncio
from types import SimpleNamespace

import pytest

pytest.importorskip("playwright")

from optics_framework.engines.drivers.playwright import Playwright  # noqa: E402

pytestmark = pytest.mark.white_box


class FakeWebSocketRoute:
    """A routed websocket: records whether optics closed it or connected it through."""

    def __init__(self, url):
        self.url = url
        self.closed = None
        self.connected = False

    async def close(self, code=1000, reason=""):
        self.closed = (code, reason)

    def connect_to_server(self):
        self.connected = True
        return self


class FakeContext:
    def __init__(self):
        self.web_socket_route = None

    async def route_web_socket(self, pattern, handler):
        self.web_socket_route = (pattern, handler)


def remote_driver(context=None):
    driver = Playwright({"capabilities": {"browser": "webkit", "action_timeout_ms": 400}})
    driver.event_sdk = SimpleNamespace(
        config_handler=SimpleNamespace(config=SimpleNamespace(remote_caller=True))
    )
    driver._context = context
    return driver


@pytest.mark.parametrize("url", [
    "ws://127.0.0.1:9222/devtools/page/1",
    "ws://169.254.169.254/latest/meta-data/",
    "wss://10.0.0.5/socket",
    "ws://192.168.1.1:2375/version",
])
def test_a_remote_websocket_to_a_private_host_is_closed(url):
    ws = FakeWebSocketRoute(url)

    asyncio.run(remote_driver()._guard_remote_websocket(ws))

    assert ws.closed == (1008, "blocked by optics remote-caller policy")
    assert not ws.connected


def test_an_allowlisted_websocket_is_connected_through(monkeypatch):
    monkeypatch.setenv("OPTICS_BROWSER_ALLOWED_HOSTS", "127.0.0.1")
    ws = FakeWebSocketRoute("ws://127.0.0.1:18765/echo")

    asyncio.run(remote_driver()._guard_remote_websocket(ws))

    assert ws.connected
    assert ws.closed is None


def test_the_guard_registers_itself_on_the_context():
    context = FakeContext()
    driver = remote_driver(context)

    asyncio.run(driver._guard_remote_websockets())

    pattern, handler = context.web_socket_route
    assert pattern == "**/*"
    assert handler == driver._guard_remote_websocket


def test_a_remote_webkit_launch_goes_through_the_network_guard():
    driver = remote_driver()

    async def attach():
        try:
            return await driver._attach_network_guard({})
        finally:
            if driver._network_guard is not None:
                await driver._network_guard.stop()

    guarded = asyncio.run(attach())

    assert guarded["proxy"]["server"].startswith("socks5://127.0.0.1:")
    assert "args" not in guarded
    assert "firefox_user_prefs" not in guarded


def test_an_old_playwright_without_websocket_routing_keeps_only_the_http_guard(caplog):
    driver = remote_driver(SimpleNamespace())

    asyncio.run(driver._guard_remote_websockets())  # no route_web_socket attribute

    assert "remote websocket guard unavailable" in caplog.text
