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


class _Backend(BaseHTTPRequestHandler):
    server: _Server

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
        payload = json.dumps(None if self.path == "/v1/null" else {"status": "PENDING"}).encode("utf-8")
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


@pytest.mark.parametrize(
    ("path", "condition", "failure_message"),
    [
        pytest.param("$.status", "$ == 'PAID'", "JSONPath '$.status' found no match.", id="missing field"),
        pytest.param("$", "$ != None", "JSONPath assertion failed", id="root fails condition"),
        pytest.param("$", "$ == None", None, id="root matches null"),
    ],
)
def test_api_jsonpath_assertions_on_null_body(tmp_path, backend, path, condition, failure_message):
    case = _run_api_project(tmp_path, backend, {
        "name": "Check null response",
        "endpoint": "/null",
        "request": {"method": "GET"},
        "expected_result": {"jsonpath_assertions": [{"path": path, "condition": condition}]},
    })
    if failure_message is None:
        assert case.get("status") == "PASS"
    else:
        failure = case.find("failure")
        assert failure is not None
        assert failure.get("code") == "E0410"
        assert failure_message in failure.get("message", "")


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
    elapsed_ms = float(answered.group(1))
    # Permit minor scheduler jitter while retaining a meaningful slow-response check.
    assert elapsed_ms >= (_LATE_S * 1000) - 20
    har = json.loads((tmp_path / "execution_output" / "api_details.har").read_text())
    log_lines = (tmp_path / "execution_output" / "api_details.log").read_text(encoding="utf-8").splitlines()
    api_record = json.loads(log_lines[-1])
    assert api_record["elapsed_ms"] == elapsed_ms
    assert har["log"]["entries"][-1]["time"] == elapsed_ms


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


@pytest.mark.parametrize("default", [
    {"max_ms": _LIMIT_MS},
    {"expected_result": {"max_ms": _LIMIT_MS}},
    {"max_ms": _LIMIT_MS, "expected_result": {"max_ms": None}},
])
def test_global_default_max_ms_checks_api_without_own_expected_result(tmp_path, backend, default):
    _write_api_project(tmp_path, backend, {
        "name": "Late call",
        "endpoint": "/late",
        "request": {"method": "GET"},
    })
    api_path = tmp_path / "api.yaml"
    data = json.loads(api_path.read_text())
    data["api"]["global_defaults"] = default
    api_path.write_text(json.dumps(data))

    run_project(str(tmp_path), use_printer=False)
    case = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot().find("testsuite/testcase")
    assert case is not None
    step = case.find(".//kw[@status='FAIL']")
    assert step is not None
    assert step.get("code") == "E0410"
    assert "max_ms" in step.get("message", "")


def test_explicit_api_max_ms_overrides_project_default(tmp_path, backend):
    _write_api_project(tmp_path, backend, {
        "name": "Late call",
        "endpoint": "/late",
        "request": {"method": "GET"},
        "expected_result": {"max_ms": 5000},
    })
    api_path = tmp_path / "api.yaml"
    data = json.loads(api_path.read_text())
    data["api"]["global_defaults"] = {"max_ms": _LIMIT_MS}
    api_path.write_text(json.dumps(data))

    run_project(str(tmp_path), use_printer=False)
    case = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot().find("testsuite/testcase")
    assert case is not None
    assert case.get("status") == "PASS"


@pytest.mark.parametrize("bad_limit", [0, "800", True])
def test_invalid_global_max_ms_refused_before_network_request(tmp_path, backend, cli, bad_limit):
    _write_api_project(tmp_path, backend, {
        "name": "Read order",
        "endpoint": "/orders/101",
        "request": {"method": "GET"},
    })
    api_path = tmp_path / "api.yaml"
    data = json.loads(api_path.read_text())
    data["api"]["global_defaults"] = {"max_ms": bad_limit}
    api_path.write_text(json.dumps(data))

    result = cli("execute", str(tmp_path), "--no-use-printer")
    assert result.returncode != 0
    assert backend.seen_paths == []
