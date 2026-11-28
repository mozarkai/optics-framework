"""A test case whose steps name their devices: the steps are read from CSV and YAML, checked and run."""
import re

import pytest

pytestmark = pytest.mark.black_box

BROWSER = "    driver_sources:\n      - playwright: {enabled: true, capabilities: {headless: true}}\n"
SOURCES = "elements_sources:\n  - playwright_find_element: {enabled: true}\n"
DEVICES = SOURCES + "devices:\n  PH1:\n" + BROWSER + "  PH2:\n" + BROWSER
ONE_BROWSER = SOURCES + BROWSER.replace("    ", "")


def _csv(steps):
    return "test_cases.csv", "test_case,test_step,device\n" + "".join(f"Ride,{step},{device}\n" for step, device in steps)


def _yaml(steps):
    lines = (f"      - {step}: {device}\n" if device else f"      - {step}\n" for step, device in steps)
    return "test_cases.yaml", "Test Cases:\n  - Ride:\n" + "".join(lines)


@pytest.fixture(params=[_csv, _yaml], ids=["csv", "yaml"])
def project(tmp_path, request):
    """A project of two devices; the returned function writes its test case, in CSV or in YAML."""
    (tmp_path / "modules.csv").write_text("module_name,module_step,param_1\nGreet,Sleep,0\nWave,Sleep,0\n")
    (tmp_path / "elements.csv").write_text("Element_Name,Element_ID\nGreeting,text=Hello\n")
    (tmp_path / "config.yaml").write_text(DEVICES)

    def write(steps):
        name, text = request.param(steps)
        (tmp_path / name).write_text(text)
        return tmp_path
    return write


def _shown(result):
    return " ".join((result.stdout + result.stderr).replace("│", " ").split())


def test_a_dry_run_runs_a_module_once_for_each_step_that_names_it(project, cli):
    result = cli("dry_run", str(project([("Greet", "PH1"), ("Greet", "PH2"), ("Wave", "PH1")])), "--output", "plain")
    modules = re.findall(r'PASS +module "(\w+)"', result.stdout)
    assert (result.returncode, modules) == (0, ["Greet", "Greet", "Wave"])


@pytest.mark.parametrize(("config", "steps", "problem"), [
    (DEVICES, [("Greet", "PH1"), ("Wave", "PH3")], "Ride: step 'Wave' names device PH3, and config.yaml has PH1, PH2."),
    (DEVICES, [("Greet", "PH1"), ("Wave", "")], "Ride: step 'Wave' names no device, and config.yaml has PH1, PH2."),
    (ONE_BROWSER, [("Greet", "PH1")], "Ride: step 'Greet' names device PH1, and config.yaml has no devices block."),
    (DEVICES, [("Greet", "PH3")] * 12, "config.yaml has PH1, PH2. and 2 more steps."),
], ids=["a device that config.yaml does not have", "a step with no device", "a device in a project with no devices block",
        "more wrong steps than the panel shows"])
def test_a_step_with_a_wrong_device_stops_the_run_before_it_starts(project, cli, config, steps, problem):
    folder = project(steps)
    (folder / "config.yaml").write_text(config)
    result = cli("dry_run", str(folder))
    assert (result.returncode != 0, problem in _shown(result)) == (True, True)


def test_execute_does_not_run_a_devices_block_yet(project, cli):
    result = cli("execute", str(project([("Greet", "PH1"), ("Wave", "PH2")])))
    assert (result.returncode != 0, "cannot run a devices block yet" in _shown(result)) == (True, True)


@pytest.mark.parametrize("step", ["{Greet: PH1, Wave: PH2}", "{Greet: [PH1, PH2]}", "{Greet: }"],
                         ids=["two modules", "two devices", "no device"])
def test_a_yaml_step_that_is_not_one_module_and_its_device_stops_the_run(tmp_path, cli, step):
    (tmp_path / "modules.csv").write_text("module_name,module_step,param_1\nGreet,Sleep,0\n")
    (tmp_path / "config.yaml").write_text(DEVICES)
    (tmp_path / "test_cases.yaml").write_text(f"Test Cases:\n  - Ride:\n      - {step}\n")
    result = cli("dry_run", str(tmp_path))
    assert (result.returncode != 0, "is not a module name or one 'module: device' pair" in _shown(result)) == (True, True)
