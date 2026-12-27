"""``save_trajectory: true`` makes ``optics execute`` write the run as an ATIF trajectory."""
import contextlib
import functools
import json
import pathlib

import pytest

from optics_framework.api.action_keyword import ActionKeyword
from optics_framework.common.error import OpticsError
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.optics_builder import OpticsBuilder
from optics_framework.helper.execute import dryrun_main, run_project
from tests.atif import atif_problems
from tests.units.fakes import ScriptedModel

pytestmark = pytest.mark.black_box

STORE = (pathlib.Path(__file__).parent / "web_fixture" / "index.html").as_uri()
BROWSER = "driver_sources: [{playwright: {enabled: true, capabilities: {headless: true}}}]\n"
CONFIG = (
    BROWSER + "elements_sources:\n  - playwright_find_element: {enabled: true}\n"
    "  - playwright_page_source: {enabled: true}\n  - playwright_screenshot: {enabled: true}\n"
    "ai_self_heal: true\nsave_trajectory: true\nelement_timeout_ms: 1000\n"
)
SIGN_IN = [
    ("Launch App", STORE), ("Enter Text", "#email", "asha@example.com"), ("Enter Text", "#password", "${password}"),
    ("Enter Text", "#password", "typed pw 42"), ("Enter Text", "#email", "@:marked one"), ("Press Element", "Log me in"),
]
HEAL = {"action": "keyword", "keyword": "press_element", "params": ["Sign in"], "completed": True, "reason": "Sign in submits the form"}
HIDE = "document.getElementById('password').hidden = true"
SECRETS = ("hunter2-pass", "typed pw 42", "marked one")


def _project(folder, steps, config=CONFIG, cases="test_case,test_step\nSign in,Steps\n"):
    (folder / "config.yaml").write_text(config)
    (folder / "elements.csv").write_text("Element_Name,Element_ID\npassword,hunter2-pass\n")
    (folder / "modules.csv").write_text("module_name,module_step,param_1,param_2\n" + "".join(
        ",".join(["Steps", *step, *[""] * (3 - len(step))]) + "\n" for step in steps))
    (folder / "test_cases.csv").write_text(cases)
    return str(folder)


@pytest.fixture
def model(monkeypatch):
    scripted = ScriptedModel(HEAL)
    monkeypatch.setattr(OpticsBuilder, "get_llm", lambda _self: InstanceFallback([scripted]))
    return scripted


@pytest.mark.parametrize("runner", ["test_runner", "pytest"])
def test_a_healed_run_is_written_step_by_step_without_its_secrets(tmp_path, chromium, model, runner):
    folder = _project(tmp_path, [*SIGN_IN, ("Assert Presence", "Nowhere to be seen", "1"), ("Press Element", "Email")])

    with contextlib.suppress(OpticsError):  # the pytest runner raises for a failed suite
        run_project(folder, runner=runner, use_printer=False)

    text = (tmp_path / "execution_output" / "trajectory.json").read_text()
    document = json.loads(text)
    assert atif_problems(document) == []
    assert document["agent"]["extra"] == {"surface": "execute"}
    asked, *ran, ended = document["steps"]
    assert asked["message"] == "Run the test case: Sign in"
    assert [(step["tool_calls"][0]["function_name"], step["observation"]["results"][0]["content"].split("\n")[0]) for step in ran] == [
        ("launch_app", "ok"), ("enter_text", "ok"), ("enter_text", "ok"), ("enter_text", "ok"), ("enter_text", "ok"),
        ("press_element", "ok"), ("assert_presence", "FAIL")]
    assert ended["observation"]["results"][0]["content"].startswith("FAIL: ")
    assert ran[1]["tool_calls"][0]["arguments"] == {"params": ["#email", "asha@example.com"]}
    assert '"Sign in"' in ran[0]["observation"]["results"][0]["content"]
    heal, = document["subagent_trajectories"]
    assert heal["steps"][1]["reasoning_content"] == "Sign in submits the form"
    assert ran[5]["observation"]["results"][0]["subagent_trajectory_ref"] == [{"trajectory_id": heal["trajectory_id"]}]
    assert [secret for secret in SECRETS if secret in text] == []


def test_each_step_of_a_run_on_two_devices_shows_its_own_screen_and_one_that_never_ran_shows_no_value(tmp_path, chromium):
    devices = "devices:\n" + "".join(f"  {name}:\n    {BROWSER}" for name in ("buyer", "seller"))
    config = devices + CONFIG.removeprefix(BROWSER).replace("ai_self_heal: true\n", "")
    folder = _project(tmp_path, [("Launch App", STORE)], config, "test_case,test_step,device\nShop,Steps,buyer\nShop,Type,seller\nShop,Lost,buyer\n")
    with (tmp_path / "modules.csv").open("a") as modules:
        modules.write(f"Type,Launch App,{STORE},\nType,Enter Text,#email,asha@example.com\nLost,Enter Text,${{gone}},typed pw 42\n")

    run_project(folder, use_printer=False)

    text = (tmp_path / "execution_output" / "trajectory.json").read_text()
    document = json.loads(text)
    buyer, seller, typed, lost = document["steps"][1:-1]
    assert atif_problems(document) == []
    assert [step["message"].split(" (")[0] for step in (buyer, seller, typed, lost)] == [
        "buyer: Launch App", "seller: Launch App", "seller: Enter Text", "buyer: Enter Text"]
    assert '= "asha@example.com"' in typed["observation"]["results"][0]["content"]
    assert "tool_calls" not in lost
    assert lost["observation"]["results"][0]["content"].startswith("FAIL")
    assert "typed pw 42" not in text


@pytest.mark.parametrize(("steps", "shown"), [
    ([("Run Loop", "Login", "${value}", "zq9 in a loop")], [["run_loop", "press_element", "enter_text"]]),
    ([("Enter Text", "#password", "zq9 refused", "text=twice")], [[]]),
    ([("Close And Terminate App",), ("Enter Text", "#email", "zq9 echoed")], [["close_and_terminate_app"], ["enter_text"]]),
    ([("Close And Terminate App",), ("Enter Text", "#email", "zq9")], [["close_and_terminate_app"], ["enter_text"]]),
    ([("Run Loop", "Login", "${value}", "zq9")], [["run_loop", "press_element", "enter_text"]]),
    ([("Enter Text", "#email", "zq9 closes")], [["enter_text"]]),
    ([("Press Element", "${fields}"), ("Enter Text Using Keyboard", "zq9 focused")], [["press_element"], ["enter_text_using_keyboard"]]),
    ([("Press Element", "#password"), ("Enter Text Using Keyboard", "zq9 focused")], [["press_element"], ["enter_text_using_keyboard"]]),
    ([("Enter Text", "Obsolete field", "zq9 healed")], [["enter_text"]]),
    ([("Enter Text", "#email", "zq9 raw ${missing}")], [[]]),
    ([("Press Element", "Obsolete button", "zq9 chosen")], [["press_element"]]),
    ([("Press Element", "Obsolete button", "zq9")], [["press_element"]]),
    ([("Enter Text", "Obsolete field", "zq9")], [["enter_text"]]),
    ([("Run Loop", "Outer", "1")], [["run_loop", "run_loop", "press_element", "enter_text"]]),
    ([("Execute Script", HIDE), ("Enter Text", "Obsolete field", "zq9")], [["execute_script"], ["enter_text"]]),
    ([("Run Loop", "Refused", "1")], [["run_loop"]]),
    ([("Run Loop", "Login", "${value}", r'"[""\u007aq9 \uD83D\uDE00""]"')], [["run_loop", "press_element", "enter_text"]]),
    ([("Execute Module", "Escaped")], [["execute_module", "run_loop", "press_element", "enter_text"]]),
    ([("Run Loop", "Twice", "${value}", r'"[""\u007aq9""]"')], [["run_loop"]]),
    ([("Run Loop", "Refused half", "${value}", "zq9")], [["run_loop"]]),
], ids=["typed by a step of a loop", "refused before the keyword ran", "named by the error of a step with no screen",
        "as short as a pin", "as short as a pin in a loop",
        "the step closed the app", "typed into the first of two fallback fields", "typed into the only field", "self-heal typed it into another field",
        "named by the error of a step that never ran", "self-heal chose it itself", "self-heal chose one as short as a pin",
        "self-heal typed one as short as a pin into another field", "typed by a loop inside a loop",
        "self-heal typed it into a field that no screen shows", "named by the error of a step in a loop that never ran",
        "written with an escape in the list of a loop", "written with an escape in a loop that a module runs",
        "written with an escape for a step that never ran", "held by a variable of a step that never ran"])
def test_a_typed_value_stays_out_of_the_trajectory_when(tmp_path, chromium, model, monkeypatch, steps, shown):
    keyword, *_, value = steps[-1]
    healed_by = ["#password", "<value>"]
    if keyword == "Press Element":
        # the step types nothing, so the value is the model's own, and the field shows it
        steps, healed_by = [steps[-1][:2]], ["#email", value]
    model.replies = [{**HEAL, "keyword": "enter_text", "params": healed_by}]
    folder = _project(tmp_path, [])
    (tmp_path / "elements.csv").write_text("Element_Name,Element_ID,Element_ID_2\nfields,#password,#email\n")
    with (tmp_path / "modules.csv").open("w") as modules:
        modules.write("module_name,module_step,param_1,param_2,param_3\nLogin,Press Element,#email,,\nLogin,Enter Text,#password,${value},\n")
        modules.write("Outer,Run Loop,Login,${value},zq9 deep\nRefused,Enter Text,#email,zq9 raw ${missing},\n")
        modules.write('Escaped,Run Loop,Login,${value},"[""\\u007aq9""]"\nTwice,Enter Text,#email,${value},text=twice\n')
        modules.write("Refused half,Enter Text,#email,${value} ${missing},\n")
        modules.write(f"Steps,Launch App,{STORE},,\n")
        modules.writelines(",".join(["Steps", *step, *[""] * (4 - len(step))]) + "\n" for step in steps)
    typed = ActionKeyword.enter_text

    @functools.wraps(typed)
    def enter_text(self, element, text, *args, **kwargs):
        hidden = self.driver.execute_script("return document.getElementById('password').hidden")
        try:
            # a form that opens for the typing only
            self.driver.execute_script(HIDE.replace("true", "false"))
            typed(self, element, text, *args, **kwargs)
            if hidden:
                self.driver.execute_script(HIDE)
            if text == "zq9 closes":
                self.driver.terminate()
        except OpticsError as error:
            raise OpticsError(error.code, f"The field does not hold {text!r}") from error

    monkeypatch.setattr(ActionKeyword, "enter_text", enter_text)

    run_project(folder, use_printer=False)

    text = (tmp_path / "execution_output" / "trajectory.json").read_text()
    document = json.loads(text)
    assert atif_problems(document) == []
    assert [[call["function_name"] for call in step.get("tool_calls", [])] for step in document["steps"][2:-1]] == shown
    assert "zq9" not in text
    assert "u007aq9" not in text
    assert ("${missing}" in text) == ("${missing}" in value or any(part.startswith("Refused") for part in steps[-1]))
    if keyword == "Enter Text Using Keyboard":
        # an unreadable screen would mask the value too, whatever field had the focus
        screen = document["steps"][-2]["observation"]["results"][0]["content"]
        assert ('input "Email"' in screen, 'input "Password"' in screen) == (True, True)


@pytest.mark.parametrize("steps", [
    [("Enter Text", "#email", "asha@example.com")],
    [("Press Element", "#email"), ("Enter Text Using Keyboard", "asha@example.com")],
], ids=["into a field", "into the field in focus"])
def test_a_value_typed_into_an_ordinary_field_stays_readable(tmp_path, chromium, steps):
    folder = _project(tmp_path, [SIGN_IN[0], *steps])

    assert run_project(folder, use_printer=False) is True

    typed = json.loads((tmp_path / "execution_output" / "trajectory.json").read_text())["steps"][-2]
    assert typed["tool_calls"][0]["arguments"]["params"][-1] == "asha@example.com"
    assert '= "asha@example.com"' in typed["observation"]["results"][0]["content"]


def test_a_stored_screenshot_is_left_out_also_where_an_error_quotes_it_and_a_relative_output_folder_is_kept(tmp_path, chromium, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = CONFIG.replace("ai_self_heal: true\n", "") + "execution_output_path: out\nsave_captures: false\n"
    folder = _project(tmp_path, [SIGN_IN[0], ("Capture Screenshot", "store_as=${shot}"), ("Run Loop", "Show", "1")], config)
    with (tmp_path / "modules.csv").open("a") as modules:
        modules.write("Show,Press Element,${shot}\n")

    run_project(folder, use_printer=False)

    written, = tmp_path.rglob("trajectory.json")
    assert written == tmp_path / "out" / "trajectory.json"
    text = written.read_text()
    assert ("stored shot: <screenshot left out>" in text, "Looked for '<screenshot left out>'" in text) == (True, True)
    assert "iVBORw0KGgo" not in text


@pytest.mark.parametrize(("run", "config"), [
    (dryrun_main, CONFIG),
    (run_project, CONFIG.replace("save_trajectory: true\n", "")),
], ids=["a dry run", "a project that does not ask"])
def test_no_trajectory_is_written_for(tmp_path, chromium, run, config):
    folder = _project(tmp_path, SIGN_IN[:1], config.replace("ai_self_heal: true\n", ""))

    run(folder, use_printer=False)

    assert list(tmp_path.rglob("trajectory.json")) == []
