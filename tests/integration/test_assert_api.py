"""Assert API waits for a response, and it does not repeat a request that would write a new row."""
import json
import logging
import socket
import threading
import time
import xml.etree.ElementTree as ET  # nosec B405
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from optics_framework.common.logging_config import internal_logger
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
Bad Expression,Assert API,shop.unused,$.status,$$$,timeout=5
Text Is Ready,Assert API,shop.ready,$,$ == 'ready',timeout=5
Count Becomes Positive,Assert API,shop.count,$.count,$ > 0,timeout=5
Use The Next API,Assert API,${api_choice},$,$ == 'ready',timeout=5
Slow Answer,Assert API,shop.slow,$.status,$ == 'shipped',timeout=1
Hidden Token,Read Data,${token},token.csv,,
Hidden Token,Assert API,shop.secret,$,$ == 'ready',timeout=1
Body Keeps Arriving,Assert API,shop.drip,$.status,$ == 'shipped',timeout=1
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
Bad expression,Bad Expression
Text is ready,Text Is Ready
Count becomes positive,Count Becomes Positive
Use the next API,Use The Next API
Slow answer,Slow Answer
Hidden token,Hidden Token
Body keeps arriving,Body Keeps Arriving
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
        missing:
          name: Missing
          endpoint: /need/${{absent}}
          request:
            method: GET
        ready:
          name: Ready
          endpoint: /ready
          request:
            method: GET
          expected_result:
            expected_status: 200
        count:
          name: Count
          endpoint: /count
          request:
            method: GET
          expected_result:
            expected_status: 200
        slow:
          name: Slow
          endpoint: /slow
          request:
            method: GET
          expected_result:
            expected_status: 200
        secret:
          name: Secret lookup
          endpoint: /lookup/${{token}}
          request:
            method: GET
        drip:
          name: Drip
          endpoint: /drip
          request:
            method: GET
          expected_result:
            expected_status: 200
"""


class _Shop(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - the stdlib server calls this name
        self.server.calls.append(("GET", self.path))
        if self.path in ("/pending", "/once"):
            self._reply(200, {"status": "pending"})
        elif self.path == "/ready":
            self._raw(200, b"ready", "text/plain")
        elif self.path == "/count":
            self._count()
        elif self.path == "/slow":
            self._slow()
        elif self.path == "/drip":
            self._drip()
        elif self.path.startswith("/lookup/"):
            self._reset()
        elif self.path.startswith("/orders/"):
            self._order()
        else:
            self._reply(404, {"status": "missing"})

    def _count(self) -> None:
        self.server.counts += 1
        value = None if self.server.counts < 3 else 1
        self._reply(200, {"count": value})

    def _slow(self) -> None:
        for _ in range(40):
            time.sleep(0.1)
        try:
            self._reply(200, {"status": "shipped"})
        except OSError:
            return

    def _reset(self) -> None:
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            return

    def _drip(self) -> None:
        raw = b'{"status":"shipped"}'
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            for index in range(len(raw)):
                self.wfile.write(raw[index:index + 1])
                self.wfile.flush()
                time.sleep(0.2)
            self.server.drip_finished = True
        except OSError:
            self.server.drip_closed = True

    def _order(self) -> None:
        self.server.order_gets += 1
        seen = self.server.order_gets
        if seen == 1:
            self._reply(404, {"status": "missing"})
        elif seen == 2:
            self._reply(200, {"status": "pending"})
        else:
            self._reply(200, {"status": "shipped"})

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
        self._raw(status, json.dumps(body).encode(), "application/json")

    def _raw(self, status: int, raw: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, format, *args):  # noqa: A002 - matches the stdlib method
        return


def _project(tmp_path, port: int) -> None:
    (tmp_path / "test_cases").mkdir()
    (tmp_path / "modules").mkdir()
    (tmp_path / "config.yaml").write_text(_CONFIG)
    (tmp_path / "token.csv").write_text("value\ns3cr3t-token-value\n", encoding="utf-8")
    (tmp_path / "apis.yaml").write_text(_api_yaml(port))
    (tmp_path / "modules" / "modules.csv").write_text(_MODULES)
    (tmp_path / "test_cases" / "test_cases.csv").write_text(_CASES)
    (tmp_path / "elements.csv").write_text("Element_Name,Element_ID\napi_choice,shop.missing\napi_choice,shop.ready\n")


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


class _ErrorLog(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


def _became(predicate, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return bool(predicate())


@pytest.mark.black_box
def test_assert_api_waits_until_the_value_arrives_and_does_not_repeat_a_create(tmp_path):
    logs = _ErrorLog()
    internal_logger.addHandler(logs)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Shop)
    server.calls, server.order_gets, server.again, server.counts = [], 0, 0, 0
    server.drip_closed, server.drip_finished = False, False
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
        bad_expression = _step(cases["Bad expression"], "Assert API")
        assert (cases["Bad expression"].get("status"), bad_expression.get("code")) == ("FAIL", "E0403")
        assert _calls(server, "GET", "/unused") == 0

        assert cases["Text is ready"].get("status") == "PASS"
        assert cases["Count becomes positive"].get("status") == "PASS"
        assert _calls(server, "GET", "/count") == 3
        assert cases["Use the next API"].get("status") == "PASS"
        assert _calls(server, "GET", "/ready") == 2
        assert not any(path.startswith("/need") for _, path in server.calls)

        slow = _step(cases["Slow answer"], "Assert API")
        assert cases["Slow answer"].get("status") == "FAIL"
        assert float(slow.get("elapsed")) < 3

        hidden = _step(cases["Hidden token"], "Assert API")
        logged = "\n".join(logs.lines)
        assert hidden.get("code") == "E0401"
        assert "s3cr3t-token-value" not in logged
        assert "lookup/****" in logged
        assert "s3cr3t-token-value" not in (hidden.get("message") or "")

        drip = _step(cases["Body keeps arriving"], "Assert API")
        assert (cases["Body keeps arriving"].get("status"), drip.get("code")) == ("FAIL", "E0401")
        assert float(drip.get("elapsed")) < 3
        assert "did not finish" in (drip.get("message") or "")
        assert _became(lambda: server.drip_closed, 2)
        assert server.drip_finished is False
        api_log = (tmp_path / "execution_output" / "api_details.log").read_text(encoding="utf-8")
        assert "/drip" not in api_log
    finally:
        internal_logger.removeHandler(logs)
        server.shutdown()
