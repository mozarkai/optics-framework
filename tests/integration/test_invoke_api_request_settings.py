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
        if self.path == "/v1/orders-list":
            body = {"orders": [{"id": "A1", "price": 10}, {"id": "B2", "price": -5}]}
        elif self.path == "/v1/orders-valid":
            body = {"orders": [{"id": "A1", "price": 10}, {"id": "B2", "price": 25}]}
        elif self.path == "/v1/special":
            body = {
                "@": 8,
                "订单": 7,
                "value": "x",
                "nested": {
                    "@": [{"id": "B2", "price": 15}],
                    "订单": [{"id": "B2", "price": 20}],
                },
                "orders": [{"id": "A1", "value": "x"}],
            }
        else:
            body = {"status": "PENDING"}
        payload = json.dumps(body).encode("utf-8")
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


def test_jsonpath_filter_expressions_work_in_extract_and_assertions(tmp_path, backend):
    collection = {
        "name": "Orders",
        "base_url": f"http://127.0.0.1:{backend.server_port}/v1/",
        "apis": {
            "list_orders": {
                "name": "List orders",
                "endpoint": "/orders-list",
                "request": {"method": "GET"},
                "expected_result": {
                    "expected_status": 200,
                    "jsonpath_assertions": [{"path": "$.orders[?(@.id == 'A1')].price", "condition": "$ > 0"}],
                    "extract": {"picked_id": "$.orders[?(@.price < 0)].id"},
                },
            },
            "get_order": {
                "name": "Get order",
                "endpoint": "/orders/${picked_id}",
                "request": {"method": "GET"},
                "expected_result": {"expected_status": 200},
            },
        },
    }
    (tmp_path / "test_cases").mkdir(exist_ok=True)
    (tmp_path / "modules").mkdir(exist_ok=True)
    (tmp_path / "config.yaml").write_text(_CONFIG)
    (tmp_path / "api.yaml").write_text(json.dumps({"api": {"collections": {"orders": collection}}}))
    (tmp_path / "elements.csv").write_text("Element_Name,Element_ID\npicked_id,placeholder\n")
    (tmp_path / "modules" / "modules.csv").write_text(
        "module_name,module_step,param_1\n"
        "Check,Invoke API,orders.list_orders\n"
        "Check,Invoke API,orders.get_order\n"
    )
    (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nCheck API,Check\n")

    run_project(str(tmp_path), use_printer=False)

    suite = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot().find("testsuite")  # nosec B314
    assert suite is not None
    case = suite.find("testcase")
    assert case is not None
    assert case.get("status") == "PASS"
    assert backend.seen_paths == ["/v1/orders-list", "/v1/orders/B2"]


@pytest.mark.parametrize(
    ("endpoint", "path", "expected_status", "expected_code"),
    [
        ("/orders-valid", "$.orders[?(@.id == 'B2')].price", "PASS", None),
        ("/orders-list", "$.orders[?(@.id == 'B2')].price", "FAIL", "E0410"),
        ("/orders-list", "$.orders[?(@.id == 'MISSING')].price", "FAIL", "E0410"),
    ],
    ids=["filter matches and passes", "filter matches and fails", "filter matches nothing"],
)
def test_jsonpath_filter_assertions_check_matched_or_missing(tmp_path, backend, endpoint, path, expected_status, expected_code):
    case = _run_api_project(tmp_path, backend, {
        "name": "Check items",
        "endpoint": endpoint,
        "request": {"method": "GET"},
        "expected_result": {
            "expected_status": 200,
            "jsonpath_assertions": [{"path": path, "condition": "$ > 0"}],
        },
    })
    assert case.get("status") == expected_status
    failure = case.find("failure")
    if expected_code is None:
        assert failure is None
    else:
        assert failure is not None
        assert failure.get("code") == expected_code


@pytest.mark.parametrize(
    ("path", "condition", "expected_status", "expected_code"),
    [
        ("$.@", "$ == 8", "PASS", None),
        ("$.订单", "$ == 7", "PASS", None),
        ("$.nested.@[?(@.id == 'B2')].price", "$ == 15", "PASS", None),
        ("$.nested.订单[?(@.id == 'B2')].price", "$ == 20", "PASS", None),
        ("$.orders[?(@.value == 'x')].`this`.id", "$ == 'A1'", "PASS", None),
        ("$.orders[/id][?(@.value == 'x')].id", "$ == 'A1'", "PASS", None),
        ("$.value * 1000000000", "$ == 'x'", "FAIL", "E0406"),
        ("$.orders[?(@.value * 1000000000 == 'x')].id", "$ == 'A1'", "FAIL", "E0406"),
        ("$.orders[?(@.id =~ '^(A+)+$')].id", "$ == 'A1'", "FAIL", "E0406"),
        ("$.value.`sub(/^(a+)+$/, x)`", "$ == 'x'", "FAIL", "E0406"),
    ],
    ids=[
        "literal at field",
        "cjk unquoted field",
        "literal at field with filter",
        "cjk field with filter",
        "explicit this preserved after filter",
        "sorted this preserved after filter",
        "unbounded arithmetic rejected",
        "arithmetic inside filter rejected",
        "regex filter rejected",
        "regex sub rejected",
    ],
)
def test_jsonpath_preserves_literal_at_cjk_fields_and_blocks_arithmetic(
    tmp_path, backend, path, condition, expected_status, expected_code,
):
    case = _run_api_project(tmp_path, backend, {
        "name": "Special JSONPath",
        "endpoint": "/special",
        "request": {"method": "GET"},
        "expected_result": {
            "expected_status": 200,
            "jsonpath_assertions": [{"path": path, "condition": condition}],
        },
    })
    assert case.get("status") == expected_status
    failure = case.find("failure")
    if expected_code is None:
        assert failure is None
    else:
        assert failure is not None
        assert failure.get("code") == expected_code
