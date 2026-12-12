"""What Invoke API sends: an API file's values reach the server as the file writes them."""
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


class _Backend(BaseHTTPRequestHandler):
    server: _Server

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.received.append((self.headers, raw))
        payload = b'{"id": 7}'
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


# What an unquoted body value is sent as: a boolean or null as YAML 1.2 spells them and a JSON number keep their type,
# and anything else is the text written, where YAML 1.1 would read 0123 as 83, 12:30 as 750, NO as false, 1_000 as
# 1000, .nan as NaN and a date or a timestamp as one, and JSON would read NaN as a number it cannot write.
_UNQUOTED_BODY = [
    ("leading_zero", "0123", "0123"), ("clock_time", "12:30", "12:30"), ("no", "NO", "NO"), ("yes", "yes", "yes"),
    ("underscore", "1_000", "1_000"), ("dot_nan", ".nan", ".nan"), ("nan", "NaN", "NaN"),
    ("plus", "+1", "+1"), ("date", "2026-12-24", "2026-12-24"), ("timestamp", "2026-12-24 09:30:00", "2026-12-24 09:30:00"),
    ("integer", "2", 2), ("true", "true", True), ("title_true", "True", True), ("null", "null", None), ("tilde", "~", None),
]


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
    pytest.param({}, {}, {"Content-Type": None}, None, id="omitted_body"),
    # Under a content type that is not JSON, the text is the body.
    pytest.param({}, {"headers": {"content-type": _FORM}, "body": "sku=A1&qty=${qty}"}, {"Content-Type": _FORM}, b"sku=A1&qty=2",
                 id="text_body_under_form_content_type"),
    # The request's Content-Type replaces the collection's whatever their case, and decides how the body is filled.
    pytest.param({"content-type": "text/plain"}, {"headers": {"Content-Type": _JSON}, "body": '{"note": "${note}"}'},
                 {"Content-Type": _JSON}, rb'{"note": "a\"b"}', id="request_content_type_replaces_the_collections"),
    # A header goes as the file writes it, where unquoted YAML would read a number, a boolean or a date
    # (1.10 as 1.1, 0123 as 83, 12:30 as 750, yes as true).
    *(pytest.param({}, {"headers": {"X-Value": _Unquoted(text)}, "body": {"sku": "A1"}}, {"X-Value": text}, {"sku": "A1"},
                   id=f"unquoted_header_{label}")
      for label, text in [("integer", "2"), ("true", "true"), ("decimal", "1.10"), ("leading_zero", "0123"),
                          ("clock_time", "12:30"), ("yes", "yes"), ("exponent", "1.0e+3")]),
    pytest.param({"X-Since": _Unquoted("2026-12-24")}, {"body": {"sku": "A1"}}, {"X-Since": "2026-12-24"}, {"sku": "A1"},
                 id="unquoted_date_collection_header"),
    # A mapping body goes as JSON, so an unquoted value goes as JSON reads it.
    pytest.param({}, {"body": {name: _Unquoted(text) for name, text, _ in _UNQUOTED_BODY}}, {"Content-Type": _JSON},
                 {name: sent for name, _, sent in _UNQUOTED_BODY}, id="unquoted_body_values"),
    # A number goes as written, which a float would change: 1.10 to 1.1, 1E+2 to 100.0, 1e400 to inf, 1e-400 and -0 to 0.
    pytest.param({}, {"body": {name: _Unquoted(text) for name, text in [("version", "1.10"), ("e", "1E+2"), ("max", "1e400"),
                                                                          ("tiny", "1e-400"), ("neg", "-0")]}},
                 {"Content-Type": _JSON}, b'{"e": 1E+2, "max": 1e400, "neg": -0, "tiny": 1e-400, "version": 1.10}',
                 id="unquoted_body_numbers_as_written"),
    # A whole body written unquoted too: it is the text 0123, which is not JSON, so it goes as one JSON string.
    pytest.param({}, {"body": _Unquoted("0123")}, {"Content-Type": _JSON}, b'"0123"', id="unquoted_scalar_body"),
    pytest.param({}, {"body": _Unquoted("1.10")}, {"Content-Type": _JSON}, b"1.10", id="unquoted_scalar_number_body"),
    # Nested maps and lists too, and a key is text, as a JSON key is.
    pytest.param({}, {"body": {"items": [{"sku": _Unquoted("0123")}, _Unquoted("1.10")],
                               "by": {_Unquoted("1.10"): "a", _Unquoted("yes"): "b", _Unquoted("~"): "c", _Unquoted("null"): "d"}}},
                 {"Content-Type": _JSON}, b'{"by": {"1.10": "a", "null": "d", "yes": "b", "~": "c"}, "items": [{"sku": "0123"}, 1.10]}',
                 id="unquoted_nested_body"),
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


# What JSON cannot hold stops the step: bytes and a NaN the file asks for with a tag (E0403). Text tagged by hand as a
# number JSON writes, which the body would send as it is, makes the file unreadable, so the API is not found (E0601).
@pytest.mark.parametrize(("value", "code"), [
    pytest.param("!!binary AAE=", "E0403", id="binary"),
    pytest.param("!!float .nan", "E0403", id="tagged_nan"),
    pytest.param("!<tag:optics-framework.org,2026:json-number> NaN", "E0601", id="number_tag_by_hand"),
])
def test_a_mapping_body_json_cannot_hold_stops_the_step(tmp_path, backend, value, code):
    _write_body_project(tmp_path, backend.server_port, f"{{sku: A1, value: {value}}}")

    assert run_project(str(tmp_path), use_printer=False) is False
    failure = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot().find("testsuite/testcase/failure")  # nosec B314
    assert (failure is not None and failure.get("code"), backend.received) == (code, [])


# Each path keeps its rule through aliases and merge keys. A header is text, an alias shared with the body included.
# A body reached through an alias or a merge key is read as JSON reads it: its 1.10 is that number, its 0123 text.
# Two collections that share one aliased map of APIs each keep the whole of it.
def test_aliases_and_merge_keys_keep_each_paths_rule(tmp_path, backend):
    _write_project(tmp_path, f"""\
x-json-post: &json_post
  method: POST
  headers:
    X-Api-Version: &version 1.10
    X-Zip: &zip 0123
x-apis: &apis
  order:
    name: Create order
    endpoint: /orders
    request:
      <<: *json_post
      body:
        <<: {{zip: *zip}}
        version: *version
    expected_result:
      expected_status: 201
api:
  collections:
    shop: {{name: Shop, base_url: "http://127.0.0.1:{backend.server_port}", apis: *apis}}
    outlet: {{name: Outlet, base_url: "http://127.0.0.1:{backend.server_port}", apis: *apis}}
""", calls=("shop.order", "outlet.order"))

    assert run_project(str(tmp_path), use_printer=False) is True
    sent = [(headers.get("X-Api-Version"), headers.get("X-Zip"), raw) for headers, raw in backend.received]
    assert sent == [("1.10", "0123", b'{"zip": "0123", "version": 1.10}')] * 2


# A value the file quotes or tags is read as YAML reads it, so a file can still send 0123 as 83 or 12 as text.
def test_a_quoted_or_tagged_body_value_goes_as_yaml_reads_it(tmp_path, backend):
    _write_body_project(tmp_path, backend.server_port,
                        "{zip: '0123', code: !!int 0123, label: !!str 12, plain: ! 12, at: !!timestamp 2026-12-24 09:30:00}")

    assert run_project(str(tmp_path), use_printer=False) is True
    [(_, raw)] = backend.received
    assert json.loads(raw) == {"zip": "0123", "code": 83, "label": "12", "plain": "12", "at": "2026-12-24T09:30:00"}


def _project(tmp_path, port: int, collection_headers: dict, request_fields: dict) -> None:
    order = {"name": "Create order", "endpoint": "/orders", "request": {"method": "POST", **request_fields},
             "expected_result": {"expected_status": 201}}
    collection = {"name": "Shop", "base_url": f"http://127.0.0.1:{port}", "global_headers": collection_headers, "apis": {"order": order}}
    _write_project(tmp_path, yaml.dump({"api": {"collections": {"shop": collection}}}, Dumper=_Dumper))


def _write_body_project(tmp_path, port: int, body_yaml: str) -> None:
    """A project whose one request's body is ``body_yaml``, written into the API file as it is."""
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


def _write_project(tmp_path, api_yaml: str, calls: tuple[str, ...] = ("shop.order",)) -> None:
    (tmp_path / "test_cases").mkdir()
    (tmp_path / "modules").mkdir()
    (tmp_path / "config.yaml").write_text(_CONFIG)
    (tmp_path / "api.yaml").write_text(api_yaml)
    (tmp_path / "elements.csv").write_text(
        'Element_Name,Element_ID\nqty,2\npath,C:\\\\new\nfield,remark\nnote,"a""b"\nreply,"x"", ""role"": ""admin"\n'
        'order,"{""sku"": ""A1""}"\n'
    )
    (tmp_path / "modules" / "modules.csv").write_text("module_name,module_step,param_1\n" + "".join(f"Order,Invoke API,{call}\n" for call in calls))
    (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nPlace an order,Order\n")
