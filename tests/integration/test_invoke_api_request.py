"""What Invoke API sends: an API file's values reach the server as the file writes them."""
import datetime
import json
import threading
from collections.abc import Iterator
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
    received: list[tuple[dict[str, str], object]]


class _Backend(BaseHTTPRequestHandler):
    server: _Server

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.received.append((dict(self.headers), json.loads(raw) if raw else None))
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


@pytest.mark.parametrize(("collection_headers", "request_fields", "sent_headers", "sent_body"), [
    ({}, {"body": {"sku": "A1"}}, {}, {"sku": "A1"}),
    # Copied from an API's docs as text; ${qty} only makes it JSON once it is filled in.
    ({}, {"body": '{"sku": "A1", "qty": ${qty}}'}, {}, {"sku": "A1", "qty": 2}),
    # YAML reads 2 and true as a number and a boolean; a header is text.
    ({"X-Retry": 3}, {"headers": {"X-Api-Version": 2, "X-Dry-Run": True}, "body": {"sku": "A1"}},
     {"X-Retry": "3", "X-Api-Version": "2", "X-Dry-Run": "true"}, {"sku": "A1"}),
    # Unquoted, YAML reads these as a date and a timestamp.
    ({}, {"body": {"checkin": datetime.date(2026, 12, 24), "at": [datetime.datetime(2026, 12, 24, 9, 30)]}},
     {}, {"checkin": "2026-12-24", "at": ["2026-12-24T09:30:00"]}),
], ids=["mapping_body", "json_text_body", "number_and_boolean_headers", "date_and_timestamp_body"])
def test_an_api_call_sends_what_its_file_writes(tmp_path, backend, collection_headers, request_fields, sent_headers, sent_body):
    order = {"name": "Create order", "endpoint": "/orders", "request": {"method": "POST", **request_fields},
             "expected_result": {"expected_status": 201}}
    collection = {"name": "Shop", "base_url": f"http://127.0.0.1:{backend.server_port}",
                  "global_headers": collection_headers, "apis": {"order": order}}
    (tmp_path / "test_cases").mkdir()
    (tmp_path / "modules").mkdir()
    (tmp_path / "config.yaml").write_text(_CONFIG)
    (tmp_path / "api.yaml").write_text(yaml.safe_dump({"api": {"collections": {"shop": collection}}}))
    (tmp_path / "elements.csv").write_text("Element_Name,Element_ID\nqty,2\n")
    (tmp_path / "modules" / "modules.csv").write_text("module_name,module_step,param_1\nOrder,Invoke API,shop.order\n")
    (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nPlace an order,Order\n")

    assert run_project(str(tmp_path), use_printer=False) is True
    [(headers, body)] = backend.received
    assert ({name: headers.get(name) for name in sent_headers}, body) == (sent_headers, sent_body)
