"""``optics generate`` on a project with a devices block: the generated file is run, on two browsers."""
import importlib.util
import os
import pathlib
import re
import subprocess
import sys

import pytest

from optics_framework.helper.execute import run_project

pytestmark = pytest.mark.black_box

STORE = (pathlib.Path(__file__).parent / "web_fixture" / "index.html").as_uri()
BROWSER = "    driver_sources:\n      - playwright: {enabled: true, capabilities: {headless: true}}\n"
# The popup rule makes the generated file give the SDK every module and element of the project.
CONFIG = ("elements_sources:\n  - playwright_find_element: {enabled: true}\n"
          "popup_rules:\n  - {name: Rate Us, detect: {text_contains: [rate us]}, action: {type: module, target: Guest Is In}}\n"
          "devices:\n  PH1:\n" + BROWSER + "    values: {user: rider@example.com}\n  PH2:\n" + BROWSER)
# `user` is PH1's own value and, for a device that holds none, an element of the project.
ELEMENTS = "Element_Name,Element_ID\nEmail,#email\nPassword,#password\nGreeting,#welcome p\nuser,shared@example.com\n"
MODULES = f"""module_name,module_step,param_1,param_2
Sign In,Launch App,{STORE}
Sign In,Enter Text,${{Email}},${{user}}
Sign In,Enter Text,${{Password}},secret
Sign In,Press Element,Sign in
Rider Is In,Assert Presence,"Welcome, rider@example.com"
Rider Is In,Get Text,${{Email}},store_as=first_user
Guest Is In,Assert Presence,"Welcome, shared@example.com"
Sign In As The First User,Launch App,{STORE}
Sign In As The First User,Enter Text,${{Email}},${{first_user}}
Sign In As The First User,Enter Text,${{Password}},secret
Sign In As The First User,Press Element,Sign in
Sign In As The First User,Assert Presence,"Welcome, rider@example.com"
"""
STEPS = [("Sign In", "PH1"), ("Rider Is In", "PH1"), ("Sign In", "PH2"), ("Guest Is In", "PH2"), ("Sign In As The First User", "PH2")]
RUN = {"pytest": ["pytest", "-q", "-p", "no:cacheprovider", "--no-cov"], "robot": ["robot", "--output", "NONE", "--log", "NONE", "--report", "NONE"]}


CASES = {
    "csv": ("test_cases.csv", "test_case,test_step,device\n" + "".join(f"Ride,{step},{device}\n" for step, device in STEPS)),
    "yaml": ("test_cases.yaml", "Test Cases:\n  - Ride:\n" + "".join(f"      - {step}: {device}\n" for step, device in STEPS)),
}


# The same rule on PH2 alone: a device's own rules need the modules too.
DEVICE_RULE_CONFIG = (
    "elements_sources:\n  - playwright_find_element: {enabled: true}\n"
    "devices:\n  PH1:\n" + BROWSER + "    values: {user: rider@example.com}\n  PH2:\n" + BROWSER
    + "    popup_rules:\n      - {name: Rate Us, detect: {text_contains: [rate us]}, action: {type: module, target: Guest Is In}}\n")
SESSION_LINE = {"pytest": "SESSION_DATA = ", "robot": "${OPTICS_SESSION_JSON}="}


def _project(folder, elements=ELEMENTS, cases="csv", config=CONFIG):
    for name, text in [("config.yaml", config), ("elements.csv", elements), ("modules.csv", MODULES), CASES[cases]]:
        (folder / name).write_text(text)


@pytest.mark.parametrize("config", [CONFIG, DEVICE_RULE_CONFIG], ids=["project rule", "device rule"])
@pytest.mark.parametrize(("framework", "cases"), [("pytest", "csv"), ("robot", "yaml")])
def test_the_generated_file_runs_each_module_on_the_device_of_its_step(tmp_path, cli, framework, cases, chromium, config):
    if importlib.util.find_spec(framework) is None:
        pytest.skip(f"{framework} is not installed")
    folder = tmp_path / "ride"
    folder.mkdir()
    _project(folder, cases=cases, config=config)
    made = cli("generate", str(folder), "--framework", framework)
    written = next((folder / "generated" / "Tests").glob("test_*.*"))
    ran = subprocess.run([sys.executable, "-m", *RUN[framework], written.name], cwd=written.parent, capture_output=True, text=True,
                         env={**os.environ, "OPTICS_NO_UPDATE_CHECK": "1"}, timeout=300)
    assert (run_project(str(folder), use_printer=False), made.returncode, ran.returncode) == (True, 0, 0), ran.stdout[-3000:] + ran.stderr[-3000:]
    session = next(line for line in written.read_text().splitlines() if line.startswith(SESSION_LINE[framework]))
    assert "Guest Is In" in session  # the module a popup rule runs reaches the SDK


def test_the_two_browser_sample_is_a_project_that_a_dry_run_and_generate_accept(tmp_path, cli):
    made = cli("init", "demo", "--path", str(tmp_path), "--template", "two_browsers")
    checked = cli("dry_run", str(tmp_path / "demo"), "--output", "plain")
    written = [cli("generate", str(tmp_path / "demo"), "--framework", framework).returncode for framework in ("pytest", "robot")]
    assert (made.returncode, checked.returncode, re.findall(r'PASS +module "[^"]+" on (\w+)', checked.stdout), written) == (
        0, 0, ["first", "second", "first", "second"], [0, 0])
