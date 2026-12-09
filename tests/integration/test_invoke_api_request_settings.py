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
    seen_bodies: list[object]
    release_slow: threading.Event


class _Backend(BaseHTTPRequestHandler):
    server: _Server

    def do_POST(self):
        self.server.seen_bodies.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
        self.do_GET()

    def do_GET(self):
        self.server.seen_paths.append(self.path)
        if self.path == "/v1/slow":
            self.server.release_slow.wait(timeout=5)
        status = 500 if self.path == "/v1/error" else 200
        payload = json.dumps({"status": "PENDING"}).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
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
    server.seen_bodies = []
    server.release_slow = threading.Event()
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    yield server
    server.release_slow.set()
    server.shutdown()
    server.server_close()


def _run_api_project(tmp_path, backend: _Server, api_def: dict, *, yaml_body: str | None = None) -> ET.Element:
    collection = {
        "name": "Orders",
        "base_url": f"http://127.0.0.1:{backend.server_port}/v1/",
        "apis": {"call": api_def},
    }
    (tmp_path / "test_cases").mkdir(exist_ok=True)
    (tmp_path / "modules").mkdir(exist_ok=True)
    (tmp_path / "config.yaml").write_text(_CONFIG)
    api_yaml = json.dumps({"api": {"collections": {"orders": collection}}})
    if yaml_body is not None:
        api_yaml = api_yaml.replace('"BODY_FIXTURE"', yaml_body)
    (tmp_path / "api.yaml").write_text(api_yaml)
    (tmp_path / "modules" / "modules.csv").write_text("module_name,module_step,param_1\nCall,Invoke API,orders.call\n")
    (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nCheck API,Call\n")
    run_project(str(tmp_path), use_printer=False)
    suite = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot().find("testsuite")  # nosec B314
    assert suite is not None
    case = suite.find("testcase")
    assert case is not None
    return case


def test_mapping_body_uses_json_scalar_rules_on_the_wire(tmp_path, backend):
    case = _run_api_project(tmp_path, backend, {
        "name": "Post order",
        "endpoint": "/orders",
        "request": {"method": "POST", "body": "BODY_FIXTURE"},
        "expected_result": {"expected_status": 200},
    }, yaml_body=(
        '{zip: &zip 0123, starts: 12:30, answer: NO, qty: 2, price: 10.5, active: true, '
        'nested: {values: [false, null, -4, 1e2, plain, *zip, "true", !!int 0123]}}'
    ))
    assert case.get("status") == "PASS"
    assert backend.seen_bodies == [{
        "zip": "0123", "starts": "12:30", "answer": "NO", "qty": 2, "price": 10.5,
        "active": True, "nested": {"values": [False, None, -4, 100.0, "plain", "0123", "true", 83]},
    }]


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
