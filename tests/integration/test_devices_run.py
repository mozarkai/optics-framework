"""A test case whose steps name their devices: the steps are read from CSV and YAML, checked, run and reported."""
import json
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


RUNNERS = pytest.mark.parametrize("runner", ["test_runner", "pytest"])


@RUNNERS
def test_a_dry_run_runs_a_module_once_for_each_step_that_names_it_and_names_the_device(project, cli, runner):
    steps = [("Greet", "PH1"), ("Greet", "PH2"), ("Wave", "PH1")]
    result = cli("dry_run", str(project(steps)), "--runner", runner, "--output", "plain")
    assert (result.returncode, re.findall(r'PASS +module "(\w+)" on (\w+)', result.stdout)) == (0, steps)


FROM_A_VARIABLE = SOURCES + "devices:\n  $from: $RUN_DEVICES\n  PH3:\n" + BROWSER
A_BROWSER = {"driver_sources": [{"playwright": {"enabled": True, "capabilities": {"headless": True}}}]}


def test_a_devices_block_takes_its_devices_from_a_variable_and_from_the_file(project, cli, monkeypatch):
    steps = [("Greet", "PH1"), ("Wave", "PH2"), ("Greet", "PH3")]
    folder = project(steps)
    (folder / "config.yaml").write_text(FROM_A_VARIABLE)
    monkeypatch.setenv("RUN_DEVICES", json.dumps({"PH1": A_BROWSER, "PH2": A_BROWSER}))
    result = cli("dry_run", str(folder), "--output", "plain")
    assert (result.returncode, re.findall(r'PASS +module "(\w+)" on (\w+)', result.stdout)) == (0, steps)


@pytest.mark.parametrize(("command", "config", "value", "problem"), [
    ("dry_run", SOURCES + "devices: {$from: $RUN_DEVICES}\n", '{"PH1": {"values": {"pin": "1234"}}}',
     "The config takes its devices from $RUN_DEVICES, but no device of that value holds driver_sources."),
    ("generate", FROM_A_VARIABLE, json.dumps({"PH1": A_BROWSER}),
     "config.yaml takes its devices from $from. Write the devices out in config.yaml to generate code."),
], ids=["a variable that holds no device", "generated code needs the devices in the file"])
def test_devices_from_a_variable_that_cannot_be_used_stop_the_command(project, cli, monkeypatch, command, config, value, problem):
    folder = project([("Greet", "PH1")])
    (folder / "config.yaml").write_text(config)
    monkeypatch.setenv("RUN_DEVICES", value)
    result = cli(command, str(folder))
    assert (result.returncode != 0, problem in _shown(result)) == (True, True)


@pytest.mark.parametrize("command", ["dry_run", "generate"])
@pytest.mark.parametrize(("config", "steps", "problem"), [
    (DEVICES, [("Greet", "PH1"), ("Wave", "PH3")], "Ride: step 'Wave' names device PH3, and config.yaml has PH1, PH2."),
    (DEVICES, [("Greet", "PH1"), ("Wave", "")], "Ride: step 'Wave' names no device, and config.yaml has PH1, PH2."),
    (DEVICES, [("Greet", "PH3")] * 12, "config.yaml has PH1, PH2. and 2 more steps."),
], ids=["a device that config.yaml does not have", "a step with no device", "more wrong steps than the panel shows"])
def test_a_step_with_a_wrong_device_stops_the_run_before_it_starts(project, cli, command, config, steps, problem):
    folder = project(steps)
    (folder / "config.yaml").write_text(config)
    result = cli(command, str(folder))
    assert (result.returncode != 0, problem in _shown(result)) == (True, True)


def test_a_project_with_no_devices_block_runs_each_step_on_its_one_device_and_says_so(project, cli):
    folder = project([("Greet", "phone"), ("Wave", "tablet")])
    (folder / "config.yaml").write_text(ONE_BROWSER)
    result = cli("dry_run", str(folder), "--output", "plain")
    modules = re.findall(r'PASS +module "(\w+)"', result.stdout)
    log = " ".join(re.sub(r"\w+\.py:\d+", " ", result.stdout + result.stderr).split())
    said = "config.yaml has no devices block, so the device of a step (phone, tablet) is ignored" in log
    assert (result.returncode, modules, said, '" on ' in result.stdout) == (0, ["Greet", "Wave"], True, False)


STORE = (pathlib.Path(__file__).parent / "web_fixture" / "index.html").as_uri()
RIDERS = SOURCES + "devices:\n" + "".join(
    f"  {device}:\n{BROWSER}    values: {{email: {email}@example.com, other: {other}@example.com}}\n"
    for device, email, other in [("PH1", "rider", "driver"), ("PH2", "driver", "rider")])
RIDE_MODULES = (
    "module_name,module_step,param_1,param_2,param_3\n"
    f"Open Store,Launch App,{STORE}\n"
    "Sign In,Enter Text,Email,${email}\nSign In,Enter Text,#password,${password}\nSign In,Press Element,Sign in\n"
    "Remember,Evaluate,'${email}',store_as=first_rider\n"
    "Is Alone,Assert Presence,${email},5\nIs Alone,Is Element,${other},invisible,1\n"
    "Recall,Assert Equality,${first_rider},rider@example.com\n"
    "Rename,Evaluate,'someone',store_as=email\n"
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


def _report(folder):
    return ElementTree.parse(folder / "execution_output" / "junit_output.xml")


def _modules(folder):
    """Each module of the one report, with its test case, its device and its status; a step has the device of its module."""
    return [(case.get("name"), module.get("name"), "+".join({module.get("device"), *(step.get("device") for step in module)}), module.get("status"))
            for case in _report(folder).iter("testcase") for module in case.findall("kw")]


def _saved(folder, capture):
    """The files of one capture, without the time that each name starts with."""
    return sorted(path.name.split("-")[-1] for path in (folder / "execution_output").glob(f"*-{capture}_*"))


@RUNNERS
def test_two_browsers_take_turns_and_each_acts_on_its_own_screen_with_its_own_values(tmp_path, chromium, runner):
    folder = _ride(tmp_path)
    assert run_project(str(folder), runner=runner, use_printer=False) is True
    assert _modules(folder) == [(*row, "PASS") for row in RIDE]
    assert [path.name for path in (folder / "execution_output").glob("junit_output*")] == ["junit_output.xml"]


ONE_SIGNS_IN = [row for row in RIDE if row != ("Ride", "Sign In", "PH2")]
SEEN = RIDERS.replace(SOURCES, SOURCES + "  - playwright_page_source: {enabled: true}\n  - playwright_screenshot: {enabled: true}\n")
NO_SCREENSHOT = SEEN.replace("  - playwright_screenshot: {enabled: true}\n", "")


@RUNNERS
@pytest.mark.parametrize(("config", "kinds"), [(SEEN, ("html", "jpg")), (NO_SCREENSHOT, ("html",))],
                         ids=["screenshot and page source", "no source takes a screenshot"])
def test_a_failed_step_names_its_device_keeps_what_each_device_shows_and_the_teardown_runs_on_each(tmp_path, cli, chromium, runner, config, kinds):
    folder = _ride(tmp_path, rows=ONE_SIGNS_IN, config=config)
    result = cli("execute", str(folder), "--runner", runner, "--output", "plain")
    failure = _report(folder).find(".//testcase[@name='Ride']/failure")
    failed = re.findall(r'FAIL +(module|keyword) "(.+?)" on (\w+)', result.stdout)
    assert (result.returncode != 0, failed, failure.get("device"), failure.text.splitlines()[-1]) == (
        True, [("keyword", "Assert Presence", "PH2"), ("module", "Is Alone", "PH2")], "PH2", "Device: PH2")
    assert _modules(folder)[4:] == [
        ("Ride", "Is Alone", "PH1", "PASS"), ("Ride", "Is Alone", "PH2", "FAIL"), ("Ride", "Recall", "PH2", "NOT_RUN"),
        ("Suite Teardown", "Leave", "PH1", "PASS"), ("Suite Teardown", "Leave", "PH2", "PASS"),
    ]
    assert _saved(folder, "failure") == [f"failure_Ride_{device}.{kind}" for device in ("PH1", "PH2") for kind in kinds]


def test_the_end_of_a_run_leaves_what_each_device_shows_and_names_the_device_of_an_error_screen(tmp_path, chromium):
    folder = _ride(tmp_path, rows=ONE_SIGNS_IN, config=SEEN)
    (folder / "error_definitions.csv").write_text("error_code,match_string,description,severity\nE900,rider@example.com,Signed in,low\n")
    assert run_project(str(folder), use_printer=False) is False
    output = folder / "execution_output"
    [step] = json.loads((output / "failed_steps_elements.json").read_text())
    shown = _report(folder).find(".//testcase[@name='on-screen-error-detection']/failure")
    assert (_saved(folder, "end_of_run"), step["device"], shown.get("device"), shown.get("message")) == (
        [f"end_of_run_{device}.{kind}" for device in ("PH1", "PH2") for kind in ("html", "jpg")],
        "PH2", "PH1", "PH1 | E900 | low | rider@example.com | Signed in")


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
def test_a_step_cannot_store_a_name_that_a_device_value_holds(tmp_path, cli, request, command, step, refusal):
    if command == "execute":
        request.getfixturevalue("chromium")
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


@pytest.mark.parametrize("step", ["{Greet: PH1, Wave: PH2}", "{Greet: [PH1, PH2]}", "{Greet: }"],
                         ids=["two modules", "two devices", "no device"])
def test_a_yaml_step_that_is_not_one_module_and_its_device_stops_the_run(tmp_path, cli, step):
    (tmp_path / "modules.csv").write_text("module_name,module_step,param_1\nGreet,Sleep,0\n")
    (tmp_path / "config.yaml").write_text(DEVICES)
    (tmp_path / "test_cases.yaml").write_text(f"Test Cases:\n  - Ride:\n      - {step}\n")
    result = cli("dry_run", str(tmp_path))
    assert (result.returncode != 0, "is not a module name or one 'module: device' pair" in _shown(result)) == (True, True)
