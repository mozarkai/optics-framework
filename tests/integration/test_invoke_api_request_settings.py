import gzip
import json
import threading
import xml.etree.ElementTree as ET  # nosec B405
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from optics_framework.helper.execute import run_project

_CONFIG = """\
driver_sources:
  - selenium:
      enabled: false
      capabilities: {}
elements_sources:
  - selenium_find_element:
      enabled: false
      capabilities: {}
"""


class _Server(ThreadingHTTPServer):
    seen_paths: list[str]
    release_slow: threading.Event


class _Backend(BaseHTTPRequestHandler):
    server: _Server

    def do_GET(self):
        self.server.seen_paths.append(self.path)
        if self.path == "/v1/slow":
            self.server.release_slow.wait(timeout=5)
        status = 500 if self.path == "/v1/error" else 200
        payload = json.dumps({"status": "PENDING"}).encode("utf-8")
        if self.path == "/v1/chunked":
            self.protocol_version = "HTTP/1.1"
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        if self.path in ("/v1/compressed", "/v1/chunked"):
            payload = gzip.compress(payload)
            self.send_header("Content-Encoding", "gzip")
        if self.path == "/v1/chunked":
            self.send_header("Transfer-Encoding", "chunked")
            payload = f"{len(payload):X}\r\n".encode() + payload + b"\r\n0\r\n\r\n"
        else:
            self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        try:
            self.wfile.write(payload)
        except BrokenPipeError:
            pass

    def log_message(self, *args):
        pass


@pytest.fixture
def backend():
    server = _Server(("127.0.0.1", 0), _Backend)
    server.seen_paths = []
    server.release_slow = threading.Event()
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    yield server
    server.release_slow.set()
    server.shutdown()
    server.server_close()


def _run_api_project(tmp_path, backend: _Server, api_def: dict) -> ET.Element:
    collection = {
        "name": "Orders",
        "base_url": f"http://127.0.0.1:{backend.server_port}/v1/",
        "apis": {"call": api_def},
    }
    (tmp_path / "test_cases").mkdir(exist_ok=True)
    (tmp_path / "modules").mkdir(exist_ok=True)
    (tmp_path / "config.yaml").write_text(_CONFIG)
    (tmp_path / "api.yaml").write_text(json.dumps({"api": {"collections": {"orders": collection}}}))
    (tmp_path / "modules" / "modules.csv").write_text("module_name,module_step,param_1\nCall,Invoke API,orders.call\n")
    (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nCheck API,Call\n")
    run_project(str(tmp_path), use_printer=False)
    suite = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot().find("testsuite")  # nosec B314
    assert suite is not None
    case = suite.find("testcase")
    assert case is not None
    return case


@pytest.mark.parametrize("endpoint", ["/plain", "/compressed", "/chunked"])
def test_har_distinguishes_transferred_and_decoded_response_sizes(tmp_path, backend, endpoint):
    case = _run_api_project(tmp_path, backend, {
        "name": "Get order",
        "endpoint": endpoint,
        "request": {"method": "GET"},
    })
    assert case.get("status") == "PASS"
    har = next(tmp_path.rglob("api_details.har"))
    response = json.loads(har.read_text(encoding="utf-8"))["log"]["entries"][0]["response"]
    decoded = json.dumps({"status": "PENDING"}).encode("utf-8")
    sent = gzip.compress(decoded) if endpoint == "/compressed" else decoded
    assert response["content"]["size"] == len(decoded)
    assert response["bodySize"] == (-1 if endpoint == "/chunked" else len(sent))


def test_relative_and_absolute_urls_reach_expected_wire_path(tmp_path, backend):
    case = _run_api_project(tmp_path, backend, {
        "name": "Get order",
        "endpoint": "/orders/101?limit=2",
        "request": {"method": "GET"},
        "expected_result": {"expected_status": 200, "jsonpath_assertions": [{"path": "$.status", "condition": "$ == 'PENDING'"}]},
    })
    assert case.get("status") == "PASS"
    assert backend.seen_paths == ["/v1/orders/101?limit=2"]

    override_case = _run_api_project(tmp_path, backend, {
        "name": "Override URL",
        "endpoint": f"http://127.0.0.1:{backend.server_port}/override/99?full=1",
        "request": {"method": "GET"},
        "expected_result": {"expected_status": 200},
    })
    assert override_case.get("status") == "PASS"
    assert backend.seen_paths[-1] == "/override/99?full=1"


def test_configured_request_timeout_is_honored_end_to_end(tmp_path, backend):
    case = _run_api_project(tmp_path, backend, {
        "name": "Slow call",
        "endpoint": "/slow",
        "request": {"method": "GET", "timeout": 1},
    })
    failure = case.find("failure")
    assert failure is not None
    assert failure.get("code") == "E0401"


@pytest.mark.parametrize(
    ("endpoint", "expected_result", "expected_code"),
    [
        ("/error", {"expected_status": 200}, "E0410"),
        ("/orders/101", {"expected_status": 200, "jsonpath_assertions": [{"path": "$.status", "condition": "$ == 'PAID'"}]}, "E0410"),
        ("/orders/101", {"expected_status": 200, "jsonpath_assertions": [{"path": "$.missing", "condition": "$ == 'PAID'"}]}, "E0410"),
        ("/orders/101", {"expected_status": 200, "jsonpath_assertions": [{"path": "$.[", "condition": "$ == 'PAID'"}]}, "E0503"),
    ],
    ids=["status mismatch", "jsonpath condition failed", "jsonpath no match", "invalid jsonpath"],
)
def test_api_assertion_and_definition_failures_report_junit_code(tmp_path, backend, endpoint, expected_result, expected_code):
    case = _run_api_project(tmp_path, backend, {
        "name": "Check response",
        "endpoint": endpoint,
        "request": {"method": "GET"},
        "expected_result": expected_result,
    })
    failure = case.find("failure")
    assert failure is not None
    assert failure.get("code") == expected_code
