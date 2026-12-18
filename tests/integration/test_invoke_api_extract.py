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
# Long enough that a reason cut before masking would show part of it.
REFRESH_TOKEN = "rt-" + "0123456789abcdef" * 25
D2020 = "https://json-schema.org/draft/2020-12/schema"
D4 = "http://json-schema.org/draft-04/schema#"
D7 = "http://json-schema.org/draft-07/schema#"
# JSON cannot hold YAML's own types, so _run writes these texts unquoted.
YAML_SET = "!!set {pending: null}"
YAML_OMAP = "!!omap [{state: {at: 1}}]"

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


def _nested(depth: int) -> dict:
    body: dict = {}
    for _ in range(depth):
        body = {"n": body}
    return body


class _Backend(BaseHTTPRequestHandler):
    server: _Server

    def _reply(self, answer: dict | str | None) -> None:
        payload = (answer if isinstance(answer, str) else json.dumps(answer)).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/plain" if isinstance(answer, str) else "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        self.server.sign_ins.append(self.headers.get("Authorization"))
        if self.path == "/null":
            self._reply(None)
            return
        if self.path == "/plain":
            self._reply("signed in")
            return
        if self.path == "/deep":
            self._reply(_nested(20))
            return
        if self.path == "/many":
            # Numbers among text do not sort, which sends jsonschema's own uniqueItems to comparing every pair.
            self._reply({"token": TOKEN, "items": [i if i % 2 else str(i) for i in range(8000)]})
            return
        if self.path == "/colliding":
            # Python hashes every multiple of 2**61 - 1 alike.
            self._reply({"token": TOKEN, "items": [i * (2**61 - 1) for i in range(24000)]})
            return
        self._reply({"token": TOKEN, "refresh_token": REFRESH_TOKEN, "user": {"id": 7, "email": None}, "status": "pending", "scopes": ["read", 2],
                     "flags": [1, True, "1"], "counts": [2, 2.0],
                     "pair": {"left": "abcdef-OVERLAP", "right": "OVERLAP-ghijkl", "joined": "abcdef-OVERLAP-ghijkl"}})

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


@pytest.fixture(autouse=True)
def quick_check_deadline(monkeypatch):
    monkeypatch.setattr(api_schema, "CHECK_SECONDS", 1.0)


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
    text = json.dumps({"api": {"collections": {"demo": collection}}})
    for tagged in (YAML_SET, YAML_OMAP):
        text = text.replace(json.dumps(tagged), tagged)
    (tmp_path / "api.yaml").write_text(text)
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


# Only draft 2020-12 checks prefixItems.
_PREFIX_ITEMS = {"properties": {"scopes": {"prefixItems": [{"type": "string"}, {"type": "string"}]}}}


@pytest.mark.parametrize("edit, sign_in_sent", [
    # A refresh reads the value it replaces, so the call forgets it only once its request is built.
    pytest.param(lambda login: login["request"].update(headers={"Authorization": "Bearer ${access_token}"}), "Bearer placeholder",
                 id="a refresh sends the token it replaces"),
    pytest.param(_schema({"type": "object", "required": ["token"], "properties": {"token": {"type": "string", "format": "email"},
                                                                                "user": {"properties": {"id": {"type": "integer"}}}}}),
                 None, id="a response that matches its json_schema, where format is only an annotation"),
    pytest.param(_schema({"$schema": D7, **_PREFIX_ITEMS}), None, id="$schema picks the draft"),
    pytest.param(_schema({"$schema": "https://json-schema.org/draft-07/schema", **_PREFIX_ITEMS}), None, id="a draft's https URI"),
    pytest.param(_schema({"properties": {"user": {"$ref": D2020}}}), None, id="a $ref to a bundled meta-schema"),
    pytest.param(_schema({"properties": {"flags": {"uniqueItems": True}}}), None, id="uniqueItems tells true from 1"),
    # The deadline is checked between keywords, so a uniqueItems that compared every pair would end on required.
    pytest.param(lambda login: login.update(endpoint="/many", expected_result={**login["expected_result"], "json_schema": {
        "properties": {"items": {"uniqueItems": True}}, "required": ["token"]}}), None, id="uniqueItems over numbers among text"),
    pytest.param(lambda login: login.update(endpoint="/colliding", expected_result={**login["expected_result"], "json_schema": {
        "properties": {"items": {"uniqueItems": True}}, "required": ["token"]}}), None, id="uniqueItems over ints Python hashes alike"),
    pytest.param(_schema({"$schema": D4, "properties": {"status": {"enum": ["pending", YAML_SET]}}}), None, id="a YAML !!set in a draft 4 enum"),
    # An !!omap holds its pairs as tuples, here one holding an object.
    pytest.param(_schema({"$schema": D4, "properties": {"status": {"enum": ["pending", YAML_OMAP]}}}), None, id="a YAML !!omap in a draft 4 enum"),
    pytest.param(_schema({"$schema": D7, "dependencies": {"user": {"required": ["status"]}, "token": ["user"]}}), None,
                 id="a schema dependency beside a property dependency"),
    pytest.param(_schema({"$defs": {"token": {"type": "string", "pattern": "^the-"}}, "properties": {"token": {"$ref": "#/$defs/token"}}}), None,
                 id="a $ref into $defs, and a pattern from a project"),
])
def test_a_call_whose_response_passes_its_json_schema_hands_its_extract_to_the_next_call(tmp_path, backend, edit, sign_in_sent):
    cases = _run(tmp_path, backend, edit)
    assert [case.get("status") for case in cases.values()] == ["PASS", "PASS"]
    assert (backend.sign_ins, backend.authorizations) == ([sign_in_sent], [f"Bearer {TOKEN}"])


# A chain of anyOfs, each trying the next twice: the work doubles with each link.
_EXPONENTIAL = {"$defs": {**{f"a{i}": {"anyOf": [{"$ref": f"#/$defs/a{i + 1}"}] * 2} for i in range(18)}, "a18": {"type": "string"}},
                "$ref": "#/$defs/a0"}

_RESPONSE_FAILURES = [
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
    pytest.param(_schema({"type": "object", "required": ["token", "expires_in"]}), "E0410",
                 "API 'Sign in' response does not match json_schema at $: 'expires_in' is a required property", id="a required key is missing"),
    pytest.param(_schema({"properties": {"user": {"properties": {"id": {"type": "string"}}}}}), "E0410",
                 "API 'Sign in' response does not match json_schema at $.user.id: 7 is not of type 'string'", id="a nested value has another type"),
    pytest.param(_schema(_PREFIX_ITEMS), "E0410", "API 'Sign in' response does not match json_schema at $.scopes[1]: 2 is not of type 'string'",
                 id="draft 2020-12 without $schema"),
    pytest.param(_schema({"properties": {"refresh_token": {"maxLength": 8}}}), "E0410",
                 "API 'Sign in' response does not match json_schema at $.refresh_token: '****' is too long", id="a long secret is masked before the cut"),
    pytest.param(lambda login: login["expected_result"].update(extract={"access_token": "$.token", "order_secret": "$.status"},
                                                               json_schema={"properties": {"status": {"enum": ["done"]}}}), "E0410",
                 "API 'Sign in' response does not match json_schema at $.status: '****' is not one of ['done']",
                 id="what an extract reads into a secret name is masked"),
    pytest.param(lambda login: login["expected_result"].update(
        extract={"access_token": "$.token", "left_secret": "$.pair.left", "right_secret": "$.pair.right"},
        json_schema={"properties": {"pair": {"properties": {"joined": {"enum": ["done"]}}}}}), "E0410",
                 "API 'Sign in' response does not match json_schema at $.pair.joined: '****' is not one of ['done']", id="two secrets that overlap are masked as one"),
    pytest.param(_schema({"$ref": "#"}), "E0410", "API 'Sign in' response could not be checked against json_schema", id="a $ref loop"),
    pytest.param(_schema(_EXPONENTIAL), "E0406", "API 'Sign in' response check against json_schema stopped after 1 s", id="a check that never ends"),
    pytest.param(_schema({"properties": {"counts": {"uniqueItems": True}}}), "E0410",
                 "API 'Sign in' response does not match json_schema at $.counts: [2, 2.0] has non-unique elements", id="uniqueItems counts 2.0 as 2"),
]
# With no extract, a call has no value to leave behind.
_SCHEMA_ONLY_FAILURES = [
    pytest.param(lambda login: login.update(endpoint="/plain", expected_result={"json_schema": {"type": "object"}}), "E0410",
                 "API 'Sign in' response is not valid JSON", id="a json_schema needs a JSON body"),
    # Each level tries both branches, so the work doubles with the depth; a $ref to a root naming $schema keeps the deadline.
    pytest.param(lambda login: login.update(endpoint="/deep", expected_result={"json_schema": {
        "$schema": D2020, "required": ["n"], "properties": {"n": {"anyOf": [{"$ref": "#"}, {"$ref": "#"}]}}}}), "E0406",
                 "API 'Sign in' response check against json_schema stopped after 1 s", id="a $ref to a root that names $schema"),
]


@pytest.mark.parametrize("edit, code, message", [*_RESPONSE_FAILURES, *_SCHEMA_ONLY_FAILURES])
def test_a_response_that_breaks_its_definition_fails_its_step_with_a_code(tmp_path, backend, edit, code, message):
    sign_in = _run(tmp_path, backend, edit)["Sign in"]
    failure = sign_in.find("failure")
    assert failure is not None
    assert (failure.get("code"), message in failure.get("message", "")) == (code, True)
    # A check stops soon after its deadline, wherever in the schema the work is.
    assert float(sign_in.get("time", "0")) < api_schema.CHECK_SECONDS + 4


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
    pytest.param({"$schema": D7, "dependencies": {"c": {"type": "string"}, "a": ["b"]}, "$ref": "#c"}, "$ref '#c' cannot be resolved", 10.0,
                 id="an anchor $ref beside a property dependency after a schema"),
    pytest.param({"const": 1, "$ref": "#/const/x"}, "$ref '#/const/x' cannot be resolved", 10.0, id="a $ref through a number"),
    pytest.param({"properties": {"code": {"pattern": "a{4294967296}"}}}, "cannot be checked: the repetition number is too large", 10.0,
                 id="a pattern too large to compile"),
    pytest.param(_nested_not(150), "nests too deep to check", 10.0, id="a schema nested too deep"),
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
    pytest.param(_schema({"type": "object", "required": ["token", "expires_in"]}), id="the response does not match its json_schema"),
    pytest.param(lambda login: login["expected_result"].update(jsonpath_assertions=[{"path": "$.status", "condition": "$ == 'confirmed'"}]),
                 id="a check fails after the extract"),
    pytest.param(lambda login: login.update(endpoint=f"http://127.0.0.1:{_closed_port()}/login"), id="request fails"),
    pytest.param(lambda login: login["request"].update(headers={"X-Tenant": "${tenant}"}), id="request cannot be prepared"),
])
def test_a_failed_call_leaves_no_value_for_a_later_call_to_send(tmp_path, backend, edit):
    cases = _run(tmp_path, backend, edit)
    assert [case.get("status") for case in cases.values()] == ["FAIL", "FAIL"]
    assert backend.authorizations == []
