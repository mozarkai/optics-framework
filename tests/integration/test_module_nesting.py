"""Modules that run inside each other (Run Loop, Condition, a step naming a module) stop at 50 levels, not at Python's recursion limit."""
import xml.etree.ElementTree as ET  # nosec B405

import pytest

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

_RUNNERS = pytest.mark.parametrize("runner", ["test_runner", "pytest"])


def _counter(stop: int) -> str:
    """'Again' counts how deep it runs in ${n} and runs itself again through Condition until ${n} reaches ``stop``."""
    return (
        "Start,Evaluate,${n},0\n"
        "Start,Run Loop,Again,1\n"
        "Again,Evaluate,${n},${n} + 1\n"
        f"Again,Condition,${{n}} < {stop},Again\n"
    )


@pytest.fixture
def run(tmp_path, cli):
    def run(runner: str, modules: str, test_cases: str = "TC,Start\n") -> tuple[bool, list[ET.Element]]:
        (tmp_path / "modules").mkdir()
        (tmp_path / "test_cases").mkdir()
        (tmp_path / "config.yaml").write_text(_CONFIG)
        (tmp_path / "modules" / "modules.csv").write_text("module_name,module_step,param_1,param_2\n" + modules)
        (tmp_path / "test_cases" / "test_cases.csv").write_text("test_case,test_step\n" + test_cases)
        passed = cli("execute", str(tmp_path), "--runner", runner, "--output", "none").returncode == 0
        cases = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot().findall("testsuite/testcase")  # nosec B314
        return passed, cases
    return run


@_RUNNERS
def test_a_module_may_run_itself_again_50_levels_deep(run, runner):
    passed, [case] = run(runner, _counter(50))

    assert passed
    assert case.get("status") == "PASS"


@_RUNNERS
def test_modules_that_finish_no_longer_count_toward_the_depth(run, runner):
    passed, [too_deep, shallow] = run(
        runner,
        "Deep,Run Loop,Deep,1\nShallow,Run Loop,Step,60\nStep,Evaluate,${x},1\n",
        test_cases="TooDeep,Deep\nShallowAfterwards,Shallow\n",
    )

    assert not passed
    assert (too_deep.get("name"), too_deep.get("status")) == ("TooDeep", "FAIL")
    assert (shallow.get("name"), shallow.get("status")) == ("ShallowAfterwards", "PASS")


@_RUNNERS
@pytest.mark.parametrize("modules, message, hint", [
    pytest.param(
        _counter(51),
        "Modules nested more than 50 deep: 'Again' runs itself again through Again › Again.",
        "End the loop with a Condition that stops it within 50 levels, or repeat 'Again' with Run Loop and a count.",
        id="condition-that-stops-one-level-too-late",
    ),
    pytest.param(
        "Start,Run Loop,Start,1\n",
        "Modules nested more than 50 deep: 'Start' runs itself again through Start › Start.",
        "End the loop with a Condition that stops it within 50 levels, or repeat 'Start' with Run Loop and a count.",
        id="run-loop-of-its-own-module",
    ),
    pytest.param(
        "Start,Run Loop,Ping,1\nPing,Run Loop,Pong,1\nPong,Run Loop,Ping,1\n",
        "Modules nested more than 50 deep: 'Ping' runs itself again through Ping › Pong › Ping.",
        "End the loop with a Condition that stops it within 50 levels, or repeat 'Ping' with Run Loop and a count.",
        id="two-modules-that-run-each-other",
    ),
    pytest.param(
        "Start,Run Loop,Outer,1\nOuter,Inner,,\nInner,Outer,,\n",
        "Modules nested more than 50 deep: 'Outer' runs itself again through Outer › Inner › Outer.",
        "End the loop with a Condition that stops it within 50 levels, or repeat 'Outer' with Run Loop and a count.",
        id="steps-that-name-each-others-module",
    ),
    pytest.param(
        "Start,Run Loop,Again,1\nAgain,Condition,1 == 1,Again\n",
        "Modules nested more than 50 deep: 'Again' runs itself again through Again › Again.",
        "End the loop with a Condition that stops it within 50 levels, or repeat 'Again' with Run Loop and a count.",
        id="condition-that-never-stops",
    ),
    pytest.param(
        "Start,Condition,Check,Hit\nCheck,Run Loop,Check,1\nHit,Evaluate,${hit},1\n",
        "Modules nested more than 50 deep: 'Check' runs itself again through Check › Check.",
        "End the loop with a Condition that stops it within 50 levels, or repeat 'Check' with Run Loop and a count.",
        id="condition-module-that-runs-itself-is-not-false",
    ),
    pytest.param(
        "Start,Run Loop,M1,1\n" + "".join(f"M{i},Run Loop,M{i + 1},1\n" for i in range(1, 52)) + "M52,Evaluate,${x},1\n",
        "Modules nested more than 50 deep, from 'M1' down to 'M51'.",
        "Run at most 50 modules inside each other.",
        id="51-different-modules",
    ),
])
def test_modules_nested_past_50_levels_fail_the_step_naming_the_loop(run, runner, modules, message, hint):
    passed, [case] = run(runner, modules)

    assert not passed
    assert case.get("status") == "FAIL"
    failure = case.find("failure")
    assert failure is not None
    assert (failure.get("code"), failure.get("message")) == ("E0401", message)
    assert failure.text == f"{message}\n{hint}"
