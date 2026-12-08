"""An API suite runs the same through optics execute and through the pytest and Robot code optics generate writes."""

import json
import shutil
import subprocess  # nosec B404
import sys
import threading
import xml.etree.ElementTree as ET  # nosec B405
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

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

_MODULES = """\
module_name,module_step,param_1
Shop Checks,Invoke API,shop.login
Shop Checks,Invoke API,shop.order_status
"""

# Two files add one API each to the same collection; only the first names the collection's headers.
_AUTH = """\
api:
  collections:
    shop:
      name: shop
      base_url: {base_url}
      global_headers:
        X-Shop: optics
      apis:
        login:
          name: login
          endpoint: /login
          request:
            method: GET
          expected_result:
            expected_status: 200
            extract:
              token: $.token
"""

# ${order_id} comes from the elements file and ${token} from login's response while the suite runs, so the export
# must keep both references and give the session what they read.
_ORDERS = """\
api:
  collections:
    shop:
      name: shop
      base_url: {base_url}
      apis:
        order_status:
          name: order_status
          endpoint: /orders/${{order_id}}
          request:
            method: GET
            headers:
              Authorization: Bearer ${{token}}
          expected_result:
            expected_status: {expected_status}
"""

_WRONG_STATUS = "returned status 200, expected 201"


class _Shop(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.requests.append((self.path, self.headers.get("X-Shop"), self.headers.get("Authorization")))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"token": "t-123"} if self.path == "/login" else {}).encode())

    def log_message(self, *args):
        pass


@pytest.fixture
def shop():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Shop)
    server.requests = []
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    yield server
    server.shutdown()


def _project(folder: Path, base_url: str, expected_status: int) -> Path:
    files = {
        "config.yaml": _CONFIG,
        "test_cases/test_cases.csv": "test_case,test_step\nCheck Shop,Shop Checks\n",
        "modules/modules.csv": _MODULES,
        "test_data/elements.csv": "Element_Name,Element_ID\norder_id,42\n",
        "apis/auth.yaml": _AUTH.format(base_url=base_url),
        "apis/orders.yaml": _ORDERS.format(base_url=base_url, expected_status=expected_status),
    }
    for name, text in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text, encoding="utf-8")
    return folder


def _run(cli, project: Path, runner: str, elsewhere: Path) -> tuple[bool, str]:
    """Whether the suite passed, and what it reported."""
    if runner == "execute":
        passed = cli("execute", str(project), "--output", "none").returncode == 0
        report = ET.parse(project / "execution_output" / "junit_output.xml")  # nosec B314
        return passed, " ".join(failure.get("message", "") for failure in report.iter("failure"))
    generated = cli("generate", str(project), "--framework", runner)
    assert generated.returncode == 0, generated.stdout + generated.stderr
    # The generated tests run on their own, away from the project they came from.
    shutil.copytree(project / "generated" / "Tests", elsewhere)
    if runner == "pytest":
        command = ["-m", "pytest", "-o", "addopts=", "-p", "no:cacheprovider", "test_generated.py"]
    else:
        command = ["-m", "robot", "--outputdir", str(elsewhere / "output"), "test_generated.robot"]
    ran = subprocess.run([sys.executable, *command], cwd=elsewhere, capture_output=True, text=True,  # nosec B603
                         timeout=300, check=False)
    return ran.returncode == 0, ran.stdout + ran.stderr


@pytest.mark.parametrize("runner", ["execute", "pytest", "robot"])
@pytest.mark.parametrize("expected_status, passes", [(200, True), (201, False)], ids=["status matches", "status differs"])
def test_an_api_suite_without_a_driver_runs_the_same_after_generate(tmp_path, cli, shop, runner, expected_status, passes):
    if runner == "robot":
        pytest.importorskip("robot")
    project = _project(tmp_path / "shop", f"http://127.0.0.1:{shop.server_port}", expected_status)

    passed, reported = _run(cli, project, runner, tmp_path / "elsewhere")

    assert passed is passes
    assert (_WRONG_STATUS in reported) is not passes
    assert shop.requests == [("/login", "optics", None), ("/orders/42", "optics", "Bearer t-123")]


@pytest.mark.parametrize("framework, suffix", [("pytest", "py"), ("robot", "robot")])
@pytest.mark.parametrize("flags, written", [((), False), (("--keep-secrets",), True)], ids=["redacted", "kept"])
def test_a_literal_secret_in_an_api_file_is_written_only_with_keep_secrets(tmp_path, cli, framework, suffix, flags, written):
    project = _project(tmp_path / "shop", "http://127.0.0.1:9", 200)
    orders = project / "apis" / "orders.yaml"
    orders.write_text(orders.read_text(encoding="utf-8").replace("${token}", "literal-value-1234"), encoding="utf-8")

    generated = cli("generate", str(project), "--framework", framework, *flags)

    assert generated.returncode == 0, generated.stdout + generated.stderr
    code = (project / "generated" / "Tests" / f"test_generated.{suffix}").read_text(encoding="utf-8")
    assert ("literal-value-1234" in code) is written
