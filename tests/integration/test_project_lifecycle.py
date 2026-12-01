"""The path of a new user: init a template, dry run, execute, generate code and run it."""

import pathlib
import subprocess  # nosec B404
import sys
import xml.etree.ElementTree as ET  # nosec B405

import pytest

pytest.importorskip("playwright.async_api")

pytestmark = pytest.mark.black_box

STORE_URL = (pathlib.Path(__file__).parent / "web_fixture" / "index.html").as_uri()

MODULES = f"""\
module_name,module_step,param_1,param_2
Open Store,Launch App,{STORE_URL}
Sign In,Enter Text,${{email_field}},ava@example.com
Sign In,Enter Text,${{password_field}},secret
Sign In,Press Element,${{sign_in}}
Check Welcome,Assert Presence,${{welcome}}
Check Missing,Assert Presence,${{nothing_here}}
Close Store,Close And Terminate App
"""

ELEMENTS = """\
Element_Name,Element_ID,Element_ID_2
email_field,Email,
password_field,"[data-testid=""password""]",
sign_in,#stale-sign-in-id,Sign in
welcome,#welcome,
nothing_here,text=Not on this page,
"""

TEST_CASES = """\
test_case,test_step
Store Suite Setup,Open Store
Sign In As Ava,Sign In
Welcome Is Shown,Check Welcome
Missing Text Is Not Shown,Check Missing
Store Suite Teardown,Close Store
"""

@pytest.fixture
def project(tmp_path, cli):
    assert cli("init", "store", "--template", "browser", "--path", str(tmp_path)).returncode == 0
    root = tmp_path / "store"
    config = (root / "config.yaml").read_text()
    assert "headless: false" in config
    (root / "config.yaml").write_text(
        config.replace("headless: false", "headless: true\n        element_timeout_ms: 2000")
    )
    (root / "modules" / "modules.csv").write_text(MODULES)
    (root / "test_data" / "elements.csv").write_text(ELEMENTS)
    (root / "test_cases" / "test_cases.csv").write_text(TEST_CASES)
    return root


def _outcomes(root: pathlib.Path) -> dict[str, str]:
    suite = ET.parse(root / "execution_output" / "junit_output.xml").getroot().find("testsuite")  # nosec B314
    assert suite is not None
    return {
        case.get("name"): "failed" if case.find("failure") is not None or case.find("error") is not None else "passed"
        for case in suite.findall("testcase")
    }


def _generated_pytest(root: pathlib.Path) -> dict[str, str]:
    run = subprocess.run(  # nosec B603
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-rA", "test_generated.py"],
        cwd=root / "generated" / "Tests", capture_output=True, text=True, timeout=180,
    )
    return {
        line.split()[1].split("::")[1]: line.split()[0].lower()
        for line in run.stdout.splitlines() if line.startswith(("PASSED ", "FAILED "))
    }


def test_a_template_project_runs_and_its_generated_code_agrees(project, cli):
    assert cli("dry_run", str(project)).returncode == 0

    executed = cli("execute", str(project), "--output", "plain")
    assert executed.returncode == 1
    assert "E0201" in executed.stdout
    assert _outcomes(project) == {
        "Store Suite Setup": "passed",
        "Sign In As Ava": "passed",
        "Welcome Is Shown": "passed",
        "Missing Text Is Not Shown": "failed",
        "Store Suite Teardown": "passed",
    }

    generated = cli("generate", str(project))
    assert generated.returncode == 0
    assert _generated_pytest(project) == {
        "test_store_suite_setup": "passed",
        "test_sign_in_as_ava": "passed",
        "test_welcome_is_shown": "passed",
        "test_missing_text_is_not_shown": "failed",
        "test_store_suite_teardown": "passed",
    }


def test_generated_robot_suite_calls_the_keywords_of_the_project(project, cli):
    assert cli("generate", str(project), "--framework", "robot", "--output", "store.robot").returncode == 0
    robot = (project / "generated" / "Tests" / "store.robot").read_text()
    for expected in ("Library    optics_framework.optics.Optics", "Launch App    " + STORE_URL,
                     "Enter Text", "Press Element", "Assert Presence", "Close And Terminate App"):
        assert expected in robot
    for case in ("Sign In As Ava", "Welcome Is Shown", "Missing Text Is Not Shown"):
        assert case in robot
