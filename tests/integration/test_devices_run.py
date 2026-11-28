"""A test case whose steps name their devices: the steps are read from CSV and YAML, checked and run."""
import pathlib
import re
from xml.etree import ElementTree

import pytest

from optics_framework.helper.execute import run_project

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
    (DEVICES, [("Greet", "PH3")] * 12, "config.yaml has PH1, PH2. and 2 more steps."),
], ids=["a device that config.yaml does not have", "a step with no device", "more wrong steps than the panel shows"])
def test_a_step_with_a_wrong_device_stops_the_run_before_it_starts(project, cli, config, steps, problem):
    folder = project(steps)
    (folder / "config.yaml").write_text(config)
    result = cli("dry_run", str(folder))
    assert (result.returncode != 0, problem in _shown(result)) == (True, True)


def test_a_project_with_no_devices_block_runs_each_step_on_its_one_device_and_says_so(project, cli):
    folder = project([("Greet", "phone"), ("Wave", "tablet")])
    (folder / "config.yaml").write_text(ONE_BROWSER)
    result = cli("dry_run", str(folder), "--output", "plain")
    modules = re.findall(r'PASS +module "(\w+)"', result.stdout)
    log = " ".join(re.sub(r"\w+\.py:\d+", " ", result.stdout + result.stderr).split())
    said = "config.yaml has no devices block, so the device of a step (phone, tablet) is ignored" in log
    assert (result.returncode, modules, said) == (0, ["Greet", "Wave"], True)


STORE = (pathlib.Path(__file__).parent / "web_fixture" / "index.html").as_uri()
RIDERS = SOURCES + "devices:\n" + "".join(
    f"  {device}:\n{BROWSER}    values: {{email: {email}@example.com, other: {other}@example.com}}\n"
    for device, email, other in [("PH1", "rider", "driver"), ("PH2", "driver", "rider")])
RIDE_MODULES = (
    "module_name,module_step,param_1,param_2,param_3\n"
    f"Open Store,Launch App,{STORE}\n"
    "Sign In,Enter Text,Email,${email}\nSign In,Enter Text,#password,${password}\nSign In,Press Element,Sign in\n"
    "Remember,Evaluate,${first_rider},'${email}'\n"
    "Is Alone,Assert Presence,${email},5\nIs Alone,Is Element,${other},invisible,1\n"
    "Recall,Assert Equality,${first_rider},rider@example.com\n"
    "Rename,Evaluate,${email},'someone'\n"
    "Leave,Close And Terminate App\n"
)
RIDE = [
    ("Suite Setup", "Open Store", "PH1"), ("Suite Setup", "Open Store", "PH2"),
    ("Ride", "Sign In", "PH1"), ("Ride", "Sign In", "PH2"), ("Ride", "Remember", "PH1"),
    ("Ride", "Is Alone", "PH1"), ("Ride", "Is Alone", "PH2"), ("Ride", "Recall", "PH2"),
    ("Suite Teardown", "Leave", "PH1"), ("Suite Teardown", "Leave", "PH2"),
]


def _ride(folder, rows=RIDE, config=RIDERS):
    (folder / "config.yaml").write_text(config)
    (folder / "modules.csv").write_text(RIDE_MODULES)
    (folder / "elements.csv").write_text("Element_Name,Element_ID\npassword,secret\n")
    (folder / "test_cases.csv").write_text("test_case,test_step,device\n" + "".join(",".join(row) + "\n" for row in rows))
    return folder


def _modules(folder):
    """Each module of the one report, with its test case and its status."""
    report = ElementTree.parse(folder / "execution_output" / "junit_output.xml")
    return [(case.get("name"), module.get("name"), module.get("status"))
            for case in report.iter("testcase") for module in case.findall("kw")]


def test_two_browsers_take_turns_and_each_acts_on_its_own_screen_with_its_own_values(tmp_path, chromium):
    folder = _ride(tmp_path)
    assert run_project(str(folder), use_printer=False) is True
    assert _modules(folder) == [(case, module, "PASS") for case, module, _ in RIDE]
    assert [path.name for path in (folder / "execution_output").glob("junit_output*")] == ["junit_output.xml"]


def test_a_failed_step_fails_its_test_case_and_the_teardown_still_runs_on_each_device(tmp_path, chromium):
    folder = _ride(tmp_path, rows=[row for row in RIDE if row != ("Ride", "Sign In", "PH2")])
    assert run_project(str(folder), use_printer=False) is False
    assert _modules(folder)[4:] == [
        ("Ride", "Is Alone", "PASS"), ("Ride", "Is Alone", "FAIL"), ("Ride", "Recall", "NOT_RUN"),
        ("Suite Teardown", "Leave", "PASS"), ("Suite Teardown", "Leave", "PASS"),
    ]


@pytest.mark.parametrize(("config", "passes"), [(RIDERS, True), (RIDERS.replace(", other: rider@example.com", ""), False)],
                         ids=["each device has the values", "one device lacks a value"])
def test_a_dry_run_reads_the_values_of_the_device_of_each_step(tmp_path, cli, config, passes):
    result = cli("dry_run", str(_ride(tmp_path, config=config)), "--output", "plain")
    lacks = re.findall(r'FAIL +module "(.+?)"', result.stdout)
    assert (result.returncode == 0, lacks) == (passes, [] if passes else ["Is Alone"])


@pytest.mark.parametrize("command", ["execute", "dry_run"])
@pytest.mark.parametrize(("step", "refusal"), [
    (("Ride", "Rename", "PH1"), "'email' is a value of device PH1"),
    (("Ride", "Remember", "PH1"), "'first_rider' is a value of device PH2"),
], ids=["a value of the step's device", "a value of another device"])
def test_a_step_cannot_store_a_name_that_a_device_value_holds(tmp_path, cli, command, step, refusal):
    config = RIDERS.replace("other: rider@example.com", "other: rider@example.com, first_rider: nobody")
    result = cli(command, str(_ride(tmp_path, rows=[step], config=config)), "--output", "plain")
    assert (result.returncode != 0, refusal in result.stdout) == (True, True)


def test_a_device_leaves_out_the_shared_element_sources_of_another_devices_driver(tmp_path, cli, chromium):
    phone = "  PH3:\n    driver_sources:\n      - appium: {enabled: true}\n"
    config = RIDERS.replace(SOURCES, SOURCES + "  - appium_find_element: {enabled: true}\n") + phone
    result = cli("execute", str(_ride(tmp_path, config=config)), "--output", "plain")
    assert (result.returncode, "Appium driver is not initialized" in result.stdout + result.stderr) == (0, False)


def test_a_device_that_cannot_start_stops_the_run_and_is_named(tmp_path, cli):
    folder = _ride(tmp_path, config=RIDERS + "  PH3:\n    driver_sources:\n      - playwrite: {enabled: true}\n",
                   rows=[*RIDE, ("Ride", "Leave", "PH3")])
    result = cli("execute", str(folder), "--output", "plain")
    assert (result.returncode != 0, "Device PH3 did not start" in _shown(result), result.stdout) == (True, True, "")


def test_a_device_whose_server_does_not_answer_stops_the_run_before_any_step(tmp_path, cli):
    phone = "  PH3:\n    driver_sources:\n      - appium: {enabled: true, url: 'http://127.0.0.1:9', capabilities: {platformName: iOS}}\n"
    folder = _ride(tmp_path, config=RIDERS + phone, rows=[*RIDE, ("Ride", "Leave", "PH3")])
    result = cli("execute", str(folder), "--output", "plain")
    shown = (result.returncode != 0, "Device PH3: No Appium server reachable at http://127.0.0.1:9." in _shown(result), result.stdout)
    assert shown == (True, True, "")


def test_the_pytest_runner_does_not_run_a_devices_block_yet(project, cli):
    result = cli("execute", str(project([("Greet", "PH1"), ("Wave", "PH2")])), "--runner", "pytest")
    assert (result.returncode != 0, "cannot run a devices block yet" in _shown(result)) == (True, True)


@pytest.mark.parametrize("step", ["{Greet: PH1, Wave: PH2}", "{Greet: [PH1, PH2]}", "{Greet: }"],
                         ids=["two modules", "two devices", "no device"])
def test_a_yaml_step_that_is_not_one_module_and_its_device_stops_the_run(tmp_path, cli, step):
    (tmp_path / "modules.csv").write_text("module_name,module_step,param_1\nGreet,Sleep,0\n")
    (tmp_path / "config.yaml").write_text(DEVICES)
    (tmp_path / "test_cases.yaml").write_text(f"Test Cases:\n  - Ride:\n      - {step}\n")
    result = cli("dry_run", str(tmp_path))
    assert (result.returncode != 0, "is not a module name or one 'module: device' pair" in _shown(result)) == (True, True)
