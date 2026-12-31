"""What Invoke API sends: an API file's values reach the server as the file writes them."""
import datetime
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
    # A mapping under a form Content-Type goes as its fields, as an OAuth token endpoint reads them: a list is one field
    # per item, and a value that is not text goes as JSON writes it.
    pytest.param({}, {"headers": {"Content-Type": _FORM}, "body": {"grant_type": "password", "max": 1.5, "otp": None, "qty": "${qty}",
                                                                    "remember": True, "scope": ["read", "write"], "username": "a b&c"}},
                 {"Content-Type": _FORM}, b"grant_type=password&max=1.5&otp=&qty=2&remember=true&scope=read&scope=write&username=a+b%26c",
                 id="mapping_body_under_form_content_type"),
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
    # Unquoted, YAML reads these as a date and a timestamp.
    pytest.param({}, {"body": {"checkin": datetime.date(2026, 12, 24), "at": [datetime.datetime(2026, 12, 24, 9, 30)]}},
                 {"Content-Type": _JSON}, {"checkin": "2026-12-24", "at": ["2026-12-24T09:30:00"]}, id="date_and_timestamp_body"),
    pytest.param({}, {"body": {datetime.date(2026, 12, 24): "open"}}, {"Content-Type": _JSON}, {"2026-12-24": "open"}, id="date_key_body"),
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


# YAML writes these as .nan and !!binary, which JSON cannot hold.
@pytest.mark.parametrize("value", [pytest.param(float("nan"), id="nan"), pytest.param(b"\x00\x01", id="binary")])
def test_a_mapping_body_json_cannot_hold_stops_the_step(tmp_path, backend, value):
    _project(tmp_path, backend.server_port, {}, {"body": {"sku": "A1", "value": value}})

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


# A form body is a mapping, and each field holds text, a number, a boolean, nothing or a list of those.
@pytest.mark.parametrize("body", [
    pytest.param({"sku": "A1", "value": {"sku": "A1"}}, id="mapping_field"),
    pytest.param({"sku": "A1", "value": [["read"]]}, id="list_in_a_list"),
    pytest.param(["sku=A1"], id="list_body"),
])
def test_a_form_body_a_form_cannot_hold_stops_the_step(tmp_path, backend, body):
    _project(tmp_path, backend.server_port, {}, {"headers": {"Content-Type": _FORM}, "body": body})

    assert run_project(str(tmp_path), use_printer=False) is False
    failure = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot().find("testsuite/testcase/failure")  # nosec B314
    assert (failure is not None and failure.get("code"), backend.received) == ("E0403", [])


def _project(tmp_path, port: int, collection_headers: dict, request_fields: dict) -> None:
    order = {"name": "Create order", "endpoint": "/orders", "request": {"method": "POST", **request_fields},
             "expected_result": {"expected_status": 201}}
    collection = {"name": "Shop", "base_url": f"http://127.0.0.1:{port}", "global_headers": collection_headers, "apis": {"order": order}}
    _write_project(tmp_path, yaml.dump({"api": {"collections": {"shop": collection}}}, Dumper=_Dumper))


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
