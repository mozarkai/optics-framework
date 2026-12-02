import asyncio
import json
import threading
import xml.etree.ElementTree as ET  # nosec B405
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from optics_framework.helper.execute import ExecuteRunner, RunnerArgs

CONFIG = """\
driver_sources:
  - appium:
      enabled: false
elements_sources:
  - appium_find_element:
      enabled: false
"""

API_FILE = """\
api:
  collections:
    orders:
      name: "Orders"
      base_url: "http://127.0.0.1:{port}/"
      apis:
        get_order:
          name: "get_order"
          endpoint: "/v1/orders/101"
          request:
            method: GET
          expected_result:
            expected_status: 200
            jsonpath_assertions:
              - path: "$.status"
                condition: "$ == 'PAID'"
"""


@pytest.fixture
def server():
    """A local HTTP server whose next response the test chooses."""
    reply = {"status": 200, "body": {"status": "PAID"}}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(reply["status"])
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(reply["body"]).encode())

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    reply["port"] = httpd.server_port
    yield reply
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def run(tmp_path, server):
    """Writes a tiny project, runs it like `optics execute`, returns the results."""
    def run():
        (tmp_path / "config.yaml").write_text(CONFIG, encoding="utf-8")
        (tmp_path / "orders.yaml").write_text(API_FILE.format(port=server["port"]), encoding="utf-8")
        (tmp_path / "elements.csv").write_text("Element_Name,Element_ID\n", encoding="utf-8")
        (tmp_path / "modules.csv").write_text(
            "module_name,module_step,param_1\nCheck Order,Invoke API,orders.get_order\n", encoding="utf-8")
        (tmp_path / "test_cases.csv").write_text(
            "test_case,test_step\nGet Order,Check Order\n", encoding="utf-8")
        args = RunnerArgs(folder_path=str(tmp_path), runner="test_runner", use_printer=False)
        return asyncio.run(ExecuteRunner(args).execute())
    return run


def _failure_codes(tmp_path):
    report = ET.parse(tmp_path / "execution_output" / "junit_output.xml")
    return {failure.get("code") for failure in report.iter("failure")}


@pytest.mark.parametrize(
    "status, body",
    [
        pytest.param(500, {"error": "boom"}, id="wrong-status"),
        pytest.param(200, {"status": "PENDING"}, id="wrong-value"),
    ],
)
def test_a_failed_api_check_is_reported_with_e0403(run, server, tmp_path, status, body):
    server.update(status=status, body=body)

    results = run()

    assert results["Get Order"].status == "FAIL"
    assert "E0403" in _failure_codes(tmp_path)


def test_a_relative_endpoint_joins_the_base_url_with_one_slash(run, tmp_path):
    results = run()

    assert results["Get Order"].status == "PASS"
    log = (tmp_path / "execution_output" / "api_details.log").read_text(encoding="utf-8")
    url = json.loads(log.splitlines()[0])["url"]
    assert "//v1" not in url
