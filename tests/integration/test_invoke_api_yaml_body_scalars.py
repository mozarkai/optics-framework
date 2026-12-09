"""Issue 2061, end to end: unquoted YAML body scalars reach the wire as JSON, not as YAML 1.1.

The reproducing run writes the request body with plain (unquoted) YAML scalars
that YAML 1.1 would read as octal / base-60 / boolean; a local echo server
checks what actually arrives on the wire.
"""

import json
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


class _Server(ThreadingHTTPServer):
    bodies: list[dict]


class _Echo(BaseHTTPRequestHandler):
    server: _Server

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length)
        self.server.bodies.append(json.loads(raw))
        payload = b"{}"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        pass


@pytest.fixture
def echo():
    server = _Server(("127.0.0.1", 0), _Echo)
    server.bodies = []
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def test_yaml_body_unquoted_scalars_arrive_as_json(tmp_path, echo):
    (tmp_path / "test_cases").mkdir(exist_ok=True)
    (tmp_path / "modules").mkdir(exist_ok=True)
    (tmp_path / "config.yaml").write_text(_CONFIG)
    (tmp_path / "api.yaml").write_text(f"""api:
  collections:
    c1:
      name: Orders
      base_url: "http://127.0.0.1:{echo.server_port}/"
      apis:
        call:
          name: Echo
          endpoint: "/echo"
          request:
            method: POST
            body:
              zip: 0123
              starts: 12:30
              answer: NO
              version: 1.10
              qty: 2
              price: 10.5
              active: true
          expected_result:
            expected_status: 200
""", encoding="utf-8")
    (tmp_path / "modules" / "modules.csv").write_text("module_name,module_step,param_1\nCall,Invoke API,c1.call\n")
    (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\nCheck API,Call\n")

    run_project(str(tmp_path), use_printer=False)

    suite = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot().find("testsuite")  # nosec B314
    case = suite.find("testcase")
    assert case is not None
    assert case.get("status") == "PASS"
    (body,) = echo.bodies
    assert body == {
        "zip": "0123",
        "starts": "12:30",
        "answer": "NO",
        "version": "1.10",
        "qty": 2,
        "price": 10.5,
        "active": True,
    }
