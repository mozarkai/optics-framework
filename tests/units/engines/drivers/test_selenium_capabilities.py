"""Configured browser options survive WebDriver session creation."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.eventSDK import EventSDK
from optics_framework.engines.drivers.selenium import SeleniumDriver

pytestmark = pytest.mark.black_box


@pytest.fixture
def webdriver_server():
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received.append(body["capabilities"]["alwaysMatch"])
            self.reply({"sessionId": "options-test", "capabilities": received[-1]})

        def do_DELETE(self):
            self.reply(None)

        def reply(self, value):
            payload = json.dumps({"value": value}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", received
        finally:
            server.shutdown()
            thread.join(timeout=5)


@pytest.mark.parametrize(("browser", "key", "options"), [
    ("chrome", "goog:chromeOptions", {
        "args": ["--headless=new"],
        "binary": "/browsers/chrome",
        "prefs": {"intl.accept_languages": "fr"},
    }),
    ("firefox", "moz:firefoxOptions", {
        "args": ["-headless"],
        "binary": "/browsers/firefox",
        "prefs": {"intl.accept_languages": "fr"},
        "profile": "UEsFBgAAAAAAAAAAAAAAAAAAAAAAAA==",
        "log": {"level": "trace"},
    }),
])
def test_configured_browser_options_reach_the_session_request(webdriver_server, browser, key, options):
    url, received = webdriver_server
    driver = SeleniumDriver(
        {"url": url, "capabilities": {"browserName": browser, key: options}},
        event_sdk=EventSDK(ConfigHandler(Config())),
    )
    try:
        driver.start_session()
        assert len(received) == 1
        assert received[0]["browserName"] == browser
        for name, value in options.items():
            actual = received[0][key].get(name)
            if name == "args":
                assert all(arg in (actual or []) for arg in value)
            elif isinstance(value, dict):
                assert value.items() <= (actual or {}).items()
            else:
                assert actual == value
    finally:
        driver.terminate()
