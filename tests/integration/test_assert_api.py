"""Assert API waits for a response, and it does not repeat a request that would write a new row."""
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

_MODULES = """\
module_name,module_step,param_1,param_2,param_3,param_4
Wait For Shipment,Invoke API,shop.create,,,
Wait For Shipment,Assert API,shop.order,$.status,$ == 'shipped',timeout=5
Wait For Shipment,Invoke API,shop.order,,,
Order Stays Pending,Assert API,shop.pending,$.status,$ == 'shipped',timeout=3
One Look,Assert API,shop.once,$.status,$ == 'shipped',timeout=0
Repeat Safe Write,Assert API,shop.again,$.ready,$ == 'yes',timeout=5
Create Is Not Repeated,Assert API,shop.once_only,$.ready,$ == 'yes',timeout=5
Bad Timeout,Assert API,shop.unused,$.status,$ == 'shipped',timeout=later
Bad Path,Assert API,shop.unused,$.[,$ == 'shipped',timeout=5
"""

_CASES = """\
test_case,test_step
Order ships,Wait For Shipment
Order stays pending,Order Stays Pending
One look,One Look
Repeat a safe write,Repeat Safe Write
A create is not repeated,Create Is Not Repeated
Bad timeout,Bad Timeout
Bad path,Bad Path
"""


def _api_yaml(port: int) -> str:
    return f"""\
api:
  collections:
    shop:
      name: Shop
      base_url: http://127.0.0.1:{port}
      apis:
        create:
          name: Create order
          endpoint: /orders
          request:
            method: POST
            body:
              sku: pen
          expected_result:
            expected_status: 201
            extract:
              order_id: $.id
        order:
          name: Read order
          endpoint: /orders/${{order_id}}
          request:
            method: GET
          expected_result:
            expected_status: 200
        pending:
          name: Read pending
          endpoint: /pending
          request:
            method: GET
          expected_result:
            expected_status: 200
        once:
          name: Read once
          endpoint: /once
          request:
            method: GET
          expected_result:
            expected_status: 200
        again:
          name: Save again
          endpoint: /again
          request:
            method: POST
            repeatable: true
          expected_result:
            expected_status: 200
        once_only:
          name: Create once
          endpoint: /create-once
          request:
            method: POST
        unused:
          name: Unused
          endpoint: /unused
          request:
            method: GET
"""


class _Shop(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - the stdlib server calls this name
        self.server.calls.append(("GET", self.path))
        if self.path == "/pending" or self.path == "/once":
            self._reply(200, {"status": "pending"})
            return
        if self.path.startswith("/orders/"):
            self.server.order_gets += 1
            seen = self.server.order_gets
            if seen == 1:
                self._reply(404, {"status": "missing"})
            elif seen == 2:
                self._reply(200, {"status": "pending"})
            else:
                self._reply(200, {"status": "shipped"})
            return
        self._reply(404, {"status": "missing"})

    def do_POST(self):  # noqa: N802 - the stdlib server calls this name
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length:
            self.rfile.read(length)
        self.server.calls.append(("POST", self.path))
        if self.path == "/orders":
            self._reply(201, {"id": "42"})
            return
        if self.path == "/again":
            self.server.again += 1
            self._reply(200, {"ready": "yes" if self.server.again >= 2 else "no"})
            return
        self._reply(200, {"ready": "yes"})

    def _reply(self, status: int, body: dict) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, format, *args):  # noqa: A002 - matches the stdlib method
        return


def _project(tmp_path, port: int) -> None:
    (tmp_path / "test_cases").mkdir()
    (tmp_path / "modules").mkdir()
    (tmp_path / "config.yaml").write_text(_CONFIG)
    (tmp_path / "apis.yaml").write_text(_api_yaml(port))
    (tmp_path / "modules" / "modules.csv").write_text(_MODULES)
    (tmp_path / "test_cases" / "test_cases.csv").write_text(_CASES)


def _cases(tmp_path) -> dict[str, ET.Element]:
    suite = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot().find("testsuite")  # nosec B314
    assert suite is not None
    return {case.get("name"): case for case in suite.findall("testcase")}


def _calls(server, method: str, path: str) -> int:
    return sum(1 for sent, sent_path in server.calls if sent == method and sent_path == path)


def _step(case: ET.Element, name: str) -> ET.Element:
    found = [kw for kw in case.iter("kw") if kw.get("name") == name and kw.find("kw") is None]
    assert found, [(kw.get("name"), kw.get("status"), kw.get("code")) for kw in case.iter("kw")]
    return found[0]


@pytest.mark.black_box
def test_assert_api_waits_until_the_value_arrives_and_does_not_repeat_a_create(tmp_path):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Shop)
    server.calls, server.order_gets, server.again = [], 0, 0
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    try:
        _project(tmp_path, server.server_port)
        passed = run_project(str(tmp_path), use_printer=False)
        cases = _cases(tmp_path)

        assert passed is False
        shipped = cases["Order ships"]
        assert shipped.get("status") == "PASS"
        assert [kw.get("status") for kw in shipped.iter("kw") if kw.find("kw") is None] == ["PASS", "PASS", "PASS"]
        assert _calls(server, "POST", "/orders") == 1
        assert _calls(server, "GET", "/orders/42") == 4
        assert server.order_gets == 4

        pending = _step(cases["Order stays pending"], "Assert API")
        assert (cases["Order stays pending"].get("status"), pending.get("code")) == ("FAIL", "X0401")
        assert "'pending'" in pending.get("message", "")
        assert "attempt" in pending.get("message", "")
        assert _calls(server, "GET", "/pending") >= 2

        once = _step(cases["One look"], "Assert API")
        assert (cases["One look"].get("status"), once.get("code")) == ("FAIL", "X0401")
        assert "1 attempt" in once.get("message", "")
        assert _calls(server, "GET", "/once") == 1

        assert cases["Repeat a safe write"].get("status") == "PASS"
        assert _calls(server, "POST", "/again") == 2

        refused = _step(cases["A create is not repeated"], "Assert API")
        assert (cases["A create is not repeated"].get("status"), refused.get("code")) == ("FAIL", "E0403")
        assert "POST" in refused.get("message", "")
        assert "repeatable" in refused.get("message", "")
        assert _calls(server, "POST", "/create-once") == 0

        bad_timeout = _step(cases["Bad timeout"], "Assert API")
        assert (cases["Bad timeout"].get("status"), bad_timeout.get("code")) == ("FAIL", "E0403")
        assert "timeout" in bad_timeout.get("message", "")
        bad_path = _step(cases["Bad path"], "Assert API")
        assert (cases["Bad path"].get("status"), bad_path.get("code")) == ("FAIL", "E0403")
        assert "not valid" in bad_path.get("message", "")
        assert _calls(server, "GET", "/unused") == 0
    finally:
        server.shutdown()
