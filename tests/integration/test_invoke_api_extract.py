import json
import socket
import threading
import xml.etree.ElementTree as ET  # nosec B405
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from optics_framework.common import api_schema
from optics_framework.helper.execute import run_project

TOKEN = "the-access-token"
D7 = "http://json-schema.org/draft-07/schema#"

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
    gets: list[str]


class _Backend(BaseHTTPRequestHandler):
    server: _Server

    def _reply(self, answer: dict | None) -> None:
        payload = json.dumps(answer).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        self.server.sign_ins.append(self.headers.get("Authorization"))
        if self.path == "/null":
            self._reply(None)
            return
        self._reply({"token": TOKEN, "user": {"id": 7, "email": None}, "status": "pending"})

    def do_GET(self):
        self.server.gets.append(self.path)
        self.server.authorizations.append(self.headers.get("Authorization"))
        self._reply({"name": "Asha"})

    def log_message(self, *args):
        pass


@pytest.fixture
def backend():
    server = _Server(("127.0.0.1", 0), _Backend)
    server.authorizations = []
    server.sign_ins = []
    server.gets = []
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


def _extract(*, endpoint: str = "/login", **paths: str) -> Callable[[dict], None]:
    def edit(login: dict) -> None:
        login["endpoint"] = endpoint
        login["expected_result"].update(extract=paths)

    return edit


def _nested_not(depth: int) -> dict:
    schema: dict = {}
    for _ in range(depth):
        schema = {"not": schema}
    return schema


def _schema(schema: dict) -> Callable[[dict], None]:
    return lambda login: login["expected_result"].update(json_schema=schema)


# A refresh reads the value it replaces, so the call forgets it only once its request is built.
def test_a_passing_call_hands_its_extract_to_the_next_call(tmp_path, backend):
    cases = _run(tmp_path, backend, lambda login: login["request"].update(headers={"Authorization": "Bearer ${access_token}"}))
    assert [case.get("status") for case in cases.values()] == ["PASS", "PASS"]
    assert (backend.sign_ins, backend.authorizations) == (["Bearer placeholder"], [f"Bearer {TOKEN}"])


@pytest.mark.parametrize("edit, code, message", [
    pytest.param(_extract(access_token="$.missing"), "E0410", "Extract 'access_token': '$.missing' matched nothing in the response.",
                 id="extract matches nothing"),
    pytest.param(_extract(access_token="user.email"), "E0410", "Extract 'access_token': 'user.email' is null in the response.",
                 id="extract is null"),
    pytest.param(_extract(endpoint="/null", access_token="$.token"),
                 "E0410", "Extract 'access_token': '$.token' matched nothing in the response.",
                 id="extract field from a null body"),
    pytest.param(_extract(endpoint="/null", access_token="$"),
                 "E0410", "Extract 'access_token': '$' is null in the response.", id="extract a null body"),
    pytest.param(_extract(access_token="$.token[?"), "E0503", "Extract 'access_token': '$.token[?' is not a valid JSONPath",
                 id="extract path does not parse"),
])
def test_an_extract_that_cannot_be_read_fails_its_step_with_a_code(tmp_path, backend, edit, code, message):
    failure = _run(tmp_path, backend, edit)["Sign in"].find("failure")
    assert failure is not None
    assert (failure.get("code"), message in failure.get("message", "")) == (code, True)


@pytest.mark.parametrize("schema, reason, check_seconds", [
    pytest.param({"properties": {"user": {"type": "integr"}}},
                 "not a valid JSON Schema at $.properties.user.type: 'integr' is not valid under any of the given schemas", 10.0, id="a typo in a type"),
    pytest.param({"$schema": "https://example.com/my-draft"}, "$schema 'https://example.com/my-draft' names no JSON Schema draft Optics knows", 10.0,
                 id="an unknown draft"),
    # Draft 3 runs schemas inside type and disallow, where no other draft looks.
    pytest.param({"$schema": "http://json-schema.org/draft-03/schema#"}, "$schema names draft 3, which Optics does not check", 10.0, id="draft 3"),
    pytest.param({"properties": {"user": {"$schema": D7}}}, f"only the root of json_schema may name $schema, and a subschema names '{D7}'", 10.0,
                 id="a subschema naming its own draft"),
    pytest.param({"properties": {"user": {"$ref": "#/$defs/user"}}}, "$ref '#/$defs/user' does not resolve inside the schema", 10.0, id="a $ref to nothing"),
    pytest.param({"$ref": "http://127.0.0.1:{port}/schema.json"}, "$ref 'http://127.0.0.1:{port}/schema.json' does not resolve inside the schema", 10.0,
                 id="a $ref to a URL is never downloaded"),
    # The file holds a schema the response matches, so reading it would let the run start.
    pytest.param({"$ref": "{shared}"}, "$ref '{shared}' does not resolve inside the schema", 10.0, id="a $ref to a local file is never read"),
    # A ref can point inside enum, const or examples, which the meta-schema checks as data, not as a schema.
    pytest.param({"$defs": {"a": {"enum": [{"multipleOf": 0}]}}, "$ref": "#/$defs/a/enum/0"},
                 "$ref '#/$defs/a/enum/0' points at a value that is not a valid JSON Schema at $.multipleOf", 10.0, id="a $ref to a value in an enum"),
    # referencing reads a dependencies map as all schemas or none by its first value.
    pytest.param({"$schema": D7, "dependencies": {"a": ["b"], "c": {"$ref": "#/definitions/c"}}}, "$ref '#/definitions/c' does not resolve inside the schema",
                 10.0, id="a $ref to nothing beside a property dependency"),
    pytest.param({"properties": {"code": {"pattern": "a{4294967296}"}}}, "cannot be checked: the repetition number is too large", 10.0,
                 id="a pattern too large to compile"),
    pytest.param(_nested_not(300), "nests too deep to check", 10.0, id="a schema nested too deep"),
    pytest.param({"type": "object"}, "took more than 0 s to check", 0.0, id="a check past its deadline"),
])
def test_an_invalid_json_schema_stops_the_run_before_any_call(tmp_path, backend, capsys, monkeypatch, schema, reason, check_seconds):
    monkeypatch.setenv("COLUMNS", "400")
    monkeypatch.setattr(api_schema, "CHECK_SECONDS", check_seconds)
    shared = tmp_path.parent / f"{tmp_path.name}-shared.json"
    shared.write_text(json.dumps({"type": "object"}))
    names = {"{port}": str(backend.server_port), "{shared}": shared.as_uri()}

    def filled(text: str) -> str:
        for name, value in names.items():
            text = text.replace(name, value)
        return text

    edit = _schema(json.loads(filled(json.dumps(schema))))
    with pytest.raises(SystemExit) as stopped:
        _run(tmp_path, backend, edit)
    err = capsys.readouterr().err
    field = "collections.demo.apis.login.expected_result.json_schema: " + filled(reason)
    assert (stopped.value.code, "Cannot start: E0501" in err, field in err) == (1, True, True)
    assert (backend.sign_ins, backend.gets) == ([], [])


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
