"""The path of a new user: init a template, dry run, execute, generate code and run it."""

import pathlib
import subprocess  # nosec B404
import sys
import xml.etree.ElementTree as ET  # nosec B405

import pytest

pytestmark = [pytest.mark.black_box, pytest.mark.usefixtures("chromium")]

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

PASSING_CASES = """\
test_case,test_step
Store Suite Setup,Open Store
Sign In As Ava,Sign In
Welcome Is Shown,Check Welcome
Store Suite Teardown,Close Store
"""

FAILING_CASES = PASSING_CASES.replace(
    "Store Suite Teardown", "Missing Text Is Not Shown,Check Missing\nStore Suite Teardown"
)

PASSING = {
    "Store Suite Setup": "passed",
    "Sign In As Ava": "passed",
    "Welcome Is Shown": "passed",
    "Store Suite Teardown": "passed",
}
FAILING = {**PASSING, "Missing Text Is Not Shown": "failed"}

SCENARIOS = pytest.mark.parametrize(
    "test_cases, exit_code, outcomes",
    [(PASSING_CASES, 0, PASSING), (FAILING_CASES, 1, FAILING)],
    ids=["passing", "one-missing-element"],
)


@pytest.fixture
def project(tmp_path, cli, test_cases):
    assert cli("init", "store", "--template", "browser", "--path", str(tmp_path)).returncode == 0
    root = tmp_path / "store"
    config = (root / "config.yaml").read_text()
    assert "headless: false" in config
    (root / "config.yaml").write_text(
        config.replace("headless: false", "headless: true\n        element_timeout_ms: 2000")
    )
    (root / "modules" / "modules.csv").write_text(MODULES)
    (root / "test_data" / "elements.csv").write_text(ELEMENTS)
    (root / "test_cases" / "test_cases.csv").write_text(test_cases)
    return root


def _kind(case: ET.Element) -> str:
    for kind in ("failure", "error", "skipped"):
        if case.find(kind) is not None:
            return "failed" if kind == "failure" else kind
    return "passed"


def _outcomes(report: pathlib.Path) -> dict[str, str]:
    suite = ET.parse(report).getroot().find("testsuite")  # nosec B314
    assert suite is not None
    return {case.get("name"): _kind(case) for case in suite.findall("testcase")}


def _generated_pytest(root: pathlib.Path) -> dict[str, str]:
    report = root / "generated" / "pytest_report.xml"
    subprocess.run(  # nosec B603
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--junitxml={report}", "test_generated.py"],
        cwd=root / "generated" / "Tests", capture_output=True, text=True, timeout=180,
    )
    suite = ET.parse(report).getroot().find("testsuite")  # nosec B314
    assert suite is not None
    entries = [(case.get("name"), _kind(case)) for case in suite.findall("testcase")]
    assert len(entries) == len({name for name, _ in entries}), f"a test reported twice: {entries}"
    return dict(entries)


@SCENARIOS
def test_a_template_project_runs_and_its_generated_code_agrees(project, cli, exit_code, outcomes):
    assert cli("dry_run", str(project)).returncode == 0

    executed = cli("execute", str(project), "--output", "plain")
    assert executed.returncode == exit_code
    assert ("E0201" in executed.stdout) == (exit_code == 1)
    assert _outcomes(project / "execution_output" / "junit_output.xml") == outcomes

    assert cli("generate", str(project)).returncode == 0
    generated = _generated_pytest(project)
    assert generated == {f"test_{name.lower().replace(' ', '_')}": kind for name, kind in outcomes.items()}


@pytest.mark.parametrize("test_cases", [FAILING_CASES], ids=["any-project"])
def test_generated_robot_suite_calls_the_keywords_of_the_project(project, cli):
    assert cli("generate", str(project), "--framework", "robot", "--output", "store.robot").returncode == 0
    robot = (project / "generated" / "Tests" / "store.robot").read_text()
    for expected in ("Library    optics_framework.optics.Optics", "Launch App    " + STORE_URL,
                     "Enter Text", "Press Element", "Assert Presence", "Close And Terminate App"):
        assert expected in robot
    for case in ("Sign In As Ava", "Welcome Is Shown", "Missing Text Is Not Shown"):
        assert case in robot
