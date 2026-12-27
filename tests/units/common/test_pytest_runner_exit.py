"""Regression tests for PytestRunner exit-code handling after a failed case."""

import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.helper.execute import run_project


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
