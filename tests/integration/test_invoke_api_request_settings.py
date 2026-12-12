import json
import re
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


# How long /late and /hop hold their answer, well over the limit the slow-answer rows set; release_late ends the
# hold early only when the server stops.
_LATE_S = 0.3
_LIMIT_MS = 100


class _Server(ThreadingHTTPServer):
    seen_paths: list[str]
    release_slow: threading.Event
    release_late: threading.Event
    redirect: tuple[int, str]


class _Backend(BaseHTTPRequestHandler):
    server: _Server

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        if self.path.startswith("/v1/redirect?"):
            status, location = self.server.redirect
            payload = b'{"status":"REDIRECTING","access_token":"test-redirect-body-123"}'
            self.send_response(status)
            self.send_header("Location", location)
            self.send_header("Set-Cookie", "sid=test-redirect-cookie")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        self.do_GET()

    def do_GET(self):
        self.server.seen_paths.append(self.path)
        if self.path == "/v1/slow":
            self.server.release_slow.wait(timeout=5)
        if self.path in ("/v1/late", "/v1/hop"):
            self.server.release_late.wait(timeout=_LATE_S)
        if self.path == "/v1/hop":
            self.send_response(302)
            self.send_header("Location", "/v1/orders/101")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        status = 500 if self.path == "/v1/error" else 200
        body = {"status": "PENDING"}
        if self.path.startswith("/v1/orders/101?job=42"):
            body["access_token"] = "test-final-body-456"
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
    server.release_late = threading.Event()
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    yield server
    server.release_slow.set()
    server.release_late.set()
    server.shutdown()
    server.server_close()


def _write_api_project(tmp_path, backend: _Server, api_def: dict) -> None:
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


def _run_api_project(tmp_path, backend: _Server, api_def: dict) -> ET.Element:
    _write_api_project(tmp_path, backend, api_def)
    run_project(str(tmp_path), use_printer=False)
    suite = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot().find("testsuite")  # nosec B314
    assert suite is not None
    case = suite.find("testcase")
    assert case is not None
    return case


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


@pytest.mark.parametrize("endpoint", ["/late", "/hop"], ids=["slow answer", "slow redirect hop"])
def test_max_ms_fails_a_response_slower_than_the_limit(tmp_path, backend, endpoint):
    def call_within(max_ms: int) -> ET.Element:
        return _run_api_project(tmp_path, backend, {
            "name": "Read order",
            "endpoint": endpoint,
            "request": {"method": "GET"},
            "expected_result": {"expected_status": 200, "max_ms": max_ms},
        })

    assert call_within(5000).get("status") == "PASS"
    step = call_within(_LIMIT_MS).find(".//kw[@status='FAIL']")
    assert step is not None
    assert step.get("code") == "E0410"
    answered = re.fullmatch(
        rf"API 'Read order' answered in ([\d.]+) ms, over its max_ms of {_LIMIT_MS} ms\.", step.get("message", ""),
    )
    assert answered is not None, step.get("message")
    assert float(answered.group(1)) >= _LATE_S * 1000
    har = json.loads((tmp_path / "execution_output" / "api_details.har").read_text())
    entry_count = 2 if endpoint == "/late" else 4
    assert len(har["log"]["entries"]) == entry_count
    failed_call = har["log"]["entries"][entry_count // 2:]
    assert sum(entry["time"] for entry in failed_call) == pytest.approx(float(answered.group(1)), abs=0.001)


@pytest.mark.parametrize(
    ("status", "final_method", "cross_origin"),
    [(301, "GET", False), (302, "GET", False), (303, "GET", False),
     (307, "POST", False), (308, "POST", False), (302, "GET", True)],
    ids=["301", "302", "303", "307", "308", "302-cross-origin"],
)
def test_api_har_records_each_redirect_exchange(tmp_path, backend, status, final_method, cross_origin):
    base_url = f"http://127.0.0.1:{backend.server_port}"
    final_origin = f"http://localhost:{backend.server_port}" if cross_origin else base_url
    final_path = "/v1/orders/101?job=42&%61ccess_token=redirect-query-123&ref=test%2Dredirect%2Dbody%2D123"
    safe_final_path = "/v1/orders/101?job=42&access_token=****&ref=****"
    final_url = final_origin + final_path
    backend.redirect = (status, final_url if cross_origin else final_path)
    text = "caf\u00e9"
    authorization = "Bearer test-redirect-auth"
    api_key = "test-redirect-api-value"
    _write_api_project(tmp_path, backend, {
        "name": "Follow redirect",
        "endpoint": "/redirect?api_key=config-query-123",
        "request": {
            "method": "POST",
            "headers": {"Authorization": authorization, "X-Api-Key": api_key, "Content-Type": "text/plain"},
            "body": text,
        },
        "expected_result": {
            "expected_status": 200,
            "jsonpath_assertions": [{"path": "$.status", "condition": "$ == 'PENDING'"}],
        },
    })
    assert run_project(str(tmp_path), use_printer=False)

    raw_har = (tmp_path / "execution_output" / "api_details.har").read_text(encoding="utf-8")
    first, final = json.loads(raw_har)["log"]["entries"]
    assert (first["request"]["method"], first["request"]["url"], first["response"]["status"]) == (
        "POST", base_url + "/v1/redirect?api_key=****", status,
    )
    safe_location = final_origin + safe_final_path if cross_origin else safe_final_path
    assert first["response"]["redirectURL"].replace("%61", "a") == safe_location
    assert first["request"]["queryString"] == [{"name": "api_key", "value": "****"}]
    assert (final["request"]["method"], final["request"]["url"], final["response"]["status"]) == (
        final_method, final_origin + safe_final_path, 200,
    )
    assert final["request"]["queryString"] == [
        {"name": "job", "value": "42"},
        {"name": "access_token", "value": "****"},
        {"name": "ref", "value": "****"},
    ]
    post_data = {"mimeType": "text/plain", "text": text}
    assert first["request"]["postData"] == post_data
    assert final["request"]["postData"] == (post_data if final_method == "POST" else None)
    assert final["request"]["bodySize"] == (len(text.encode("utf-8")) if final_method == "POST" else 0)

    first_headers = {header["name"].lower(): header["value"] for header in first["request"]["headers"]}
    first_response_headers = {header["name"].lower(): header["value"] for header in first["response"]["headers"]}
    final_headers = {header["name"].lower(): header["value"] for header in final["request"]["headers"]}
    assert first_headers["authorization"] == first_headers["x-api-key"] == "***"
    assert first_response_headers["set-cookie"] == "***"
    assert first_response_headers["location"].replace("%61", "a") == safe_location
    assert all(value not in raw_har for value in ("config-query-123", "redirect-query-123", "test%2Dredirect%2Dbody%2D123"))
    if cross_origin:
        assert "authorization" not in final_headers
        assert "x-api-key" not in final_headers
    assert authorization not in raw_har
    assert api_key not in raw_har
    assert "test-redirect-cookie" not in raw_har
    assert first["response"]["content"]["text"] == '{"status":"REDIRECTING","access_token":"****"}'
    assert final["response"]["content"]["text"] == '{"status": "PENDING", "access_token": "****"}'


@pytest.mark.parametrize("max_ms", [0, "800", True], ids=["zero", "text", "boolean"])
def test_an_invalid_max_ms_stops_the_run_before_any_request(tmp_path, backend, cli, max_ms):
    _write_api_project(tmp_path, backend, {
        "name": "Read order",
        "endpoint": "/orders/101",
        "request": {"method": "GET", "headers": {"Authorization": "Bearer s3cr3t-T0KEN"}},
        "expected_result": {"expected_status": 200, "max_ms": max_ms},
    })
    result = cli("execute", str(tmp_path), "--no-use-printer")
    shown = result.stdout + result.stderr
    assert result.returncode != 0
    assert "expected_result.max_ms" in "".join(shown.split())
    assert "s3cr3t" not in shown
    assert backend.seen_paths == []
