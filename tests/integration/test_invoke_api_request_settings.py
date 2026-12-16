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
        if self.path in ("/v1/hop", "/v1/redirect"):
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
    assert float(answered.group(1)) >= _LATE_S * 1000
    har = json.loads((tmp_path / "execution_output" / "api_details.har").read_text())
    assert har["log"]["entries"][-1]["time"] == float(answered.group(1))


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
