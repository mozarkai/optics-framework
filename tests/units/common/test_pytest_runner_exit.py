"""Regression tests for PytestRunner exit-code handling and stop propagation."""

import asyncio
from types import SimpleNamespace

import pytest

from optics_framework.common.config_handler import ConfigHandler
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.events import get_event_manager
from optics_framework.common.runner.test_runnner import PytestRunner
from optics_framework.helper.execute import run_project
from tests.units.fakes import FakeSession


def _write_failing_project(project_dir) -> str:
    (project_dir / "config.yaml").write_text(
        "driver_sources: []\nelements_sources: []\n", encoding="utf-8"
    )
    (project_dir / "test_cases.csv").write_text(
        "test_case,test_step\nTC1,FailMod\n", encoding="utf-8"
    )
    (project_dir / "modules.csv").write_text(
        "module_name,module_step,param_1,param_2\nFailMod,Evaluate,${x},${missing}\n",
        encoding="utf-8",
    )
    return str(project_dir)


def test_repeat_failure_returns_false_cleanly(tmp_path):
    project = _write_failing_project(tmp_path)

    passed = run_project(project, runner="pytest", use_printer=False, repeat=2)

    assert passed is False


@pytest.mark.parametrize(
    "exit_code",
    [
        pytest.ExitCode.INTERRUPTED,
        pytest.ExitCode.INTERNAL_ERROR,
        pytest.ExitCode.USAGE_ERROR,
        pytest.ExitCode.NO_TESTS_COLLECTED,
    ],
)
def test_non_test_failure_exit_code_raises_even_after_failed_case(
    tmp_path, monkeypatch, exit_code
):
    project = _write_failing_project(tmp_path)
    orig_main = pytest.main

    def exit_abnormally(args):
        orig_main(args)
        return exit_code

    monkeypatch.setattr(pytest, "main", exit_abnormally)

    with pytest.raises(OpticsError, match="Pytest execution failed") as exc_info:
        run_project(project, runner="pytest", use_printer=False, repeat=2)

    assert exc_info.value.code == Code.E0701


@pytest.mark.parametrize("stop_exc", [KeyboardInterrupt("ctrl-c"), SystemExit(2)])
def test_stop_inside_end_test_case_propagates(tmp_path, monkeypatch, stop_exc):
    session = FakeSession({"TC1": ["FailMod"]}, {"FailMod": [("Broken", [])]})
    session.config.execution_output_path = str(tmp_path)
    session.config_handler = ConfigHandler(session.config)
    event_manager = get_event_manager(session.session_id)

    def broken():
        raise RuntimeError("step failed")

    dummy_device = SimpleNamespace(
        session_id="d1",
        config=session.config,
        elements=session.elements,
        optics=SimpleNamespace(),
        driver=None,
    )
    runner = PytestRunner(
        session,
        {"broken": broken},
        event_manager,
        devices={"D1": (dummy_device, {"broken": broken})},
    )

    def interrupt_capture(_test_case):
        raise stop_exc

    monkeypatch.setattr(runner, "_capture_failure_artifacts", interrupt_capture)

    coro = runner.run_all()
    with pytest.raises(type(stop_exc)):
        asyncio.run(coro)
