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
        if self.path == "/v1/oauth-redirect":
            self.send_response(302)
            self.send_header("Location", "/v1/cb?access_token=Tk9-abcd1234XYZ&state=s1")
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


def test_follow_redirects_false_masks_redirect_location_in_har(tmp_path, backend):
    (tmp_path / "config.yaml").write_text(_CONFIG + "file_log: true\n")
    case = _run_api_project(tmp_path, backend, {
        "name": "OAuth redirect check",
        "endpoint": "/oauth-redirect",
        "request": {"method": "GET", "follow_redirects": False},
        "expected_result": {"expected_status": 302},
    })
    assert case.get("status") == "PASS"
    assert backend.seen_paths == ["/v1/oauth-redirect"]
    har_text = (tmp_path / "execution_output" / "api_details.har").read_text(encoding="utf-8")
    assert "Tk9-abcd1234XYZ" not in har_text
    har_resp = json.loads(har_text)["log"]["entries"][0]["response"]
    assert har_resp["redirectURL"] == "/v1/cb?access_token=****&state=s1"
    location_headers = [h["value"] for h in har_resp["headers"] if h["name"].lower() == "location"]
    assert location_headers == ["/v1/cb?access_token=****&state=s1"]


def test_request_params_are_percent_encoded_and_masked_in_logs(tmp_path, backend):
    (tmp_path / "elements.csv").write_text(
        "Element_Name,Element_ID\n"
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
                "endpoint": "/search?existing=1",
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
        "/v1/search?existing=1&q=a%2Bb%26admin%3Dtrue&active=true&tag=a&tag=b&token=secret%2Bval%261"
    ]
    logs = (tmp_path / "execution_output" / "internal_logs.log").read_text(encoding="utf-8", errors="replace")
    assert "secret+val&1" not in logs
    assert "secret%2Bval%261" not in logs


def test_mapping_value_in_request_params_is_refused(tmp_path, backend):
    with pytest.raises(ValueError, match="mapping"):
        _run_api_project(tmp_path, backend, {
            "name": "Invalid params",
            "endpoint": "/search",
            "request": {"method": "GET", "params": {"f": {"a": 1}}},
            "expected_result": {"expected_status": 200},
        })
    assert backend.seen_paths == []
