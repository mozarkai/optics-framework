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


PHONE = ("    driver_sources:\n      - appium: {{enabled: true, url: 'http://appium.test:4723', capabilities:"
         " {{platformName: Android, udid: {}, appPackage: com.example.ride, appActivity: .Main}}}}\n")
MORE_RULE = {"name": "More", "check": "before_every_step", "detect": {"text_contains": ["***"]},
             "action": {"type": "tap", "target": "Next page"}}
NOTICE_RULE = ("    popup_rules:\n      - {name: Notice, detect: {text_contains: [NOTICE]},"
               " action: {type: tap, target: OK}}\n")
SCREEN = ('<hierarchy><android.widget.FrameLayout package="com.example.ride" bounds="[0,0][1000,2000]">'
          '<android.widget.TextView resource-id="com.example.ride:id/code" text="4711" bounds="[100,100][900,200]"/>'
          '{}</android.widget.FrameLayout></hierarchy>')
PAGED = SCREEN.format('<android.widget.TextView text="***" bounds="[100,300][500,400]"/>'
                      '<android.widget.Button text="Next page" bounds="[600,300][900,400]"/>')
BANNER = SCREEN.format('<android.widget.TextView text="*** WELCOME TO CICS ***" bounds="[100,300][900,400]"/>')


def test_a_device_with_popup_rules_of_its_own_is_left_alone_by_the_top_level_rules(tmp_path, servers, monkeypatch):
    """A TSO paging rule must not fire on a CICS banner: PH2's own rules replace the top-level ones."""
    monkeypatch.setenv("OPTICS_SKIP_PREFLIGHT", "1")
    (tmp_path / "config.yaml").write_text(
        "elements_sources:\n  - appium_find_element: {enabled: true}\n  - appium_page_source: {enabled: true}\n"
        f"devices:\n  PH1:\n{PHONE.format('PH1')}  PH2:\n{PHONE.format('PH2')}{NOTICE_RULE}")
    (tmp_path / "popup_rules.json").write_text(json.dumps([MORE_RULE]))
    (tmp_path / "modules.csv").write_text("module_name,module_step,param_1\nRead Code,Get Text,id:code\n")
    (tmp_path / "test_cases.csv").write_text("test_case,test_step,device\nRead,Read Code,PH1\nRead,Read Code,PH2\n")
    servers["PH1"].page, servers["PH2"].page = PAGED, BANNER
    servers["PH1"].answers["tap"] = lambda _positions: setattr(servers["PH1"], "page", SCREEN.format(""))
    passed = run_project(str(tmp_path), use_printer=False)
    assert (passed, servers["PH1"].commands("tap"), servers["PH2"].commands("tap")) == (True, [("tap", [(750, 350)])], [])
