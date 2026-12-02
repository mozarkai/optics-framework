"""Network capture journeys: a page loads data from a local HTTP server and the suite asserts on the responses."""

import http.server
import os
import threading

import pytest

pytest.importorskip("playwright.async_api")

from optics_framework.helper.execute import run_project  # noqa: E402

pytestmark = pytest.mark.black_box

PAGE = """<!doctype html>
<html><body>
<button id="load-orders" onclick="load('/api/orders')">Load orders</button>
<button id="load-broken" onclick="load('/api/broken')">Load broken</button>
<button id="load-flaky" onclick="loadFlaky()">Load flaky</button>
<button id="open-stream" onclick="fetch('/api/stream')">Open stream</button>
<button id="release-flaky" onclick="fetch('/api/release-flaky')">Release flaky</button>
<button id="load-moved" onclick="load('/api/moved')">Load moved</button>
<button id="release-moved" onclick="fetch('/api/release-moved')">Release moved</button>
<button id="open-mix" onclick="fetch('/api/mix/stream')">Open mix stream</button>
<button id="load-mix" onclick="fetch('/api/mix/data')">Load mix data</button>
<pre id="result"></pre>
<script>
  async function load(url) {
    const response = await fetch(url);
    document.getElementById('result').textContent = await response.text();
  }
  async function loadFlaky() {
    let response = await fetch('/api/flaky');
    if (!response.ok) response = await fetch('/api/flaky');
    document.getElementById('result').textContent = await response.text();
  }
</script>
</body></html>
"""

ORDERS = '{"orders": [{"id": "Order #1042"}]}'


STREAMS_OPEN = threading.Event()
RETRY_RELEASED = threading.Event()
MOVE_RELEASED = threading.Event()


class _Handler(http.server.BaseHTTPRequestHandler):
    flaky_calls = 0
    flaky_lock = threading.Lock()

    def do_GET(self):
        if self.path == "/":
            self._send(200, "text/html", PAGE)
        elif self.path == "/api/orders":
            self._send(200, "application/json", ORDERS)
        elif self.path == "/api/broken":
            self._send(500, "text/plain", "database offline")
        elif self.path == "/api/flaky":
            self._flaky()
        elif self.path in ("/api/stream", "/api/mix/stream"):
            self._stream()
        elif self.path == "/api/mix/data":
            self._send(200, "application/json", ORDERS)
        elif self.path == "/api/release-flaky":
            RETRY_RELEASED.set()
            self._send(200, "text/plain", "released")
        elif self.path == "/api/moved":
            self.send_response(302)
            self.send_header("Location", "/api/moved/final")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path == "/api/moved/final":
            MOVE_RELEASED.wait(30)
            self._send(200, "application/json", ORDERS)
        elif self.path == "/api/release-moved":
            MOVE_RELEASED.set()
            self._send(200, "text/plain", "released")
        else:
            self._send(404, "text/plain", "not found")

    def _flaky(self):
        # The first call fails at once. The retry is held until the suite releases it, so the failure is the
        # latest response for as long as the suite needs to observe it.
        with _Handler.flaky_lock:
            _Handler.flaky_calls += 1
            first = _Handler.flaky_calls == 1
        if first:
            self._send(503, "text/plain", "busy")
        else:
            RETRY_RELEASED.wait(30)
            self._send(200, "application/json", ORDERS)

    def _stream(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(b"data: tick\n\n")
        self.wfile.flush()
        STREAMS_OPEN.wait(30)

    def _send(self, status, content_type, body):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, format, *args):
        pass


@pytest.fixture(scope="module")
def site_url():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/"
    STREAMS_OPEN.set()
    RETRY_RELEASED.set()
    MOVE_RELEASED.set()
    server.shutdown()
    server.server_close()


@pytest.fixture(scope="module", autouse=True)
def _require_chromium():
    import asyncio
    from playwright.async_api import async_playwright

    async def launch():
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            await browser.close()
    try:
        asyncio.run(launch())
    except Exception as e:
        if os.environ.get("CI"):
            raise
        pytest.skip(f"Chromium is not installed for Playwright: {e}")


CONFIG = """\
driver_sources:
  - playwright:
      enabled: true
      capabilities:
        headless: true
        element_timeout_ms: 3000
elements_sources:
  - playwright_find_element:
      enabled: true
  - playwright_page_source:
      enabled: true
"""

TEST_CASES = """\
test_case,test_step
Suite Setup,Open Site
Orders,Load Orders
Suite Teardown,Close Site
"""

ELEMENTS = """\
Element_Name,Element_ID
load_orders,#load-orders
load_broken,#load-broken
load_flaky,#load-flaky
release_flaky,#release-flaky
load_moved,#load-moved
release_moved,#release-moved
open_stream,#open-stream
open_mix,#open-mix
load_mix,#load-mix
"""


def _project(tmp_path, site_url, steps):
    modules = [
        "module_name,module_step,param_1",
        f"Open Site,Launch App,{site_url}",
        *(f"Load Orders,{step}" for step in steps),
        "Close Site,Close And Terminate App",
    ]
    files = {
        "config.yaml": CONFIG,
        "test_cases/test_cases.csv": TEST_CASES,
        "modules/modules.csv": "\n".join(modules) + "\n",
        "test_data/elements.csv": ELEMENTS,
    }
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return str(tmp_path)


@pytest.mark.parametrize(
    ("assertion", "passes"),
    [
        ("Assert Network Response,/api/orders,200,Order #1042", True),
        ("Assert Network Response,/api/orders,200", True),
        ("Assert Network Response,/api/orders,200,Order #9999,2", False),
        ("Assert Network Response,/api/broken,200,database offline,2", False),
        ("Assert Network Response,/api/orders,500,Order #1042,2", False),
    ],
    ids=["status_and_body", "status_only", "body_missing", "wrong_status", "status_mismatch_on_success"],
)
def test_a_suite_asserts_the_response_a_page_loaded(tmp_path, site_url, assertion, passes):
    pattern = assertion.split(",")[1]
    button = "${load_broken}" if pattern == "/api/broken" else "${load_orders}"
    steps = [
        f"Capture Network Responses,{pattern}",
        f"Press Element,{button}",
        assertion,
    ]
    assert run_project(_project(tmp_path, site_url, steps), use_printer=False) is passes


def test_an_assertion_waits_for_the_retry_that_succeeds(tmp_path, site_url):
    _Handler.flaky_calls = 0
    RETRY_RELEASED.clear()
    steps = [
        "Capture Network Responses,/api/flaky",
        "Press Element,${load_flaky}",
        "Assert Network Response,/api/flaky,503,busy,5",
        "Press Element,${release_flaky}",
        "Assert Network Response,/api/flaky,200,Order #1042,10",
    ]
    assert run_project(_project(tmp_path, site_url, steps), use_printer=False) is True


def test_an_assertion_keeps_waiting_when_the_latest_response_has_no_body_to_read(tmp_path, site_url):
    _Handler.flaky_calls = 0
    MOVE_RELEASED.clear()
    steps = [
        "Capture Network Responses,/api/moved",
        "Press Element,${load_moved}",
        "Assert Network Response,/api/moved,302",
        "Press Element,${release_moved}",
        "Assert Network Response,/api/moved,200,Order #1042,10",
    ]
    assert run_project(_project(tmp_path, site_url, steps), use_printer=False) is True


def test_a_stream_passes_on_its_status_alone(tmp_path, site_url):
    steps = [
        "Capture Network Responses,/api/stream",
        "Press Element,${open_stream}",
        "Assert Network Response,/api/stream,200",
    ]
    assert run_project(_project(tmp_path, site_url, steps), use_printer=False) is True


def test_a_stream_body_check_fails_at_the_timeout(tmp_path, site_url):
    steps = [
        "Capture Network Responses,/api/stream",
        "Press Element,${open_stream}",
        "Assert Network Response,/api/stream,200,data: tick,2",
    ]
    assert run_project(_project(tmp_path, site_url, steps), use_printer=False) is False


def test_a_newer_response_replaces_a_stream_whose_body_is_still_pending(tmp_path, site_url):
    steps = [
        "Capture Network Responses,/api/mix",
        "Press Element,${open_mix}",
        "Assert Network Response,/api/mix,200",
        "Press Element,${load_mix}",
        "Assert Network Response,/api/mix,200,Order #1042,10",
    ]
    assert run_project(_project(tmp_path, site_url, steps), use_printer=False) is True


def test_a_response_captured_before_its_request_is_not_asserted_after_the_capture_restarts(tmp_path, site_url):
    steps = [
        "Capture Network Responses,/api/orders",
        "Press Element,${load_orders}",
        "Assert Network Response,/api/orders,200,Order #1042,10",
        "Capture Network Responses,/api/orders",
        "Assert Network Response,/api/orders,200,Order #1042,2",
    ]
    assert run_project(_project(tmp_path, site_url, steps), use_printer=False) is False
