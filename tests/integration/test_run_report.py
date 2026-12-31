import io
import os
import signal
import socket
import subprocess  # nosec B404
import sys
import threading
import xml.etree.ElementTree as ET  # nosec B405
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from rich.console import Console

from optics_framework.api.flow_control import FlowControl
from optics_framework.common.runner import printers
from optics_framework.common.runner.event_stream import OutputMode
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


@pytest.mark.parametrize("command", ["execute", "dry_run"])
def test_a_module_ends_with_the_result_of_its_keywords(tmp_path, cli, command):
    _project(tmp_path, "TC One,Pass\nTC One,Late Break\nTC One,Pass\n", modules=_MODULES + (
        "Late Break,Evaluate,${first},1\n"
        "Late Break,Not A Keyword,,\n"
        "Late Break,Evaluate,${last},1\n"
    ))
    cli(command, str(tmp_path), "--output", "none")
    cases, _ = _report(tmp_path)
    assert [
        (module.get("name"), module.get("status"), module.get("code"), module.get("endtime") is not None,
         [keyword.get("status") for keyword in module.findall("kw")])
        for module in cases["TC One"].findall("kw")
    ] == [
        ("Pass", "PASS", None, True, ["PASS"]),
        ("Late Break", "FAIL", "E0402", True, ["PASS", "FAIL", "NOT_RUN"]),
        ("Pass", "NOT_RUN", None, False, ["NOT_RUN"]),
    ]


def test_two_setups_of_one_kind_stop_the_run(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("COLUMNS", "300")
    with pytest.raises(SystemExit) as exc:
        _run(tmp_path, "Suite Setup,Pass\nWeb Suite Setup,Pass\nTC One,Pass\n")
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "Cannot start: E0503" in err
    assert "more than one suite setup" in err


def _execute(tmp_path, *args: str, stdout: int = subprocess.DEVNULL, group: bool = False) -> subprocess.Popen:
    """The run; with ``group`` on Windows, in a console process group of its own, which a test can send Ctrl-Break."""
    env = {k: v for k, v in os.environ.items() if k != "OPTICS_SKIP_PREFLIGHT"}
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if group and sys.platform == "win32" else 0
    return subprocess.Popen(  # nosec B603
        [sys.executable, "-m", "optics_framework.helper.cli", "execute", str(tmp_path), *args],
        stdout=stdout, stderr=subprocess.DEVNULL, env=env, text=True, creationflags=flags,
    )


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


_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="Windows has no SIGINT to send to a child process")
_WINDOWS = pytest.mark.skipif(sys.platform != "win32", reason="Ctrl-Break is a Windows console event")


@pytest.mark.parametrize("sig, exit_code", [
    pytest.param("SIGINT", 130, marks=_POSIX, id="SIGINT"),
    pytest.param("SIGTERM", 143, marks=_POSIX, id="SIGTERM"),
    # The second stop of a GitHub Actions cancel on Windows. Windows wakes a socket read for no signal, so the stop
    # takes effect when the API answers, 30 s in; with no handler for SIGBREAK the run ended at once, with no report.
    pytest.param("SIGBREAK", 149, marks=_WINDOWS, id="Ctrl-Break"),
])
def test_a_stopped_run_gives_the_running_test_case_e0706(tmp_path, slow_api, sig, exit_code):
    run = _execute(tmp_path, group=sig == "SIGBREAK")
    assert slow_api.called.wait(60), "the run never reached Invoke API"
    if sig == "SIGBREAK":
        os.kill(run.pid, signal.CTRL_BREAK_EVENT)
    else:
        run.send_signal(getattr(signal, sig))
    assert run.wait(90) == exit_code
    cases, _ = _report(tmp_path)
    hang = cases["TC Hang"]
    assert hang.get("status") == "ERROR"
    assert hang.find("error").get("code") == "E0706"
    assert hang.find("kw/kw").get("code") == "E0706"
    assert cases["Suite Teardown"].get("status") == "NOT_RUN"


@_RUNNERS
def test_a_piped_run_prints_a_step_while_the_step_runs(tmp_path, slow_api, runner):
    run = _execute(tmp_path, "--runner", runner, "--output", "plain", stdout=subprocess.PIPE)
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


def test_a_live_tree_shows_the_running_step_while_it_waits_for_http(tmp_path, slow_api, monkeypatch):
    shown = threading.Event()
    observed = threading.Event()

    class Terminal(io.StringIO):
        def write(self, text):
            if any("Invoke API" in line and "RUNNING" in line for line in text.splitlines()):
                shown.set()
            return super().write(text)

    def release_when_visible():
        try:
            if slow_api.called.wait(15) and shown.wait(10):
                observed.set()
        finally:
            slow_api.release.set()

    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setenv("COLUMNS", "120")
    console = Console(file=Terminal(), width=120, height=20, force_terminal=True, force_interactive=True,
                      legacy_windows=False)
    monkeypatch.setattr(printers, "get_console", lambda: console)
    watcher = threading.Thread(target=release_when_visible, daemon=True)
    watcher.start()
    try:
        run_project(str(tmp_path), output=OutputMode.TREE)
        assert observed.is_set(), "the live tree must show the running keyword before the API is released"
    finally:
        slow_api.release.set()
        watcher.join(timeout=30)


@pytest.mark.parametrize("stopped_by", [KeyboardInterrupt, SystemExit])
def test_a_tree_run_stopped_inside_a_keyword_lets_go_of_the_terminal(tmp_path, monkeypatch, stopped_by):
    def stop(*_args):
        raise stopped_by

    monkeypatch.setattr(FlowControl, "evaluate", stop)
    _project(tmp_path, "TC One,Stop\n", modules="module_name,module_step,param_1,param_2\nStop,Evaluate,total,1\n")
    terminal = io.StringIO()
    console = Console(file=terminal, width=120, height=20, force_terminal=True, force_interactive=True,
                      legacy_windows=False)
    monkeypatch.setattr(printers, "get_console", lambda: console)
    project = str(tmp_path)
    try:
        with pytest.raises(stopped_by):
            run_project(project, output=OutputMode.TREE)
        before = len(terminal.getvalue())
        console.print("after the run")
        assert terminal.getvalue()[before:] == "after the run\n"
    finally:
        # A tree left live would keep redrawing over the output of every later test.
        printers.TreeResultPrinter.get_instance().stop_live()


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


def test_run_project_on_a_run_that_cannot_start_returns_false_with_its_report(tmp_path, monkeypatch):
    monkeypatch.delenv("OPTICS_SKIP_PREFLIGHT", raising=False)
    _unreachable_appium(tmp_path)
    assert run_project(str(tmp_path), use_printer=False) is False
    cases, _ = _report(tmp_path)
    assert cases["TC One"].find("error").get("code") == "E0102"
