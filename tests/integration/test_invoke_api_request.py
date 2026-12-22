"""How Invoke API reads request bodies, headers and response schemas from YAML."""
import json
import threading
import xml.etree.ElementTree as ET  # nosec B405
from collections.abc import Iterator
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import yaml

from optics_framework.helper.execute import run_project

pytestmark = pytest.mark.black_box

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
    received: list[tuple[Message, bytes]]
    response = b'{"id": 7}'


class _Backend(BaseHTTPRequestHandler):
    server: _Server

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.received.append((self.headers, raw))
        payload = self.server.response
        self.send_response(201)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


@pytest.fixture
def backend() -> Iterator[_Server]:
    server = _Server(("127.0.0.1", 0), _Backend)
    server.received = []
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


_JSON = "application/json"
_FORM = "application/x-www-form-urlencoded"


class _Unquoted(str):
    """Text the API file writes without quotes, as a person types it, so YAML guesses its type."""


class _Dumper(yaml.SafeDumper):
    pass


_Dumper.add_representer(_Unquoted, lambda dumper, text: dumper.represent_scalar(dumper.resolve(yaml.ScalarNode, text, (True, False)), text))


# A bytes body is compared as sent; a mapping or list as the JSON it parses to; None means no body went.
@pytest.mark.parametrize(("collection_headers", "request_fields", "sent_headers", "sent_body"), [
    pytest.param({}, {"body": {"sku": "A1"}}, {"Content-Type": _JSON}, {"sku": "A1"}, id="mapping_body"),
    # Copied from an API's docs as text; ${qty} only makes it JSON once it is filled in.
    pytest.param({}, {"body": '{"sku": "A1", "qty": ${qty}}'}, {"Content-Type": _JSON}, b'{"sku": "A1", "qty": 2}', id="json_text_body"),
    # A value's backslash and quote stay inside its JSON string, and a key is filled in too.
    pytest.param({}, {"body": '{"path": "${path}", "${field}": "${note}"}'}, {"Content-Type": _JSON},
                 rb'{"path": "C:\\new", "remark": "a\"b"}', id="json_text_body_with_quote_and_backslash_values"),
    # A value outside a string goes as it is, so a whole-body ${order} that holds JSON is that JSON.
    pytest.param({}, {"body": "${order}"}, {"Content-Type": _JSON}, b'{"sku": "A1"}', id="whole_body_value_that_is_json"),
    # Beside a value that is JSON, a quoted value still cannot close its string and add a key, nor lose a backslash.
    pytest.param({}, {"body": '{"note": "${reply}", "items": ${order}}'}, {"Content-Type": _JSON},
                 rb'{"note": "x\", \"role\": \"admin", "items": {"sku": "A1"}}', id="quoted_value_beside_a_json_value_keeps_a_quote"),
    pytest.param({}, {"body": '{"path": "${path}", "x": ${order}}'}, {"Content-Type": _JSON},
                 rb'{"path": "C:\\new", "x": {"sku": "A1"}}', id="quoted_value_beside_a_json_value_keeps_a_backslash"),
    # Text that is not JSON once filled goes as one JSON string.
    pytest.param({}, {"body": "hello ${qty}"}, {"Content-Type": _JSON}, b'"hello 2"', id="text_that_is_not_json"),
    # Any JSON type escapes a quoted value, one that holds a JSON text per line included.
    pytest.param({}, {"headers": {"Content-Type": "text/json"}, "body": '{"note": "${reply}"}'}, {"Content-Type": "text/json"},
                 rb'{"note": "x\", \"role\": \"admin"}', id="text_json_content_type"),
    pytest.param({}, {"headers": {"Content-Type": "application/x-ndjson"}, "body": '{"note": "${reply}"}\n{"qty": ${qty}}'},
                 {"Content-Type": "application/x-ndjson"}, rb'{"note": "x\", \"role\": \"admin"}' + b'\n{"qty": 2}',
                 id="ndjson_content_type"),
    # A blank Content-Type counts as none.
    pytest.param({}, {"headers": {"Content-Type": ""}, "body": '{"note": "${note}"}'}, {"Content-Type": _JSON}, rb'{"note": "a\"b"}',
                 id="blank_content_type"),
    # Numbers go as written, those a float cannot hold included.
    pytest.param({}, {"body": '{"ratio": NaN, "max": Infinity}'}, {"Content-Type": _JSON}, b'{"ratio": NaN, "max": Infinity}',
                 id="non_finite_number_text_body"),
    pytest.param({}, {"body": '{"max": 1e999}'}, {"Content-Type": _JSON}, b'{"max": 1e999}', id="out_of_range_number_text_body"),
    pytest.param({}, {"body": '{"n": 1e2}'}, {"Content-Type": _JSON}, b'{"n": 1e2}', id="exponent_number_text_body"),
    pytest.param({}, {"body": "null"}, {"Content-Type": _JSON}, b"null", id="null_text_body"),
    # A secret the text escapes as half of an emoji is learned without stopping the call.
    pytest.param({}, {"body": '{"password": "the-pass\\ud83dword"}'}, {"Content-Type": _JSON}, rb'{"password": "the-pass\ud83dword"}',
                 id="secret_with_a_lone_surrogate_escape"),
    pytest.param({}, {}, {"Content-Type": None}, None, id="omitted_body"),
    # Under a content type that is not JSON, the text is the body.
    pytest.param({}, {"headers": {"content-type": _FORM}, "body": "sku=A1&qty=${qty}"}, {"Content-Type": _FORM}, b"sku=A1&qty=2",
                 id="text_body_under_form_content_type"),
    # The request's Content-Type replaces the collection's whatever their case, and decides how the body is filled.
    pytest.param({"content-type": "text/plain"}, {"headers": {"Content-Type": _JSON}, "body": '{"note": "${note}"}'},
                 {"Content-Type": _JSON}, rb'{"note": "a\"b"}', id="request_content_type_replaces_the_collections"),
    # $${name} goes as the literal ${name} wherever the file writes it, whether or not the name is defined.
    pytest.param({"X-Template": "$${qty}"}, {"headers": {"X-Note": "${qty} of $${qty}"}, "body": {"template": "$${unset}", "qty": "${qty}"}},
                 {"X-Template": "${qty}", "X-Note": "2 of ${qty}"}, {"template": "${unset}", "qty": "2"}, id="escaped_value_in_headers_and_mapping_body"),
    pytest.param({}, {"body": '{"template": "$${note}", "note": "${note}", "qty": ${qty}}'}, {"Content-Type": _JSON},
                 rb'{"template": "${note}", "note": "a\"b", "qty": 2}', id="escaped_value_in_json_text_body"),
    pytest.param({}, {"headers": {"Content-Type": _FORM}, "body": "qty=${qty}&template=$${qty}"}, {"Content-Type": _FORM},
                 b"qty=2&template=${qty}", id="escaped_value_in_text_body"),
    # A header goes as the file writes it, where unquoted YAML would read a number, a boolean or a date
    # (1.10 as 1.1, 0123 as 83, 12:30 as 750, yes as true).
    *(pytest.param({}, {"headers": {"X-Value": _Unquoted(text)}, "body": {"sku": "A1"}}, {"X-Value": text}, {"sku": "A1"},
                   id=f"unquoted_header_{label}")
      for label, text in [("integer", "2"), ("true", "true"), ("decimal", "1.10"), ("leading_zero", "0123"),
                          ("clock_time", "12:30"), ("yes", "yes"), ("exponent", "1.0e+3")]),
    pytest.param({"X-Since": _Unquoted("2026-12-24")}, {"body": {"sku": "A1"}}, {"X-Since": "2026-12-24"}, {"sku": "A1"},
                 id="unquoted_date_collection_header"),
])
def test_an_api_call_sends_what_its_file_writes(tmp_path, backend, collection_headers, request_fields, sent_headers, sent_body):
    _project(tmp_path, backend.server_port, collection_headers, request_fields)

    assert run_project(str(tmp_path), use_printer=False) is True
    [(headers, raw)] = backend.received
    body = json.loads(raw) if isinstance(sent_body, (dict, list)) else raw or None
    assert ({name: headers.get(name) for name in sent_headers}, body) == (sent_headers, sent_body)
    # The HAR records the body as it went, under its Content-Type.
    [entry] = json.loads((tmp_path / "execution_output" / "api_details.har").read_text())["log"]["entries"]
    recorded = None if sent_body is None else {"mimeType": headers.get("Content-Type"), "text": raw.decode()}
    assert (entry["request"]["postData"], entry["request"]["bodySize"]) == (recorded, len(raw))


# Unquoted, YAML 1.1 reads these as 83, 750, false, true, 1000, 0.5, 1, 31, NaN, inf and a date; JSON has no such value.
_TEXT = ["0123", "12:30", "NO", "yes", "on", "1_000", ".5", "+1", "0x1F", ".nan", ".inf", "NaN", "Infinity", "1e400",
         "2026-12-24", "2026-12-24 09:30:00"]
_TYPED = [("2", 2), ("-0", 0), ("1" + "0" * 400, 10**400), ("1.10", 1.1), ("1e2", 100.0), ("1E+2", 100.0), ("1e-400", 0.0),
          ("true", True), ("True", True), ("FALSE", False), ("null", None), ("~", None), ("", None)]


def _mapping(values: list[str]) -> str:
    return "{" + ", ".join(f"v{i}: {value}" for i, value in enumerate(values)) + "}"


# What a body's YAML reads as, plain scalars by JSON's grammar, and so what it sends, always as valid JSON.
@pytest.mark.parametrize(("body_yaml", "sent"), [
    pytest.param(_mapping(_TEXT), {f"v{i}": text for i, text in enumerate(_TEXT)}, id="text_where_json_has_no_such_value"),
    pytest.param(_mapping([text for text, _ in _TYPED]), {f"v{i}": value for i, (_, value) in enumerate(_TYPED)},
                 id="json_numbers_booleans_and_null"),
    pytest.param("{q: '0123', d: \"1.10\", i: !!int 0123, s: !!str 12, fl: !!float 1, b: !!bool yes, ts: !!timestamp 2026-12-24 09:30:00}",
                 {"q": "0123", "d": "1.10", "i": 83, "s": "12", "fl": 1.0, "b": True, "ts": "2026-12-24T09:30:00"},
                 id="quoted_or_tagged_as_yaml_reads_it"),
    pytest.param("{1.10: a, yes: b, 0123: c, 2026-12-24: d, &k 12: *k}", {"1.10": "a", "yes": "b", "0123": "c", "2026-12-24": "d", "12": 12},
                 id="keys_are_text"),
    pytest.param("{items: [{sku: 0123, qty: 2}, [yes, 1.10]], by: {zip: 0123}}",
                 {"items": [{"sku": "0123", "qty": 2}, ["yes", 1.1]], "by": {"zip": "0123"}}, id="nested_maps_and_lists"),
    pytest.param("[&base {zip: 0123, on: on}, {<<: *base, qty: 2}]", [{"zip": "0123", "on": "on"}, {"zip": "0123", "on": "on", "qty": 2}],
                 id="merge_key"),
    *(pytest.param(text, text, id=f"whole_body_{text}") for text in ["0123", "yes", "NaN", "-Infinity", ".inf"]),
])
def test_a_yaml_body_goes_as_json_reads_it(tmp_path, backend, body_yaml, sent):
    _write_body_project(tmp_path, backend.server_port, body_yaml)

    assert run_project(str(tmp_path), use_printer=False) is True
    [(_, raw)] = backend.received
    assert json.loads(raw, parse_constant=_not_json) == sent


def _not_json(constant: str):
    raise AssertionError(f"{constant} is not JSON")


# JSON cannot hold a NaN the file asks for with a tag, nor bytes.
@pytest.mark.parametrize("value", [pytest.param("!!float .nan", id="tagged_nan"), pytest.param("!!binary AAE=", id="binary")])
def test_a_mapping_body_json_cannot_hold_stops_the_step(tmp_path, backend, value):
    _write_body_project(tmp_path, backend.server_port, f"{{sku: A1, value: {value}}}")

    assert run_project(str(tmp_path), use_printer=False) is False
    failure = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot().find("testsuite/testcase/failure")  # nosec B314
    assert (failure is not None and failure.get("code"), backend.received) == ("E0403", [])


# A header is text wherever the file writes it, an alias shared with the body and a merge key included, and the
# body that alias reaches is still JSON, so its 1.10 is a number.
def test_a_header_reached_through_an_alias_or_a_merge_key_goes_as_written(tmp_path, backend):
    _write_project(tmp_path, f"""\
x-json-post: &json_post
  method: POST
  headers:
    X-Api-Version: &version 1.10
api:
  collections:
    shop:
      name: Shop
      base_url: http://127.0.0.1:{backend.server_port}
      apis:
        order:
          name: Create order
          endpoint: /orders
          request:
            <<: *json_post
            body:
              version: *version
          expected_result:
            expected_status: 201
""")

    assert run_project(str(tmp_path), use_printer=False) is True
    [(headers, raw)] = backend.received
    assert (headers.get("X-Api-Version"), json.loads(raw)) == ("1.10", {"version": 1.1})


def _project(tmp_path, port: int, collection_headers: dict, request_fields: dict) -> None:
    order = {"name": "Create order", "endpoint": "/orders", "request": {"method": "POST", **request_fields},
             "expected_result": {"expected_status": 201}}
    collection = {"name": "Shop", "base_url": f"http://127.0.0.1:{port}", "global_headers": collection_headers, "apis": {"order": order}}
    _write_project(tmp_path, yaml.dump({"api": {"collections": {"shop": collection}}}, Dumper=_Dumper))


def _write_body_project(tmp_path, port: int, body_yaml: str) -> None:
    _write_project(tmp_path, f"""\
api:
  collections:
    shop:
      name: Shop
      base_url: http://127.0.0.1:{port}
      apis:
        order:
          name: Create order
          endpoint: /orders
          request:
            method: POST
            body: {body_yaml}
          expected_result:
            expected_status: 201
""")


def _write_project(tmp_path, api_yaml: str) -> None:
    (tmp_path / "test_cases").mkdir()
    (tmp_path / "modules").mkdir()
    (tmp_path / "config.yaml").write_text(_CONFIG)
    (tmp_path / "api.yaml").write_text(api_yaml)
    (tmp_path / "elements.csv").write_text(
        'Element_Name,Element_ID\nqty,2\npath,C:\\\\new\nfield,remark\nnote,"a""b"\nreply,"x"", ""role"": ""admin"\n'
        'order,"{""sku"": ""A1""}"\n'
    )
    (tmp_path / "modules" / "modules.csv").write_text("module_name,module_step,param_1\nOrder,Invoke API,shop.order\n")
    (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nPlace an order,Order\n")


@pytest.mark.parametrize("section, schema, passes", [
    ("api:", "{properties: {on: {type: boolean}}}", False),
    ("api:", "{properties: {2024: {type: number}}}", False),
    ("APIs:", "{properties: {yes: {const: no}}}", False),
    ("api:", "{required: [on, yes], properties: {on: {enum: [on, off]}, yes: {const: false}}}", True),
])
def test_response_schema_reads_unquoted_json_names_and_values(tmp_path, backend, section, schema, passes):
    backend.response = b'{"on": "on", "2024": "n/a", "yes": false}'
    _write_project(tmp_path, f"""{section}
  collections:
    shop:
      name: Shop
      base_url: http://127.0.0.1:{backend.server_port}
      apis:
        order:
          name: Create order
          endpoint: /orders
          request: {{method: POST}}
          expected_result:
            expected_status: 201
            json_schema: {schema}
""")

    assert run_project(str(tmp_path), use_printer=False) is passes
    if not passes:
        failure = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot().find("testsuite/testcase/failure")  # nosec B314
        assert failure is not None
        assert failure.get("code") == "E0410"
