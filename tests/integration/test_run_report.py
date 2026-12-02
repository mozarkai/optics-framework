import json
import os
import signal
import socket
import subprocess  # nosec B404
import sys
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

_MODULES = (
    "module_name,module_step,param_1,param_2\n"
    "Pass,Evaluate,${total},1 + 1\n"
    "Break,Not A Keyword,,\n"
)


def _project(tmp_path, test_cases: str, config: str = _CONFIG, modules: str = _MODULES) -> None:
    (tmp_path / "test_cases").mkdir()
    (tmp_path / "modules").mkdir()
    (tmp_path / "config.yaml").write_text(config)
    (tmp_path / "modules" / "modules.csv").write_text(modules)
    (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\n" + test_cases)


def _report(tmp_path) -> tuple[dict[str, ET.Element], ET.Element]:
    suite = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot().find("testsuite")  # nosec B314
    assert suite is not None
    return {case.get("name"): case for case in suite.findall("testcase")}, suite


def _run(tmp_path, test_cases: str) -> tuple[bool, dict[str, ET.Element], ET.Element]:
    _project(tmp_path, test_cases)
    passed = run_project(str(tmp_path), use_printer=False)
    return passed, *_report(tmp_path)


@pytest.fixture
def run_with(tmp_path, cli):
    def run(runner: str, test_cases: str) -> tuple[bool, dict[str, ET.Element], ET.Element]:
        _project(tmp_path, test_cases)
        passed = cli("execute", str(tmp_path), "--runner", runner, "--output", "none").returncode == 0
        return passed, *_report(tmp_path)
    return run


_RUNNERS = pytest.mark.parametrize("runner", ["test_runner", "pytest"])


@_RUNNERS
def test_failed_suite_setup_skips_every_test_but_runs_the_suite_teardown(run_with, runner):
    passed, cases, suite = run_with(runner, (
        "Suite Setup,Break\n"
        "Test Setup,Pass\n"
        "TC One,Pass\n"
        "Test Teardown,Pass\n"
        "Suite Teardown,Pass\n"
    ))
    assert passed is False
    setup = cases["Suite Setup"]
    assert (setup.get("status"), setup.get("kind")) == ("FAIL", "suite_setup")
    failure = setup.find("failure")
    assert failure is not None
    assert failure.get("code") == "E0402"
    assert failure.get("message", "").startswith("'Not A Keyword' is not a keyword.")
    assert setup.find("kw/kw").get("code") == "E0402"
    for name, kind in [("Test Setup (TC One)", "setup"), ("TC One", "test"), ("Test Teardown (TC One)", "teardown")]:
        case = cases[name]
        assert (case.get("status"), case.get("kind")) == ("NOT_RUN", kind)
        assert case.find("skipped").get("message", "").startswith("Suite setup failed: 'Not A Keyword' is not a keyword.")
        assert [kw.get("status") for kw in case.iter("kw")] == ["NOT_RUN", "NOT_RUN"]
    assert (cases["Suite Teardown"].get("status"), cases["Suite Teardown"].get("kind")) == ("PASS", "suite_teardown")
    assert (suite.get("tests"), suite.get("failures"), suite.get("skipped")) == ("5", "1", "3")


@_RUNNERS
def test_failed_test_setup_skips_only_its_test_and_still_runs_its_teardown(run_with, runner):
    passed, cases, _ = run_with(runner, (
        "Test Setup,Break\n"
        "TC One,Pass\n"
        "TC Two,Pass\n"
        "Test Teardown,Pass\n"
    ))
    assert passed is False
    for test in ("TC One", "TC Two"):
        assert cases[f"Test Setup ({test})"].get("status") == "FAIL"
        assert cases[test].get("status") == "NOT_RUN"
        assert cases[test].find("skipped").get("message", "").startswith("Setup failed: 'Not A Keyword' is not a keyword.")
        assert cases[f"Test Teardown ({test})"].get("status") == "PASS"


def test_only_a_name_ending_in_setup_or_teardown_wraps_the_tests(tmp_path):
    passed, cases, _ = _run(tmp_path, (
        "Web Suite Setup,Pass\n"
        "Login teardown check,Pass\n"
        "Setup wizard opens,Pass\n"
        "Web Suite Teardown,Pass\n"
    ))
    assert passed is True
    assert [(name, case.get("kind")) for name, case in cases.items()] == [
        ("Web Suite Setup", "suite_setup"),
        ("Login teardown check", "test"),
        ("Setup wizard opens", "test"),
        ("Web Suite Teardown", "suite_teardown"),
    ]


def test_a_module_listed_twice_in_a_test_case_runs_twice(tmp_path):
    passed, cases, _ = _run(tmp_path, "TC One,Pass\nTC One,Pass\n")
    assert passed is True
    assert [
        (module.get("name"), module.get("status"), [keyword.get("status") for keyword in module.findall("kw")])
        for module in cases["TC One"].findall("kw")
    ] == [("Pass", "PASS", ["PASS"]), ("Pass", "PASS", ["PASS"])]


@pytest.mark.parametrize("test_cases, kind", [
    ("Suite Setup,Pass\nWeb Suite Setup,Pass\nTC One,Pass\n", "suite setup"),
    ("Login Setup,Pass\nCart Setup,Pass\nTC One,Pass\n", "test setup"),
])
def test_two_setups_of_one_kind_stop_the_run(tmp_path, capsys, monkeypatch, test_cases, kind):
    monkeypatch.setenv("COLUMNS", "300")
    with pytest.raises(SystemExit) as exc:
        _run(tmp_path, test_cases)
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "Cannot start: E0503" in err
    assert f"more than one {kind}" in err


def _execute(tmp_path, *args: str, stdout: int = subprocess.DEVNULL) -> subprocess.Popen:
    env = {k: v for k, v in os.environ.items() if k != "OPTICS_SKIP_PREFLIGHT"}
    return subprocess.Popen(  # nosec B603
        [sys.executable, "-m", "optics_framework.helper.cli", "execute", str(tmp_path), *args],
        stdout=stdout, stderr=subprocess.DEVNULL, env=env, text=True,
    )



def test_api_har_records_each_redirect_exchange(tmp_path):
    class RedirectAPI(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(303)
            self.send_header("Location", "/result?job=42")
            self.end_headers()

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"id": 42}')

    with ThreadingHTTPServer(("127.0.0.1", 0), RedirectAPI) as server:
        base_url = f"http://127.0.0.1:{server.server_port}"
        (tmp_path / "apis.yaml").write_text(
            f"""api:
  collections:
    jobs:
      name: Jobs
      base_url: {base_url}
      apis:
        create:
          name: Create
          endpoint: /jobs
          request:
            method: POST
            body: {{name: example}}
          expected_result:
            expected_status: 200
            jsonpath_assertions:
              - path: '$.id'
                condition: '$ == 42'
"""
        )
        _project(tmp_path, "Create job,Call API\n", modules=_MODULES + "Call API,Invoke API,jobs.create,\n")
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            assert run_project(str(tmp_path), use_printer=False)
        finally:
            server.shutdown()
            worker.join()

    har = json.loads((tmp_path / "execution_output" / "api_details.har").read_text())
    first, final = har["log"]["entries"]
    assert (first["request"]["method"], first["request"]["url"], first["response"]["status"]) == (
        "POST", f"{base_url}/jobs", 303,
    )
    assert first["response"]["redirectURL"] == "/result?job=42"
    assert json.loads(first["request"]["postData"]["text"]) == {"name": "example"}
    assert (final["request"]["method"], final["request"]["url"], final["response"]["status"]) == (
        "GET", f"{base_url}/result?job=42", 200,
    )
    assert final["request"]["queryString"] == [{"name": "job", "value": "42"}]
    assert final["request"]["bodySize"] == 0
    assert json.loads(final["response"]["content"]["text"]) == {"id": 42}


class _Hang(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.called.set()
        self.server.release.wait(30)

    def log_message(self, *args):
        pass


@pytest.fixture
def slow_api(tmp_path):
    """A project whose test case TC Hang calls an API that answers only when the test releases it."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Hang)
    server.called, server.release = threading.Event(), threading.Event()
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    (tmp_path / "apis.yaml").write_text(
        "api:\n  collections:\n    slow:\n      name: Slow\n"
        f"      base_url: http://127.0.0.1:{server.server_port}\n"
        "      apis:\n        hang:\n          name: Hang\n          endpoint: /hang\n"
        "          request:\n            method: GET\n"
    )
    _project(tmp_path, "TC Hang,Call Slow API\nSuite Teardown,Pass\n",
             modules=_MODULES + "Call Slow API,Invoke API,slow.hang,\n")
    yield server
    server.release.set()
    server.shutdown()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no SIGINT to send to a child process")
@pytest.mark.parametrize("sig, exit_code", [(signal.SIGINT, 130), (signal.SIGTERM, 143)])
def test_a_stopped_run_gives_the_running_test_case_e0706(tmp_path, slow_api, sig, exit_code):
    run = _execute(tmp_path)
    assert slow_api.called.wait(60), "the run never reached Invoke API"
    run.send_signal(sig)
    assert run.wait(60) == exit_code
    cases, _ = _report(tmp_path)
    hang = cases["TC Hang"]
    assert hang.get("status") == "ERROR"
    assert hang.find("error").get("code") == "E0706"
    assert hang.find("kw/kw").get("code") == "E0706"
    assert cases["Suite Teardown"].get("status") == "NOT_RUN"


@_RUNNERS
@pytest.mark.parametrize("output", ["plain", "jsonl"])
def test_a_piped_run_prints_a_step_while_the_step_runs(tmp_path, slow_api, runner, output):
    run = _execute(tmp_path, "--runner", runner, "--output", output, stdout=subprocess.PIPE)
    printed = threading.Event()

    def read() -> None:
        for line in run.stdout:
            if "Invoke API" in line:
                printed.set()
    threading.Thread(target=read, daemon=True).start()
    try:
        assert slow_api.called.wait(60), "the run never reached Invoke API"
        # The API holds its answer for 30 s, so a line that comes in 10 s was printed while the step ran.
        assert printed.wait(10)
    finally:
        slow_api.release.set()
        try:
            run.wait(60)
        finally:
            run.kill()


def _unreachable_appium(tmp_path) -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed_port = probe.getsockname()[1]
    _project(tmp_path, "TC One,Pass\n", config=(
        "driver_sources:\n  - appium:\n      enabled: true\n"
        f"      url: http://127.0.0.1:{closed_port}\n"
        "      capabilities:\n        platformName: iOS\n"
        "elements_sources:\n  - appium_find_element:\n      enabled: true\n      capabilities: {}\n"
    ))


def test_a_run_that_cannot_start_gives_each_test_case_its_code(tmp_path):
    _unreachable_appium(tmp_path)
    assert _execute(tmp_path).wait(60) == 1
    cases, _ = _report(tmp_path)
    assert cases["TC One"].get("status") == "ERROR"
    assert cases["TC One"].find("error").get("code") == "E0102"


def test_run_project_on_a_run_that_cannot_start_returns_false_with_its_report(tmp_path, monkeypatch):
    monkeypatch.delenv("OPTICS_SKIP_PREFLIGHT", raising=False)
    _unreachable_appium(tmp_path)
    assert run_project(str(tmp_path), use_printer=False) is False
    cases, _ = _report(tmp_path)
    assert cases["TC One"].find("error").get("code") == "E0102"
