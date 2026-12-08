import asyncio
import xml.etree.ElementTree as ET  # nosec B405

import pytest

from optics_framework.api.action_keyword import ActionKeyword
from optics_framework.api.verifier import Verifier
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.optics_builder import OpticsBuilder
from optics_framework.common.runner.event_stream import OutputMode
from optics_framework.helper.execute import DryRunRunner, ExecuteRunner, RunnerArgs

CONFIG = """\
driver_sources:
  - appium:
      enabled: true
      url: "http://127.0.0.1:9/wd/hub"
      capabilities: {platformName: Android}
elements_sources:
  - appium_find_element: {enabled: true}
file_log: true
log_level: DEBUG
"""
ELEMENTS = {"price_label": "#price", "title_label": "#title"}
SCREEN = {"#price": "$ 29.99", "#title": "Backpack", "#user": "bob@example.com", "(//row)[1]": "first", "(//row)[2]": "second"}


class Device:
    """Stands in for ActionKeyword and Verifier: answers from SCREEN and records what it was asked."""

    _pop_last_heal_info = ActionKeyword._pop_last_heal_info

    def __init__(self):
        self.calls = []
        self.heals = {}
        self._last_heal_info = None

    def get_text(self, element, index="0"):
        self.calls.append(("get_text", element))
        if element not in SCREEN:
            raise OpticsError(Code.E0201, message=f"No element {element}")
        internal_logger.info(f"Text of element: {SCREEN[element]}")
        return SCREEN[element]

    def press_element(self, element, repeat="1", offset_x="0", offset_y="0", event_name=None):
        self.calls.append(("press_element", element))
        self._last_heal_info = self.heals.get(element)

    def enter_text(self, element, text, event_name=None):
        self.calls.append(("enter_text", element, text))
        internal_logger.info(f"Entering text '{text}' into element '{element}'")

    def sleep(self, duration):
        self.calls.append(("sleep", duration))

    def get_page_source(self):
        nodes = "".join(f'<node text="{text}"/>' for text in SCREEN.values())
        return f"<hierarchy>{nodes}</hierarchy>", "20260101000000"

    @staticmethod
    def _assert_step(keyword, element, look):
        return look()

    def validate_element(self, element, timeout="10", rule="all", event_name=None):
        self.calls.append(("validate_element", element))
        if element not in SCREEN.values() and element not in SCREEN:
            raise OpticsError(Code.E0201, message=f"Not on screen: {element}")


@pytest.fixture
def device(monkeypatch):
    fake = Device()
    monkeypatch.setattr(OpticsBuilder, "build", lambda self, cls: fake if cls in (ActionKeyword, Verifier) else object())
    return fake


@pytest.fixture
def run(tmp_path, device):
    def run(modules, tests, elements=ELEMENTS, dry=False, runner="test_runner", output=None):
        (tmp_path / "config.yaml").write_text(CONFIG, encoding="utf-8")
        (tmp_path / "elements.csv").write_text(
            "Element_Name,Element_ID\n" + "".join(f"{k},{v}\n" for k, v in elements.items()), encoding="utf-8")
        width = max(len(step) for steps in modules.values() for step in steps) - 1
        rows = [",".join(["module_name", "module_step"] + [f"param_{i}" for i in range(1, width + 1)])]
        for name, steps in modules.items():
            for keyword, *params in steps:
                cells = [name, keyword, *[f'"{p}"' if "," in p or '"' in p else p for p in
                                          (q.replace('"', '""') for q in params)]]
                rows.append(",".join(cells + [""] * (width - len(params))))
        (tmp_path / "modules.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
        (tmp_path / "test_cases.csv").write_text(
            "test_case,test_step\n" + "".join(f"{tc},{m}\n" for tc, mods in tests.items() for m in mods),
            encoding="utf-8")
        runner_cls = DryRunRunner if dry else ExecuteRunner
        args = RunnerArgs(folder_path=str(tmp_path), runner=runner, use_printer=False, output=output)
        return asyncio.run(runner_cls(args).execute())
    return run


def _reasons(results, test_case):
    return [k.reason for m in results[test_case].modules for k in m.keywords if k.status == "FAIL"]


def _logs(tmp_path):
    return "".join(p.read_text() for p in (tmp_path / "execution_output").glob("*.log"))


def test_the_pytest_runner_keeps_a_value_across_test_cases_too(run, device):
    run({"Store": [("Get Text", "${price_label}", "store_as=price")],
         "Use": [("Press Element", "${price}")]},
        {"TC1": ["Store"], "TC2": ["Use"]}, runner="pytest")

    assert device.calls[-1] == ("press_element", "$ 29.99")


def test_run_loop_hands_each_index_into_the_body_locator(run, device):
    results = run({"Body": [("Get Text", "(//row)[${i}]", "store_as=row")],
                   "Loop": [("Run Loop", "Body", "${i}", "1|2"), ("Press Element", "${row}")]},
                  {"TC": ["Loop"]})

    assert results["TC"].status == "PASS"
    assert [c for c in device.calls if c[0] == "get_text"] == [("get_text", "(//row)[1]"), ("get_text", "(//row)[2]")]
    assert device.calls[-1] == ("press_element", "second")


def test_evaluate_and_condition_substitute_a_stored_value_themselves(run, device):
    results = run({"Hit": [("Press Element", "#hit")],
                   "M": [("Get Text", "${price_label}", "store_as=price"),
                         ("Evaluate", "${matches}", '"${price}" == "$ 29.99"'),
                         ("Condition", "${matches} == 'True'", "Hit")]},
                  {"TC": ["M"]})

    assert results["TC"].status == "PASS"
    assert ("press_element", "#hit") in device.calls


def test_a_secret_read_from_the_screen_is_masked_in_every_log_line(run, device, tmp_path):
    run({"M": [("Get Text", "#user", "store_as=user_api_key"),
               ("Press Element", '//field[@text="${user_api_key}"]')]}, {"TC": ["M"]})

    assert ("press_element", '//field[@text="bob@example.com"]') in device.calls
    assert "bob@example.com" not in _logs(tmp_path)
    assert "Text of element: ****" in _logs(tmp_path)


@pytest.mark.parametrize("name", ["password1", "login_otp2", "OTPCode", "myAPIToken"])
def test_a_secret_name_with_digits_or_an_acronym_is_masked(run, tmp_path, name):
    run({"M": [("Get Text", "#user", f"store_as={name}")]}, {"TC": ["M"]})

    assert "bob@example.com" not in _logs(tmp_path)


def test_an_elements_file_value_is_not_masked_whatever_its_name(run, tmp_path):
    run({"M": [("Get Text", "${pin_tab}"), ("Sleep", "${otp_length}")]}, {"TC": ["M"]},
        elements={"pin_tab": "#title", "otp_length": "6"})

    assert "Text of element: Backpack" in _logs(tmp_path)
    assert "****" not in _logs(tmp_path)


def test_a_dry_run_resolves_stored_names_and_catches_the_two_mistakes(run, device):
    results = run({"Good": [("Get Text", "${price_label}", "store_as=price"), ("Press Element", "(//row)[${price}]")],
                   "Typo": [("Press Element", "(//row)[${pirce}]")],
                   "NoName": [("Get Text", "${price_label}", "store_as=")]},
                  {"TC1": ["Good"], "TC2": ["Typo"], "TC3": ["NoName"]}, dry=True)

    assert results["TC1"].status == "PASS"
    assert "'${pirce}'" in _reasons(results, "TC2")[0]
    assert "store_as needs a name" in _reasons(results, "TC3")[0]
    assert device.calls == []


READ = [("Get Text", "${price_label}", "store_as=price")]


@pytest.mark.parametrize("modules, status, reason", [
    ({"Read": READ, "M": [("Execute Module", "Read"), ("Evaluate", "${old}", "${price}")]}, "PASS", None),
    ({"Read": READ, "M": [("Run Loop", "Read", "2"), ("Press Element", "${price}")]}, "PASS", None),
    ({"Read": READ, "M": [("Execute Module", "module_name=Read"), ("Press Element", "${price}")]}, "PASS", None),
    ({"Read": [("Sleep", "0")], "M": [("Evaluate", "${target}", "'Read'"), ("Execute Module", "${target}")]}, "PASS", None),
    ({"Read": READ, "Outer": [("Read",)], "M": [("Execute Module", "Outer"), ("Press Element", "${price}")]}, "PASS", None),
    ({"Self": [("Run Loop", "Self", "1")], "M": [("Execute Module", "Self")]}, "FAIL", "'Self' runs itself"),
    ({"Read": [("Get Txt", "#price")], "M": [("Execute Module", "Read")]}, "FAIL", "Get Txt"),
    ({"M": [("Execute Module", "Missing")]}, "FAIL", "Missing"),
    ({"M": [("Execute Module", "${target}")]}, "FAIL", "${target} is not defined"),
    ({"M": [("Execute Module", "${target}", "store_as=target")]}, "FAIL", "${target} is not defined"),
], ids=["execute module", "run loop", "named param", "name only the run knows", "module as a step", "runs itself", "bad step inside", "missing module",
        "name no step defines", "name only the step itself stores"])
def test_a_dry_run_walks_the_modules_execute_module_and_run_loop_run(run, device, modules, status, reason):
    results = run(modules, {"TC": ["M"]}, dry=True)

    assert results["TC"].status == status
    assert reason is None or reason in _reasons(results, "TC")[0]
    assert device.calls == []


CHOOSE = {"Choose": [("Evaluate", "${target}", "'Read'")]}
BRANCH = [("Condition", "True", "Choose"), ("Execute Module", "${target}")]


@pytest.mark.parametrize("target, modules", [
    ("Missing", {**CHOOSE, "M": BRANCH}),
    (None, {**CHOOSE, "M": BRANCH}),
    (None, {**CHOOSE, "Outer": BRANCH, "M": [("Execute Module", "Outer")]}),
    ("Read", {"M": [("Execute Module", "${target}", "store_as=target"), ("Press Element", "${price}")]}),
], ids=["a step dry run skips may change it", "only a step dry run skips defines it", "the same inside a module dry run walks",
        "the step stores over it"])
def test_a_dry_run_walks_a_module_named_by_an_elements_value_only_while_that_value_holds(run, device, target, modules):
    elements = ELEMENTS if target is None else ELEMENTS | {"target": target}
    results = run({"Read": READ, **modules}, {"TC": ["M"]}, elements=elements, dry=True)

    assert (results["TC"].status, device.calls) == ("PASS", [])


BRANCHES = {
    "Small": [("Evaluate", "${size}", "'small'")],
    "Is Signed In": [("Evaluate", "${signed}", "True")],
    "Choose": [("Evaluate", "${target}", "'Small'")],
}
MISSING = "Module 'Missing' not found in modules."


@pytest.mark.parametrize("steps, failure, warning", [
    ([("Condition",)], "No condition-target pairs provided.", None),
    ([("Condition", "Is Signed Inn", "Small")], "Cannot evaluate the condition 'Is Signed Inn': Invalid expression", None),
    ([("Condition", "${x}.real", "Small")], "Expression '_var_0.real' refused: Attribute is not allowed", None),
    ([("Condition", "Missing")], MISSING, None),
    ([("Condition", "1 == 0", "Missing", "Small")], None, MISSING),
    ([("Condition", "1 == 1", "Small", "Is Typo Inn", "Small")], None, None),
    ([("Condition", "Is Signed In", "Small")], None, None),
    ([("Condition", "!Is Signed In", "Missing", "Small")], None, MISSING),
    ([("Condition", "!Is Signed Inn", "Small")], None, None),
    ([("Condition", "1 == 1", "${basket}")], None, None),
    ([("Condition", "${basket}")], None, None),
    ([("Condition", "True", "Choose"), ("Condition", "1 == 1", "${target}")], None, None),
    ([("Condition", "True", "Choose"), ("Condition", "${target}")], None, None),
], ids=["no params", "a first condition that names no module and does not parse", "a first condition the evaluator refuses",
        "a lone target that names no module", "a missing target in a branch a run does not take", "a later condition a run never reaches",
        "a module condition",
        "a negated module condition", "a negated condition a run cannot evaluate", "an element target that names a module",
        "a lone element target that names a module", "a target only another branch defines",
        "a lone target only another branch defines"])
def test_a_dry_run_fails_a_condition_only_where_every_run_fails(run, device, capsys, tmp_path, steps, failure, warning):
    project = ({**BRANCHES, "M": steps}, {"TC": ["M"]})
    elements = ELEMENTS | {"basket": "Small", "x": "1"}
    checked = run(*project, elements=elements, dry=True, output=OutputMode.PLAIN)
    lines = capsys.readouterr().out.splitlines()
    report = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot()
    ran = run(*project, elements=elements)

    status = "PASS" if failure is None else "FAIL"
    assert (checked["TC"].status, ran["TC"].status) == (status, status)
    assert failure is None or (failure in _reasons(checked, "TC")[0] and _reasons(checked, "TC") == _reasons(ran, "TC"))
    warned = [f"{warning} A run that takes this branch fails with E0601."] if warning else []
    assert [line.split(": warning: ", 1)[1] for line in lines if ": warning: " in line] == warned
    assert [kw.text for kw in report.iter("warning")] == warned
    assert device.calls == []


@pytest.mark.parametrize("runner", ["test_runner", "pytest"])
@pytest.mark.parametrize("prefix", ["", "element="])
def test_the_report_shows_a_heal_with_steps_that_name_the_suite_elements(run, device, tmp_path, runner, prefix):
    device._last_heal_info = {"summary": "previous run", "suggested_steps": []}
    device.heals["#title"] = {
        "summary": "AI self-heal recovered 'press_element' after 2 steps",
        "suggested_steps": [{"keyword": "scroll", "params": ["down"]}, {"keyword": "press_element", "params": [prefix + "#title"]}],
    }
    run({"M": [("Get Text", "${title_label}", "store_as=title"),
               ("Press Element", prefix + "${title_label}"),
               ("Enter Text", "#search", "${title}")]}, {"TC": ["M"]}, runner=runner)

    assert device.calls[-1] == ("enter_text", "#search", "Backpack")
    report = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot()
    before, healed, after = report.findall(".//kw[@name='M']/kw")
    assert [(kw.get("name"), kw.get("status"), kw.get("healed")) for kw in (before, healed, after)] == [
        ("Get Text", "PASS", None), ("Press Element", "PASS", "true"), ("Enter Text", "PASS", None)]
    assert healed.find("heal").get("summary") == "AI self-heal recovered 'press_element' after 2 steps"
    assert [(s.get("keyword"), [a.text for a in s.iter("arg")]) for s in healed.iter("step")] == [
        ("scroll", ["down"]), ("press_element", [prefix + "${title_label}"])]


@pytest.mark.parametrize("names", [
    ("${user}", "${user}"),
    ("${user}", "user"),
    ("${user}", "${ user }"),
    ("${}", "${other}"),
    ("${ }", "${other}"),
])
def test_invalid_loop_names_leave_body_and_existing_values_untouched(run, device, tmp_path, names):
    results = run(
        {"Body": [("Press Element", "#body")],
         "Loop": [("Run Loop", "Body", names[0], "a|b", names[1], "c|d")],
         "After": [("Press Element", "${user}")]},
        {"Invalid": ["Loop"], "Next": ["After"]},
        elements={"user": "original"},
    )

    assert results["Invalid"].status == "FAIL"
    assert results["Next"].status == "PASS"
    assert device.calls == [("press_element", "original")]
    report = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot()
    step = report.find(".//kw[@name='Run Loop']")
    assert step.get("code") == Code.E0403.value
    assert "Loop variable" in step.get("message")


def test_distinct_loop_variables_reach_each_body_iteration(run, device):
    results = run(
        {"Body": [("Enter Text", "#field", "${user}:${role}")],
         "Loop": [("Run Loop", "Body", "${user}", "a|b", "${role}", "c|d")]},
        {"TC": ["Loop"]},
    )

    assert results["TC"].status == "PASS"
    assert device.calls == [("enter_text", "#field", "a:c"), ("enter_text", "#field", "b:d")]


def test_run_loop_without_count_or_variables_fails_with_e0403(run, device, tmp_path):
    results = run(
        {"Body": [("Press Element", "#body")], "Loop": [("Run Loop", "Body")]},
        {"TC": ["Loop"]},
    )

    assert results["TC"].status == "FAIL"
    assert device.calls == []
    report = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot()
    step = report.find(".//kw[@name='Run Loop']")
    assert step.get("code") == Code.E0403.value
