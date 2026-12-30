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
    seen_requests: list[dict]
    release_slow: threading.Event
    release_late: threading.Event
    tenants: list[list[str]]


class _Backend(BaseHTTPRequestHandler):
    server: _Server

    def _record(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        self.server.seen_requests.append({
            "method": self.command,
            "headers": dict(self.headers),
            "body": self.rfile.read(length) if length else b"",
        })

    def do_POST(self):
        self._record()
        self.server.seen_paths.append(self.path)
        payload = b"{}"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        self.server.seen_paths.append(self.path)
        self.server.tenants.append(self.headers.get_all("X-Tenant") or [])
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
        text = self.path == "/v1/text"
        body = None if self.path == "/v1/null" else {"status": "PENDING"}
        payload = b"<html>maintenance</html>" if text else json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html" if text else "application/json")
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
    server.seen_requests = []
    server.release_slow = threading.Event()
    server.release_late = threading.Event()
    server.tenants = []
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    yield server
    server.release_slow.set()
    server.release_late.set()
    server.shutdown()
    server.server_close()


def _orders(backend: _Server, **fields) -> dict:
    return {"collections": {"orders": {"name": "Orders", "base_url": f"http://127.0.0.1:{backend.server_port}/v1/", **fields}}}


def _write_project(tmp_path, api_file: dict) -> None:
    (tmp_path / "test_cases").mkdir(exist_ok=True)
    (tmp_path / "modules").mkdir(exist_ok=True)
    (tmp_path / "config.yaml").write_text(_CONFIG)
    (tmp_path / "api.yaml").write_text(json.dumps(api_file))
    (tmp_path / "elements.csv").write_text("Element_Name,Element_ID\norder_id,101\n")
    (tmp_path / "modules" / "modules.csv").write_text("module_name,module_step,param_1\nCall,Invoke API,orders.call\n")
    (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nCheck API,Call\n")


def _write_api_project(tmp_path, backend: _Server, api_def: dict, global_headers: dict | None = None) -> None:
    _write_project(tmp_path, {"api": _orders(backend, apis={"call": api_def}, **({"global_headers": global_headers} if global_headers else {}))})


def _run_written_project(tmp_path) -> ET.Element:
    run_project(str(tmp_path), use_printer=False)
    suite = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot().find("testsuite")  # nosec B314
    assert suite is not None
    case = suite.find("testcase")
    assert case is not None
    return case


def _run_api_project(tmp_path, backend: _Server, api_def: dict, global_headers: dict | None = None) -> ET.Element:
    _write_api_project(tmp_path, backend, api_def, global_headers)
    return _run_written_project(tmp_path)


def test_an_escaped_placeholder_goes_as_the_literal_name_in_the_url(tmp_path, backend):
    # $${name} goes as the literal ${name}, which a URL writes encoded.
    case = _run_api_project(tmp_path, backend, {
        "name": "Escaped placeholder",
        "endpoint": "/orders/${order_id}/$${order_id}?id=${order_id}&template=$${order_id}",
        "request": {"method": "GET"},
        "expected_result": {"expected_status": 200},
    })
    assert (case.get("status"), backend.seen_paths) == ("PASS", ["/v1/orders/101/$%7Border_id%7D?id=101&template=$%7Border_id%7D"])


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
    ("endpoint", "expected_result", "expected_code", "expected_message"),
    [
        ("/error", {"expected_status": 200}, "E0410", "API 'Check response' returned status 500"),
        ("/orders/101", {"expected_status": 200, "jsonpath_assertions": [{"path": "$.status", "condition": "$ == 'PAID'"}]}, "E0410", "JSONPath assertion failed: Path '$.status'"),
        ("/orders/101", {"expected_status": 200, "jsonpath_assertions": [{"path": "$.missing", "condition": "$ == 'PAID'"}]}, "E0410", "JSONPath '$.missing' found no match"),
        ("/orders/101", {"expected_status": 200, "jsonpath_assertions": [{"path": "$.[", "condition": "$ == 'PAID'"}]}, "E0503", "Error evaluating JSONPath assertion"),
        ("/text", {"expected_status": 200, "extract": {"order_status": "$.status"}}, "E0410", "API 'Check response' response is not valid JSON"),
    ],
    ids=["status mismatch", "jsonpath condition failed", "jsonpath no match", "invalid jsonpath", "body not json"],
)
def test_api_assertion_and_definition_failures_report_junit_code(tmp_path, backend, endpoint, expected_result, expected_code, expected_message):
    case = _run_api_project(tmp_path, backend, {
        "name": "Check response",
        "endpoint": endpoint,
        "request": {"method": "GET"},
        "expected_result": expected_result,
    })
    failure = case.find("failure")
    assert failure is not None
    assert failure.get("code") == expected_code
    assert failure.get("message", "").startswith(expected_message)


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


def test_a_later_content_type_of_another_case_decides_how_the_body_goes(tmp_path, backend):
    _run_api_project(tmp_path, backend, {
        "name": "Echo",
        "endpoint": "/echo",
        "request": {"method": "POST", "headers": {"content-type": "application/json"}, "body": "hello"},
        "expected_result": {"expected_status": 200},
    }, global_headers={"Content-Type": "text/plain"})
    sent = backend.seen_requests[-1]
    # requests keeps the last value set for a header, whatever its case; so must the body classification.
    assert [v for k, v in sent["headers"].items() if k.lower() == "content-type"] == ["application/json"]
    assert sent["body"] == b'"hello"'


@pytest.mark.parametrize(("content_type", "text", "wire_charset"), [
    ("text/plain; charset=iso-8859-1", "café", "iso-8859-1"),
    ('text/plain; note="x;charset=ascii"; charset=utf-8', "café", "utf-8"),
    ('text/plain; charset="ut\\f-8"', "café", "utf-8"),
    ('text/plain; charset=""', "café", "utf-8"),
], ids=["declared", "quoted-parameter-does-not-hide-it", "escaped-in-quotes", "empty-falls-back-to-utf-8"])
def test_a_raw_body_is_sent_in_the_charset_its_content_type_declares(tmp_path, backend, content_type, text, wire_charset):
    _run_api_project(tmp_path, backend, {
        "name": "Echo",
        "endpoint": "/echo",
        "request": {"method": "POST", "headers": {"Content-Type": content_type}, "body": text},
        "expected_result": {"expected_status": 200},
    })
    assert backend.seen_requests[-1]["body"] == text.encode(wire_charset)


@pytest.mark.parametrize(("charset", "text"), [
    ("no-such", "hello"),
    ("undefined", "hello"),
    ("ascii", "café"),
], ids=["unknown", "undefined-codec", "cannot-encode-body"])
def test_a_charset_that_cannot_send_the_body_fails_the_step_before_it_is_sent(tmp_path, backend, charset, text):
    case = _run_api_project(tmp_path, backend, {
        "name": "Echo",
        "endpoint": "/echo",
        "request": {"method": "POST", "headers": {"Content-Type": f"text/plain; charset={charset}"}, "body": text},
    })
    failure = case.find("failure")
    assert failure is not None
    assert failure.get("code") == "E0503"
    assert backend.seen_requests == []


def test_har_records_the_bytes_of_an_empty_raw_body(tmp_path, backend):
    _run_api_project(tmp_path, backend, {
        "name": "Echo",
        "endpoint": "/echo",
        "request": {"method": "POST", "headers": {"Content-Type": "text/plain; charset=utf-16"}, "body": ""},
        "expected_result": {"expected_status": 200},
    })
    sent = "".encode("utf-16")  # the byte-order mark a charset can add to nothing
    assert backend.seen_requests[-1]["body"] == sent
    har = json.loads((tmp_path / "execution_output" / "api_details.har").read_text(encoding="utf-8"))
    entry = next(e for e in har["log"]["entries"] if e["request"]["url"].endswith("/echo"))
    assert (entry["request"]["bodySize"], entry["request"]["postData"]["text"]) == (len(sent), "")


def test_a_request_header_replaces_a_global_header_two_api_sections_spell_differently(tmp_path, backend):
    call = {"name": "Call", "endpoint": "/orders/101", "request": {"method": "GET", "headers": {"X-Tenant": "us"}}}
    api_file = {
        "api": _orders(backend, global_headers={"X-Tenant": "eu"}, apis={"call": call}),
        "apis": _orders(backend, global_headers={"x-tenant": "eu"}),
    }
    _write_project(tmp_path, api_file)
    case = _run_written_project(tmp_path)
    assert (case.find("failure"), backend.tenants) == (None, [["us"]])
