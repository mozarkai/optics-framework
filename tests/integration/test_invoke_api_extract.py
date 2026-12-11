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
        self._reply({"token": TOKEN, "user": {"id": 7, "email": None}, "roles": ["admin", "editor"], "tags": ["a|b", "c"],
                     "flags": [True, None], "closed": False, "notes": [], "status": "pending", "ids": ["7"], "numbers": [7, 8],
                     "lines": ["7", "two\nlines"]})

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


def _run(tmp_path, backend: _Server, edit: Callable[[dict], object], use: str = "Who Am I,Invoke API,demo.me\n") -> dict[str, ET.Element]:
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
    (tmp_path / "people.csv").write_text("id,name\n7,Asha\n8,Ravi\n")
    (tmp_path / "modules" / "modules.csv").write_text(
        "module_name,module_step,param_1,param_2,param_3\nSign In,Invoke API,demo.login\n" + use
    )
    (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nSign in,Sign In\nRead the account,Who Am I\n")
    run_project(str(tmp_path), use_printer=False)
    suite = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot().find("testsuite")  # nosec B314
    assert suite is not None
    return {case.get("name"): case for case in suite.findall("testcase")}


def _extract(**paths: str) -> Callable[[dict], None]:
    return lambda login: login["expected_result"].update(extract=paths)


# A refresh reads the value it replaces, so the call forgets it only once its request is built.
def test_a_passing_call_hands_its_extract_to_the_next_call(tmp_path, backend):
    cases = _run(tmp_path, backend, lambda login: login["request"].update(headers={"Authorization": "Bearer ${access_token}"}))
    assert [case.get("status") for case in cases.values()] == ["PASS", "PASS"]
    assert (backend.sign_ins, backend.authorizations) == (["Bearer placeholder"], [f"Bearer {TOKEN}"])


_ME = "Who Am I,Invoke API,demo.me\n"
_LOOP = "Who Am I,Run Loop,Call,${access_token},${value}\nCall,Invoke API,demo.me\n"
_BRANCHES = "Yes,Evaluate,${access_token},'yes'\nYes,Invoke API,demo.me\nNo,Evaluate,${access_token},'no'\nNo,Invoke API,demo.me\n"


def _then(step: str) -> str:
    return f"Who Am I,{step}\n{_ME}"


@pytest.mark.parametrize("edit, use, sent", [
    pytest.param(_extract(value="$.user.id"), _then("Evaluate,${access_token},${value}"), ["Bearer 7"], id="an extracted number"),
    pytest.param(_extract(value="$.roles"), _LOOP, ["Bearer admin", "Bearer editor"], id="an extracted list"),
    pytest.param(_extract(value="$.tags"), _LOOP, ["Bearer a|b", "Bearer c"], id="an extracted list with a | in an item"),
    pytest.param(_extract(access_token="$.user"), _ME, ['Bearer {"id": 7, "email": null}'], id="an extracted object"),
    pytest.param(_extract(access_token="$.token", value="$.user"), _then("Evaluate,${copy},${value}"), [f"Bearer {TOKEN}"],
                 id="an extracted object whole into Evaluate"),
    pytest.param(lambda login: None,
                 'Who Am I,Run Loop,Call,${value},"[1, 2]"\nCall,Evaluate,${access_token},${value}\nCall,Invoke API,demo.me\n',
                 ["Bearer 1", "Bearer 2"], id="a number of a Run Loop list"),
    pytest.param(_extract(value="$.flags"), _then("Evaluate,${access_token},${value}[0]"), ["Bearer True"],
                 id="a list with true and null inside an expression"),
    pytest.param(_extract(value="$.flags"), _then("Evaluate,${access_token},value[0]"), ["Bearer True"],
                 id="a list read by its bare name in an expression"),
    pytest.param(_extract(value="$.user.id"), _then("Evaluate,${access_token},value + 1"), ["Bearer 8"],
                 id="a number read by its bare name in an expression"),
    pytest.param(_extract(value="$.closed"), "Who Am I,Condition,value,Yes,No\n" + _BRANCHES, ["Bearer no"],
                 id="a false read by its bare name in a Condition"),
    pytest.param(_extract(value="$.flags[0]"), "Who Am I,Condition,${value},Yes,No\n" + _BRANCHES, ["Bearer yes"],
                 id="an extracted true whole into a Condition"),
    pytest.param(_extract(value="$.closed"), "Who Am I,Condition,${value},Yes,No\n" + _BRANCHES + "False,Evaluate,${unused},1\n",
                 ["Bearer no"], id="an extracted false whole into a Condition beside a module named False"),
    pytest.param(_extract(value="$.user.id"), _then("Read Data,${access_token},people.csv,id == ${value};select=name"), ["Bearer Asha"],
                 id="an extracted number in a Read Data filter"),
    pytest.param(_extract(value="$.ids"), _then("Read Data,${access_token},people.csv,id in ${value};select=name"), ["Bearer Asha"],
                 id="an extracted list in a Read Data in filter"),
    pytest.param(_extract(value="$.numbers"), _then("Read Data,${access_token},people.csv,id in ${value};select=name"),
                 ["Bearer ['Asha'],['Ravi']"], id="an extracted list of numbers in a Read Data in filter"),
    pytest.param(_extract(value="$.lines"), _then("Read Data,${access_token},people.csv,id in ${value};select=name"), ["Bearer Asha"],
                 id="an extracted list with a line break in an item in a Read Data in filter"),
    pytest.param(_extract(value="$.user.id"), _then('Read Data,${access_token},people.csv,id != "${value}";select=name'), ["Bearer Ravi"],
                 id="an extracted number inside double quotes in a Read Data filter"),
    pytest.param(lambda login: None, "Who Am I,Invoke API,demo.login,store_as=value\n" + _then("Evaluate,${access_token},'${value}'[0]"),
                 ["Bearer {"], id="an object kept by store_as inside quotes"),
])
def test_a_json_value_kept_under_a_name_is_read_by_the_next_step(tmp_path, backend, edit, use, sent):
    cases = _run(tmp_path, backend, edit, use)
    assert [case.get("status") for case in cases.values()] == ["PASS", "PASS"]
    assert backend.authorizations == sent


def test_an_empty_extracted_list_fails_its_run_loop_and_the_next_test_case_runs(tmp_path, backend):
    cases = _run(tmp_path, backend, _extract(value="$.notes"), _LOOP.replace("Who Am I", "Sign In") + _ME)
    failure = cases["Sign in"].find("failure")
    assert failure is not None
    assert (failure.get("code"), cases["Read the account"].get("status")) == ("E0403", "PASS")


@pytest.mark.parametrize("edit, code, message", [
    pytest.param(_extract(access_token="$.missing"), "E0410", "Extract 'access_token': '$.missing' matched nothing in the response.",
                 id="extract matches nothing"),
    pytest.param(_extract(access_token="user.email"), "E0410", "Extract 'access_token': 'user.email' is null in the response.",
                 id="extract is null"),
    pytest.param(_extract(access_token="$.token[?"), "E0503", "Extract 'access_token': '$.token[?' is not a valid JSONPath",
                 id="extract path does not parse"),
])
def test_an_extract_that_cannot_be_read_fails_its_step_with_a_code(tmp_path, backend, edit, code, message):
    failure = _run(tmp_path, backend, edit)["Sign in"].find("failure")
    assert failure is not None
    assert (failure.get("code"), message in failure.get("message", "")) == (code, True)


@pytest.mark.parametrize("edit", [
    pytest.param(_extract(access_token="$.token", user_id="$.user.missing"), id="a later extract matches nothing"),
    pytest.param(lambda login: login["expected_result"].update(jsonpath_assertions=[{"path": "$.status", "condition": "$ == 'confirmed'"}]),
                 id="a check fails after the extract"),
    pytest.param(lambda login: login.update(endpoint=f"http://127.0.0.1:{_closed_port()}/login"), id="request fails"),
    pytest.param(lambda login: login["request"].update(headers={"X-Tenant": "${tenant}"}), id="request cannot be prepared"),
])
def test_a_failed_call_leaves_no_value_for_a_later_call_to_send(tmp_path, backend, edit):
    cases = _run(tmp_path, backend, edit)
    assert [case.get("status") for case in cases.values()] == ["FAIL", "FAIL"]
    assert backend.authorizations == []
