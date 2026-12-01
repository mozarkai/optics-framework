"""One suite run whole on a device of the devices block, and on each of them at the same time."""
import json
import re
from xml.etree import ElementTree

import pytest

pytestmark = pytest.mark.black_box

BROWSER = "    driver_sources:\n      - playwright: {enabled: true, capabilities: {headless: true}}\n"
DEVICES = "elements_sources:\n  - playwright_find_element: {enabled: true}\ndevices:\n" + "".join(
    f"  {device}:\n{BROWSER}    values: {{rider: {rider}}}\n" for device, rider in [("PH1", "ann"), ("PH2", "bob")])
MODULES = "module_name,module_step,param_1,param_2\nGreet,Sleep,0\nIs Ann,Assert Equality,${rider},ann\n"
SUITE = [("Greet", ""), ("Is Ann", "")]


def _project(folder, steps=SUITE, config=DEVICES):
    (folder / "config.yaml").write_text(config)
    (folder / "modules.csv").write_text(MODULES)
    (folder / "test_cases.csv").write_text(
        "test_case,test_step,device\n" + "".join(f"Ride,{step},{device}\n" for step, device in steps))
    return folder


def _shown(result):
    return " ".join((result.stdout + result.stderr).replace("│", " ").split())


def _suites(path):
    """Each test suite of a report, with its test cases and their status."""
    return {suite.get("name"): {case.get("name"): case.get("status") for case in suite.iter("testcase")}
            for suite in ElementTree.parse(path).getroot().iter("testsuite")}


def test_each_device_runs_the_whole_suite_on_every_device_at_once_and_reports_them_side_by_side(tmp_path, cli, chromium):
    folder = _project(tmp_path)
    result = cli("execute", str(folder), "--each-device", "--output", "jsonl")
    events = [json.loads(line) for line in result.stdout.splitlines()]
    cases = {(event["device"], event["name"], event["status"]) for event in events if event["entity_type"] == "test_case"}
    output = folder / "execution_output"
    shown = (result.returncode, cases, _suites(output / "junit_output.xml"), sorted(path.name for path in output.iterdir()))
    assert shown == (1, {("PH1", "Ride", "RUNNING"), ("PH1", "Ride", "PASS"), ("PH2", "Ride", "RUNNING"), ("PH2", "Ride", "FAIL")},
                     {f"{tmp_path.name} [PH1]": {"Ride": "PASS"}, f"{tmp_path.name} [PH2]": {"Ride": "FAIL"}},
                     ["PH1", "PH2", "junit_output.xml"])


def test_one_device_runs_the_whole_suite_into_its_own_output_folder(tmp_path, cli, chromium):
    folder = _project(tmp_path)
    result = cli("execute", str(folder), "--device", "PH1", "--output", "plain")
    report = folder / "execution_output" / "PH1" / "junit_output.xml"
    modules = re.findall(r'PASS +module "([\w ]+)" on (\w+)', result.stdout)
    assert (result.returncode, modules, _suites(report)) == (
        0, [("Greet", "PH1"), ("Is Ann", "PH1")], {tmp_path.name: {"Ride": "PASS"}})


@pytest.mark.parametrize(("args", "config", "steps", "problem"), [
    (["--device", "PH3"], DEVICES, SUITE, "--device PH3: config.yaml has no device PH3; it has PH1, PH2."),
    (["--each-device", "PH1", "PH3"], DEVICES, SUITE, "--device PH3: config.yaml has no device PH3; it has PH1, PH2."),
    (["--device", "PH1"], DEVICES, [("Greet", "PH2")],
     "Ride: step 'Greet' names device PH2; a run on one device takes steps that name none."),
    (["--each-device"], DEVICES, [("Greet", "PH2")],
     "Ride: step 'Greet' names device PH2; a run on one device takes steps that name none."),
    (["--each-device"], "driver_sources:\n  - playwright: {enabled: true}\n", SUITE,
     "--each-device runs the suite on each device of the devices block, and config.yaml has no devices block."),
    (["--device", "PH1"], "driver_sources:\n  - playwright: {enabled: true}\n", SUITE,
     "--device PH1 picks a device of the devices block, and config.yaml has no devices block."),
    (["--each-device", "--jobs", "0"], DEVICES, SUITE, "--jobs 0: give how many devices run at the same time, 1 or more."),
    (["--jobs", "2"], DEVICES, SUITE, "--jobs sets how many devices of --each-device run at the same time; add --each-device."),
], ids=["an unknown device", "an unknown device of several", "a step that names a device", "a step that names a device, each",
        "no devices block, each", "no devices block", "no jobs", "jobs without each device"])
def test_a_run_on_devices_that_cannot_be_done_stops_before_any_device_starts(tmp_path, cli, args, config, steps, problem):
    folder = _project(tmp_path, steps=steps, config=config)
    result = cli("execute", str(folder), *args)
    assert (result.returncode != 0, problem in _shown(result), (folder / "execution_output" / "PH1").exists()) == (True, True, False)
