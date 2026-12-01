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
<pre id="result"></pre>
<script>
  async function load(url) {
    const response = await fetch(url);
    document.getElementById('result').textContent = await response.text();
  }
</script>
</body></html>
"""

ORDERS = '{"orders": [{"id": "Order #1042"}]}'


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/":
            self._send(200, "text/html", PAGE)
        elif self.path == "/api/orders":
            self._send(200, "application/json", ORDERS)
        elif self.path == "/api/broken":
            self._send(500, "text/plain", "database offline")
        else:
            self._send(404, "text/plain", "not found")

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
        ("Assert Network Response,/api/orders,200,Order #9999", False),
        ("Assert Network Response,/api/broken,200", False),
        ("Assert Network Response,/api/orders,500", False),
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


def test_a_response_captured_before_its_request_is_not_asserted_after_the_capture_restarts(tmp_path, site_url):
    steps = [
        "Capture Network Responses,/api/orders",
        "Press Element,${load_orders}",
        "Assert Network Response,/api/orders,200,Order #1042,10",
        "Capture Network Responses,/api/orders",
        "Assert Network Response,/api/orders,200,Order #1042,2",
    ]
    assert run_project(_project(tmp_path, site_url, steps), use_printer=False) is False
