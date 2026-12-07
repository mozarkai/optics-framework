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
        if self.path == "/v1/redirect":
            self.send_response(302)
            self.send_header("Location", "/v1/orders/101")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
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


@pytest.mark.parametrize(
    ("follow_redirects", "expected_status", "expected_paths"),
    [
        (True, 200, ["/v1/redirect", "/v1/orders/101"]),
        (False, 302, ["/v1/redirect"]),
    ],
    ids=["follow redirects by default", "disable redirects to inspect 302"],
)
def test_follow_redirects_option_controls_redirect_handling(
    tmp_path, backend, follow_redirects, expected_status, expected_paths,
):
    case = _run_api_project(tmp_path, backend, {
        "name": "Redirect check",
        "endpoint": "/redirect",
        "request": {"method": "GET", "follow_redirects": follow_redirects},
        "expected_result": {"expected_status": expected_status},
    })
    assert case.get("status") == "PASS"
    assert backend.seen_paths == expected_paths


def test_request_params_and_query_placeholders_are_percent_encoded_and_masked(tmp_path, backend):
    (tmp_path / "elements.csv").write_text(
        "Element_Name,Element_ID\n"
        "extra,x y+z\n"
        "query,a+b&admin=true\n"
        "api_token,secret+val&1\n",
        encoding="utf-8",
    )
    (tmp_path / "config.yaml").write_text(_CONFIG + "file_log: true\nlog_level: DEBUG\n")
    collection = {
        "name": "Orders",
        "base_url": f"http://127.0.0.1:{backend.server_port}/v1/",
        "apis": {
            "search": {
                "name": "Search orders",
                "endpoint": "/search?existing=${extra}",
                "request": {
                    "method": "GET",
                    "params": {
                        "q": "${query}",
                        "active": True,
                        "tag": ["a", "b"],
                        "skip": None,
                        "token": "${api_token}",
                    },
                },
                "expected_result": {"expected_status": 200},
            }
        },
    }
    (tmp_path / "test_cases").mkdir(exist_ok=True)
    (tmp_path / "modules").mkdir(exist_ok=True)
    (tmp_path / "api.yaml").write_text(json.dumps({"api": {"collections": {"orders": collection}}}))
    (tmp_path / "modules" / "modules.csv").write_text("module_name,module_step,param_1\nSearch,Invoke API,orders.search\n")
    (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nSearch API,Search\n")

    run_project(str(tmp_path), use_printer=False)

    suite = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot().find("testsuite")  # nosec B314
    assert suite is not None
    case = suite.find("testcase")
    assert case is not None
    assert case.get("status") == "PASS"
    assert backend.seen_paths == [
        "/v1/search?existing=x+y%2Bz&q=a%2Bb%26admin%3Dtrue&active=true&tag=a&tag=b&token=secret%2Bval%261"
    ]
    logs = (tmp_path / "execution_output" / "internal_logs.log").read_text(encoding="utf-8", errors="replace")
    assert "secret+val&1" not in logs
    assert "secret%2Bval%261" not in logs

    api_log = (tmp_path / "execution_output" / "api_details.log").read_text(encoding="utf-8")
    assert "secret+val&1" not in api_log
    assert "secret%2Bval%261" not in api_log
    assert "token=****" in api_log

    har_data = json.loads((tmp_path / "execution_output" / "api_details.har").read_text(encoding="utf-8"))
    har_req = har_data["log"]["entries"][0]["request"]
    assert "secret+val&1" not in har_req["url"]
    assert "secret%2Bval%261" not in har_req["url"]
    assert "token=****" in har_req["url"]
    assert {"name": "token", "value": "****"} in har_req["queryString"]
    assert all("secret" not in entry["value"] for entry in har_req["queryString"])
