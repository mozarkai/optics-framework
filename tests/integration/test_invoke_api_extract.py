import json
import socket
import threading
import xml.etree.ElementTree as ET  # nosec B405
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from optics_framework.helper.execute import run_project

TOKEN = "the-access-token"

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
    authorizations: list[str | None]
    sign_ins: list[str | None]


class _Backend(BaseHTTPRequestHandler):
    server: _Server

    def _reply(self, answer: dict) -> None:
        payload = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        self.server.sign_ins.append(self.headers.get("Authorization"))
        self._reply({"token": TOKEN, "user": {"id": 7, "email": None}, "status": "pending"})

    def do_GET(self):
        self.server.authorizations.append(self.headers.get("Authorization"))
        self._reply({"name": "Asha"})

    def log_message(self, *args):
        pass


@pytest.fixture
def backend():
    server = _Server(("127.0.0.1", 0), _Backend)
    server.authorizations = []
    server.sign_ins = []
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    yield server
    server.shutdown()


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _run(tmp_path, backend: _Server, edit: Callable[[dict], object]) -> dict[str, ET.Element]:
    login = {
        "name": "Sign in",
        "endpoint": "/login",
        "request": {"method": "POST"},
        "expected_result": {"expected_status": 200, "extract": {"access_token": "$.token"}},
    }
    me = {"name": "Who am I", "endpoint": "/me", "request": {"method": "GET", "headers": {"Authorization": "Bearer ${access_token}"}}}
    edit(login)
    collection = {"name": "Demo", "base_url": f"http://127.0.0.1:{backend.server_port}", "apis": {"login": login, "me": me}}
    (tmp_path / "test_cases").mkdir()
    (tmp_path / "modules").mkdir()
    (tmp_path / "config.yaml").write_text(_CONFIG)
    (tmp_path / "api.yaml").write_text(json.dumps({"api": {"collections": {"demo": collection}}}))
    # The placeholder row the docs suggest, so that a dry run accepts ${access_token}.
    (tmp_path / "elements.csv").write_text("Element_Name,Element_ID\naccess_token,placeholder\n")
    (tmp_path / "modules" / "modules.csv").write_text(
        "module_name,module_step,param_1\nSign In,Invoke API,demo.login\nWho Am I,Invoke API,demo.me\n"
    )
    (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nSign in,Sign In\nRead the account,Who Am I\n")
    run_project(str(tmp_path), use_printer=False)
    suite = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot().find("testsuite")  # nosec B314
    assert suite is not None
    return {case.get("name"): case for case in suite.findall("testcase")}


def _extract(**paths: str) -> Callable[[dict], None]:
    return lambda login: login["expected_result"].update(extract=paths)


@pytest.mark.parametrize("edit, sign_in_sent", [
    pytest.param(lambda login: None, None, id="sign-in sends no token"),
    # A refresh reads the value it replaces, so the call forgets it only once its request is built.
    pytest.param(lambda login: login["request"].update(headers={"Authorization": "Bearer ${access_token}"}), "Bearer placeholder",
                 id="a refresh sends the token it replaces"),
])
def test_a_passing_call_hands_its_extract_to_the_next_call(tmp_path, backend, edit, sign_in_sent):
    cases = _run(tmp_path, backend, edit)
    assert [case.get("status") for case in cases.values()] == ["PASS", "PASS"]
    assert (backend.sign_ins, backend.authorizations) == ([sign_in_sent], [f"Bearer {TOKEN}"])


_EXTRACT_FAILURES = [
    pytest.param(_extract(access_token="$.missing"), "E0410", "Extract 'access_token': '$.missing' matched nothing in the response.",
                 id="extract matches nothing"),
    pytest.param(_extract(access_token="user.email"), "E0410", "Extract 'access_token': 'user.email' is null in the response.",
                 id="extract is null"),
    pytest.param(_extract(access_token="$.token", user_id="$.user.missing"), "E0410",
                 "Extract 'user_id': '$.user.missing' matched nothing in the response.", id="a later extract matches nothing"),
    pytest.param(_extract(access_token="$.token[?"), "E0503", "Extract 'access_token': '$.token[?' is not a valid JSONPath",
                 id="extract path does not parse"),
]


@pytest.mark.parametrize("edit, code, message", _EXTRACT_FAILURES)
def test_an_extract_that_cannot_be_read_fails_its_step_with_a_code(tmp_path, backend, edit, code, message):
    failure = _run(tmp_path, backend, edit)["Sign in"].find("failure")
    assert failure is not None
    assert (failure.get("code"), message in failure.get("message", "")) == (code, True)


@pytest.mark.parametrize("edit", [
    *(pytest.param(row.values[0], id=row.id) for row in _EXTRACT_FAILURES),
    pytest.param(lambda login: login["expected_result"].update(jsonpath_assertions=[{"path": "$.status", "condition": "$ == 'confirmed'"}]),
                 id="a check fails after the extract"),
    pytest.param(lambda login: login["expected_result"].update(expected_status=201), id="wrong status"),
    pytest.param(lambda login: login.update(endpoint=f"http://127.0.0.1:{_closed_port()}/login"), id="request fails"),
    pytest.param(lambda login: login["request"].update(headers={"X-Tenant": "${tenant}"}), id="request cannot be prepared"),
])
def test_a_failed_call_leaves_no_value_for_a_later_call_to_send(tmp_path, backend, edit):
    cases = _run(tmp_path, backend, edit)
    assert [case.get("status") for case in cases.values()] == ["FAIL", "FAIL"]
    assert backend.authorizations == []
