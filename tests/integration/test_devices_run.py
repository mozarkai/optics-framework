"""A test case whose steps name their devices: the steps are read, run and reported."""
import json
import pathlib
import re
from xml.etree import ElementTree

import pytest

from optics_framework.helper.execute import run_project

pytestmark = pytest.mark.black_box

BROWSER = "    driver_sources:\n      - playwright: {enabled: true, capabilities: {headless: true}}\n"
SOURCES = "elements_sources:\n  - playwright_find_element: {enabled: true}\n"
RUNNERS = pytest.mark.parametrize("runner", ["test_runner", "pytest"])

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


@pytest.mark.parametrize(("runner", "config", "kinds"), [
    pytest.param("test_runner", SEEN, ("html", "jpg"), id="screenshot and page source-test_runner"),
    pytest.param("pytest", SEEN, ("html", "jpg"), id="screenshot and page source-pytest"),
    pytest.param("test_runner", NO_SCREENSHOT, ("html",), id="no source takes a screenshot-test_runner"),
])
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


@RUNNERS
def test_the_locator_health_summary_names_the_device_whose_value_missed(tmp_path, chromium, runner):
    browser = BROWSER.replace("headless: true", "headless: true, element_timeout_ms: 1000")
    devices = "".join(f"  {device}:\n{browser}    values: {{box: {box}}}\n" for device, box in [("PH1", "email"), ("PH2", "stale-box")])
    (tmp_path / "config.yaml").write_text(SOURCES + "file_log: true\ndevices:\n" + devices)
    (tmp_path / "modules.csv").write_text(
        f"module_name,module_step,param_1,param_2\nOpen Store,Launch App,{STORE}\n"
        "Type,Enter Text,${email_box},rider@example.com\nLeave,Close And Terminate App\n")
    # ${box} is each device's own: the first value of ${email_box} is right on PH1 and stale on PH2.
    (tmp_path / "elements.csv").write_text("Element_Name,Element_ID,Element_ID_2\nemail_box,#${box},Email\n")
    (tmp_path / "test_cases.csv").write_text("test_case,test_step,device\n" + "".join(
        f"{case},{module},{device}\n" for case, module in [("Suite Setup", "Open Store"), ("Type", "Type"), ("Suite Teardown", "Leave")]
        for device in ("PH1", "PH2")))

    assert run_project(str(tmp_path), runner=runner, use_printer=False) is True

    log = (tmp_path / "execution_output" / "execution_logs.log").read_text(encoding="utf-8")
    [line] = [line.split("Locator health: ")[1] for line in log.splitlines() if "Locator health: " in line]
    assert line.startswith("${email_box} on PH2 passed on 'Email' in 1 of 1 step; '#${box}' missed every time")
    assert line.endswith("Put 'Email' first, or fix '#${box}'.")
