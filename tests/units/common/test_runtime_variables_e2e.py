import asyncio
import xml.etree.ElementTree as ET  # nosec B405
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from optics_framework.api.action_keyword import ActionKeyword
from optics_framework.api.verifier import Verifier
from optics_framework.common.ai_self_heal import HealRecord
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback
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
SCREEN = {"#price": "$ 29.99", "#title": "Backpack", "#user": "bob@example.com", "#login": "corp\\bob", "#apos": "o'brien-key9", "(//row)[1]": "first", "(//row)[2]": "second"}


class Device:
    """Stands in for ActionKeyword and Verifier: answers from SCREEN and records what it was asked.

    Wait For Response is the keyword's own, with a driver that answers it at once.
    """

    wait_for_response = ActionKeyword.wait_for_response

    def __init__(self):
        self.calls = []
        self.heals = {}
        self._heals = HealRecord()
        self.driver = SimpleNamespace(wait_for_response=self._response)

    def _response(self, url, method, status, timeout):
        self.calls.append(("wait_for_response", url, method, status, timeout))
        return {"url": url, "method": method or "GET", "status": status or 200, "headers": {}, "body": {"items": [1]}}

    def get_text(self, element, index="0"):
        self.calls.append(("get_text", element))
        if element not in SCREEN:
            raise OpticsError(Code.E0201, message=f"No element {element}")
        internal_logger.info(f"Text of element: {SCREEN[element]}")
        return SCREEN[element]

    def press_element(self, element, repeat="1", offset_x="0", offset_y="0", event_name=None):
        self.calls.append(("press_element", element))
        self._heals.put(self.heals.get(element))

    def enter_text(self, element, text, event_name=None):
        self.calls.append(("enter_text", element, text))
        internal_logger.info(f"Entering text '{text}' into element '{element}'")

    def sleep(self, duration):
        self.calls.append(("sleep", duration))

    def get_page_source(self):
        nodes = "".join(f'<node text="{text}"/>' for text in SCREEN.values())
        return f"<hierarchy>{nodes}</hierarchy>", "20260101000000"

    def get_shown_text(self):
        return None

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


@pytest.mark.parametrize(("users", "where", "entered"), [
    ("name,pin\nalice,pin-4821\nbob,pin-7395\n", "", [("alice", "pin-4821"), ("bob", "pin-7395")]),
    ("name,pin\nalice,pin-4821\nbob,pin-7395\n", "name == 'bob';", [("bob", "pin-7395")]),
    ("name,pin\n\"a, b\",pin-4821\nx|y,pin-7395\nAsha ह,pin-6150\n", "",
     [("a, b", "pin-4821"), ("x|y", "pin-7395"), ("Asha ह", "pin-6150")]),
], ids=["several rows", "one row", "a value holding |"])
def test_run_loop_runs_once_per_row_that_read_data_found(run, device, tmp_path, users, where, entered):
    (tmp_path / "users.csv").write_text(users, encoding="utf-8")
    results = run({"Body": [("Enter Text", "${name}", "${pin}")],
                   "M": [("Read Data", "${names}", "users.csv", f"{where}select=name"),
                         ("Read Data", "${pin_codes}", "users.csv", f"{where}select=pin"),
                         ("Run Loop", "Body", "${name}", "${names}", "${pin}", "${pin_codes}")]},
                  {"TC": ["M"]})

    assert results["TC"].status == "PASS"
    assert [c[1:] for c in device.calls if c[0] == "enter_text"] == entered
    assert not any(pin in _logs(tmp_path) for _, pin in entered)


def test_evaluate_and_condition_substitute_a_stored_value_themselves(run, device):
    results = run({"Hit": [("Press Element", "#hit")],
                   "M": [("Get Text", "${price_label}", "store_as=price"),
                         ("Evaluate", "${matches}", '"${price}" == "$ 29.99"'),
                         ("Condition", "${matches} == 'True'", "Hit")]},
                  {"TC": ["M"]})

    assert results["TC"].status == "PASS"
    assert ("press_element", "#hit") in device.calls


@pytest.mark.parametrize("condition", ["not ${over}", "not ${empty}", "${one} + ${two} == 3", "-${two} < 0", '${one} + "px" == "1px"'])
def test_a_stored_value_inside_a_condition_reads_as_it_does_on_its_own(run, device, condition):
    results = run({"Pay": [("Press Element", "#pay")], "Skip": [("Press Element", "#skip")],
                   "M": [("Evaluate", "${over}", "50 > 100"), ("Evaluate", "${empty}", "[]"),
                         ("Evaluate", "${one}", "1"), ("Evaluate", "${two}", "2"),
                         ("Condition", condition, "Pay", "Skip")]},
                  {"TC": ["M"]})

    assert results["TC"].status == "PASS"
    assert [call for call in device.calls if call[0] == "press_element"] == [("press_element", "#pay")]


def test_a_stored_number_inside_a_condition_keeps_the_evaluators_size_limit(run, device):
    results = run({"Pay": [("Press Element", "#pay")],
                   "M": [("Evaluate", "${ten}", "10"), ("Condition", "${ten} ** 100000 > 0", "Pay")]},
                  {"TC": ["M"]})

    assert "the power grows past" in _reasons(results, "TC")[0]
    assert ("press_element", "#pay") not in device.calls


# The failed step's error repeats the value, and a logged event prints that error as Python does: a backslash doubles,
# and since the error also holds a double quote, an apostrophe is escaped.
@pytest.mark.parametrize("element, forms", [
    ("#user", ["bob@example.com"]),
    ("#login", ["corp\\bob", "corp\\\\bob"]),
    ("#apos", ["o'brien-key9", "o\\'brien-key9"]),
], ids=["plain", "escaped in a logged event", "apostrophe escaped in a logged event"])
def test_a_secret_read_from_the_screen_is_masked_in_every_log_line(run, device, tmp_path, element, forms):
    value = SCREEN[element]
    run({"M": [("Get Text", element, "store_as=user_api_key"),
               ("Press Element", '//field[@text="${user_api_key}"]'),
               ("Evaluate", "${size}", 'int("${user_api_key}")')]}, {"TC": ["M"]})

    assert ("press_element", f'//field[@text="{value}"]') in device.calls
    logs = _logs(tmp_path)
    assert [form for form in forms if form in logs] == []
    assert "Text of element: ****" in logs


@pytest.mark.parametrize("source", ["users.csv", "ENV:USERS_JSON"])
def test_a_secret_read_data_reads_is_masked_in_every_log_line(run, tmp_path, monkeypatch, source):
    (tmp_path / "users.csv").write_text("user,password\nalice,Hunter2Secret!\nbob,Other9Secret!\n", encoding="utf-8")
    monkeypatch.setenv("USERS_JSON", '[{"user": "alice", "password": "Hunter2Secret!"}, {"user": "bob", "password": "Other9Secret!"}]')
    results = run({"M": [("Read Data", "${password}", source, "user == 'alice';select=password")]}, {"TC": ["M"]})

    assert results["TC"].status == "PASS"
    logs = _logs(tmp_path)
    assert "Hunter2Secret!" not in logs
    assert "Other9Secret!" not in logs


@pytest.mark.parametrize("name", ["password1", "OTPCode", "passwords", "api_keys", "refreshTokens"])
def test_a_secret_name_with_digits_an_acronym_or_a_plural_is_masked(run, tmp_path, name):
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


def test_a_dry_run_counts_a_name_evaluate_defines_by_a_named_param(run):
    results = run({"M": [("Evaluate", "param1=${total}", "param2=1 + 1"), ("Press Element", "//row[@n='${total}']")]},
                  {"TC": ["M"]}, dry=True)

    assert results["TC"].status == "PASS"


@pytest.mark.parametrize("steps, stored", [
    ([("Sleep", "0", "store_as=waited")], "waited"),
    ([("Execute Module", "Wait")], "waited"),
    ([("Validate Element", "Backpack", "store_as=seen")], "seen"),
    ([("Press Element", "${title_label}", "store_as=${pressed}")], "pressed"),
    ([("Get Text", "${price_label}", "store_as=price")], None),
    ([("Evaluate", "${total}", "1 + 1", "store_as=sum")], None),
    ([("Sleep", "0"), ("Press Element", "${title_label}")], None),
], ids=["sleep", "sleep inside a module", "validate element", "press element", "get text", "evaluate", "no store_as"])
def test_a_dry_run_refuses_store_as_on_a_keyword_that_returns_nothing_as_a_run_does(run, steps, stored):
    modules = {"Wait": [("Sleep", "0", "store_as=waited")], "M": steps}
    dry = run(modules, {"TC": ["M"]}, dry=True)
    real = run(modules, {"TC": ["M"]})

    expected = "FAIL" if stored else "PASS"
    assert (dry["TC"].status, real["TC"].status) == (expected, expected)
    if stored:
        assert f"Cannot store '{stored}': the keyword returned no value." in _reasons(dry, "TC")[0]
        # The same reason, a nested step's path included ("Wait › Sleep: ...").
        assert _reasons(dry, "TC")[0] == _reasons(real, "TC")[0]


SHOP = ELEMENTS | {"price": "10", "qty": "3", "stock": "5", "buyer_name": "Asha", "greeting_source": "ENV:OPTICS_DRY_RUN_GREETING"}
SHOP_MODULES = {"In Stock": [("Evaluate", "${ok}", "1")], "Set X": [("Evaluate", "${x}", "5")], "Is Ready": [("Evaluate", "${r}", "1")]}
FAILS_BOTH, PASSES_BOTH = ("FAIL", "FAIL"), ("PASS", "PASS")


@pytest.mark.parametrize("steps, statuses, undefined", [
    ([("Evaluate", "${total}", "${price} * ${qyt}")], FAILS_BOTH, "qyt"),
    ([("Evaluate", "${total}", "param2=${price} * ${qyt}")], FAILS_BOTH, "qyt"),
    ([("Evaluate", "${total}", "${total} + 1")], FAILS_BOTH, "total"),
    ([("Read Data", "${buyer}", "buyers.csv", "name == ${buyer_nmae}")], FAILS_BOTH, "buyer_nmae"),
    ([("Read Data", "${buyer}", "source=buyers.csv", "query=name == ${buyer_nmae}")], FAILS_BOTH, "buyer_nmae"),
    ([("Read Data", "${buyer}", "file_path=buyers.csv", "query=name == ${buyer_nmae}")], FAILS_BOTH, "buyer_nmae"),
    ([("Condition", "${stok} > 0", "In Stock")], FAILS_BOTH, "stok"),
    ([("Evaluate", "${total}", "${price} * ${qty}"), ("Read Data", "${buyer}", "buyers.csv", "name == ${buyer_name}"),
      ("Condition", "${stock} > 0", "In Stock")], PASSES_BOTH, None),
    ([("Evaluate", "${total}", "${price}")], PASSES_BOTH, None),
    ([("Evaluate", "${t}", "2"), ("Evaluate", "${u}", "${t} * 2")], PASSES_BOTH, None),
    ([("Evaluate", "param1=${n}", "param2=5"), ("Evaluate", "${m}", "${n} + 1")], PASSES_BOTH, None),
    ([("Read Data", "input_element=${row}", "file_path=buyers.csv", "query=name == ${buyer_name}"),
      ("Evaluate", "${same}", "'${row}' == '${row}'")], PASSES_BOTH, None),
    ([("Condition", "True", "Set X"), ("Evaluate", "${y}", "${x} + 1")], PASSES_BOTH, None),
    ([("Condition", "${stock} > 0", "In Stock", "${stok} > 0", "In Stock")], PASSES_BOTH, None),
    ([("Condition", "!${stok} > 0", "In Stock")], PASSES_BOTH, None),
    ([("Condition", "Is Ready", "In Stock")], PASSES_BOTH, None),
    ([("Read Data", "${greeting}", "ENV:OPTICS_DRY_RUN_GREETING", "name == ${nope}")], PASSES_BOTH, None),
    ([("Read Data", "${greeting}", "${greeting_source}", "name == ${nope}")], PASSES_BOTH, None),
    # The docs say an escaped name is a literal, so a dry run keeps it one. How a run reads it is #1152's, so it is not asserted.
    ([("Evaluate", "${e}", "'$${lit}'")], ("PASS", None), None),
], ids=["evaluate", "named expression", "its own name", "read data query", "named source", "source by its old name", "first condition", "correct names", "whole param",
        "an earlier step defines it", "an earlier evaluate names its output", "an earlier read data names its output",
        "only a condition branch defines it", "a later condition a run skips", "negated condition",
        "module condition", "env source keeps its value", "a source only the run reads", "escaped name"])
def test_a_dry_run_fails_an_undefined_name_where_every_run_resolves_it(run, tmp_path, monkeypatch, steps, statuses, undefined):
    (tmp_path / "buyers.csv").write_text("name,age\nAsha,30\n", encoding="utf-8")
    monkeypatch.setenv("OPTICS_DRY_RUN_GREETING", "hello")
    modules = SHOP_MODULES | {"M": steps}

    dry = run(modules, {"TC": ["M"]}, elements=SHOP, dry=True)
    real = run(modules, {"TC": ["M"]}, elements=SHOP)

    assert dry["TC"].status == statuses[0]
    assert statuses[1] is None or real["TC"].status == statuses[1]
    if undefined is not None:
        # The dry run fails with the run's own code and message.
        assert f"Variable '{undefined}' not found" in _reasons(dry, "TC")[0]
        assert _reasons(dry, "TC")[0] == _reasons(real, "TC")[0]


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


FIELD = '//field[@text="${price}"]'


@pytest.mark.parametrize("modules, elements, reason", [
    ({"Set": READ, "M": [("Condition", "True", "Set"), ("Press Element", "${field}")]}, {"field": FIELD}, None),
    ({"Choose": [("Evaluate", "${row}", "'(//row)[1]'")], "M": [("Condition", "True", "Choose"), ("Press Element", "${row}")]},
     {"row": "(//row)[${idxx}]"}, None),
    ({"M": [("Press Element", "${row}")]}, {"row": "(//row)[${idxx}]"}, "Variable '${idxx}' in '(//row)[${idxx}]' is not defined."),
], ids=["a name inside a value that only a step dry run skips defines", "a value a step dry run skips may replace as a whole",
        "a name inside a value that no step defines"])
def test_a_dry_run_reads_the_names_inside_an_elements_value_as_a_run_expands_them(run, modules, elements, reason):
    dry = run(modules, {"TC": ["M"]}, elements=ELEMENTS | elements, dry=True)
    executed = run(modules, {"TC": ["M"]}, elements=ELEMENTS | elements)

    expected = "PASS" if reason is None else "FAIL"
    assert (dry["TC"].status, executed["TC"].status) == (expected, expected)
    assert reason is None or (reason in _reasons(dry, "TC")[0] and reason in _reasons(executed, "TC")[0])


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
    ([("Condition", "${outer}")], None, None),
    ([("Condition", "!${missing}.real", "Small")], None, None),
    ([("Condition", "!${x}.real", "Small")], "Expression '_var_0.real' refused: Attribute is not allowed", None),
    ([("Condition", "${pick}", "store_as=pick")], MISSING, None),
    ([("Evaluate", "${count}", "2"), ("Condition", "${count} >", "Small")], "Cannot evaluate the condition '${count} >'", None),
], ids=["no params", "a first condition that names no module and does not parse", "a first condition the evaluator refuses",
        "a lone target that names no module", "a missing target in a branch a run does not take", "a later condition a run never reaches",
        "a module condition",
        "a negated module condition", "a negated condition a run cannot evaluate", "an element target that names a module",
        "a lone element target that names a module", "a target only another branch defines",
        "a lone target only another branch defines", "a lone target an element names through another",
        "a negated refused condition whose name a run lacks", "a negated refused condition whose names resolve",
        "a lone target the step stores over", "a first condition with a name an earlier step defines that does not parse"])
def test_a_dry_run_fails_a_condition_only_where_every_run_fails(run, device, capsys, tmp_path, steps, failure, warning):
    project = ({**BRANCHES, "M": steps}, {"TC": ["M"]})
    elements = ELEMENTS | {"basket": "Small", "x": "1", "outer": "${inner}", "inner": "Small", "pick": "Missing"}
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
    assert [k.warning for m in checked["TC"].modules for k in m.keywords if k.warning] == warned
    assert device.calls == []


@pytest.mark.parametrize("steps, failure", [
    ([("Wait For Response", "/api/x", "status=999")], "'status' must be a number from 100 to 599, got '999'"),
    ([("Wait For Response", "/api/x", "method=EVENT", "status=200")], "A server-sent event has no status; leave status out with method=EVENT"),
    ([("Wait For Response", "/api/x", "condition=len($) > 0")], "condition needs a path: the JSONPath of the value it checks"),
    ([("Wait For Response", "/api/x", "path=$.")], "'$.' is not a valid JSONPath"),
    ([("Wait For Response", "/api/x", "path=$.items", "condition=len($) >")], "Invalid response condition 'len($) >'"),
    ([("Wait For Response", "/api/x", "timeout=-5")], "'timeout' must be a number from 0 to 3600, got '-5'"),
    ([("Wait For Response", "/api/x", "status=${bad_status}")], "'status' must be a number from 100 to 599, got '999'"),
    ([("Wait For Response", "/api/x", "method=GET", "status=200", "path=$.items", "condition=len($) > 0", "timeout=5")], None),
    ([("Wait For Response", "/api/x", "method=EVENT", "path=$.items")], None),
    ([("Evaluate", "${code}", "200"), ("Wait For Response", "/api/x", "status=${code}")], None),
    ([("Evaluate", "${items}", "'$.items'"), ("Wait For Response", "/api/x", "path=${items}", "condition=len($) > 0")], None),
    ([("Condition", "1 == 1", "Store Status"), ("Wait For Response", "/api/x", "${status_param}")], None),
    ([("Condition", "1 == 1", "Store Path"), ("Wait For Response", "/api/x", "${path_param}", "condition=len($) > 0")], None),
    ([("Condition", "1 == 1", "Store Path"), ("Wait For Response", "/api/x", "${path_param}", "GET")], None),
    ([("Condition", "1 == 1", "Store Named Path"),
      ("Wait For Response", "/api/x", "${path_named}", "status=200", "condition=len($) > 0")], None),
], ids=["a status no response has", "a status with method=EVENT", "a condition without a path", "a JSONPath that does not parse",
        "a condition that does not parse", "a negative timeout", "a status from the elements no response has", "a valid wait",
        "an event with a path", "a status an earlier step stores", "a path an earlier step stores, with a condition",
        "a named status a branch stores over its elements value",
        "a named path a branch stores over a positional elements value, with a condition",
        "a param after a named path a branch stores over a positional elements value",
        "a named path a branch stores over an elements value a later param names, with a condition"])
def test_a_dry_run_refuses_a_wait_for_response_the_run_refuses(run, device, steps, failure):
    project = ({"M": steps, "Store Status": [("Evaluate", "${status_param}", "'status=200'")],
                "Store Path": [("Evaluate", "${path_param}", "'path=$.items'")],
                "Store Named Path": [("Evaluate", "${path_named}", "'path=$.items'")]}, {"TC": ["M"]})
    elements = ELEMENTS | {"bad_status": "999", "status_param": "status=999", "path_param": "POST", "path_named": "status=999"}
    checked = run(*project, elements=elements, dry=True)
    ran = run(*project, elements=elements)

    status = "PASS" if failure is None else "FAIL"
    assert (checked["TC"].status, ran["TC"].status) == (status, status)
    assert failure is None or (failure in _reasons(checked, "TC")[0] and _reasons(checked, "TC") == _reasons(ran, "TC"))
    # The run refuses before it waits; a dry run never waits.
    assert [call[0] for call in device.calls] == ([] if failure else ["wait_for_response"])


@pytest.mark.parametrize(("runner", "prefix"), [
    ("test_runner", ""),
    ("test_runner", "element="),
    ("pytest", ""),
])
def test_the_report_shows_a_heal_with_steps_that_name_the_suite_elements(run, device, tmp_path, runner, prefix):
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
    ("${user}", "user"),
    ("${user}", "${ user }"),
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


@pytest.mark.parametrize("runner", ["test_runner", "pytest"])
@pytest.mark.parametrize("steps, code", [
    ([("Run Loop", "Body")], Code.E0403.value),
    ([("Run Loop", "Body", "${user}", "a|b", "user", "c|d")], Code.E0403.value),
    ([("Run Loop", "Body", "${}", "a|b")], Code.E0403.value),
    ([("Run Loop", "Body", "${user}", "a|b", "${role}")], Code.E0403.value),
    ([("Run Loop", "Body", "${user}", "a|b", "${role}", "c|d")], None),
    ([("Evaluate", "${count}", "2"), ("Run Loop", "Body", "${count}")], None),
    ([("Evaluate", "${users}", "'a|b'"), ("Run Loop", "Body", "${user}", "${users}")], None),
    ([("Run Loop", "Body", "${user}", "${vals}")], None),
    ([("Evaluate", "${users}", "'a|b'"), ("Run Loop", "Body", "${user}", "${users}", "user", "${users}")],
     Code.E0403.value),
    ([("Evaluate", "${users}", "'a|b'"), ("Run Loop", "Body", "${user}", "${users}", "${role}")], Code.E0403.value),
    ([("Run Loop", "Body", "${user}", "${vals}", "${role}")], Code.E0403.value),
    ([("Execute Module", "Other"), ("Run Loop", "Body", "${user}", "a|b", "user", "c|d")], Code.E0403.value),
    ([("Run Loop", "Body", *(text for i in range(1, 9) for text in (f"${{v{i}}}", "a")), "${v1}", "a")], None),
], ids=["no count or variables", "a variable twice", "an empty variable", "a variable without values",
        "variable pairs", "a count only the run knows", "values only the run knows", "values from elements",
        "a variable twice over values only the run knows", "a variable without values after values only the run knows",
        "a variable without values after values from elements", "a variable twice that another loop also sets",
        "a ninth variable the run reads from the elements"])
def test_a_dry_run_refuses_a_run_loop_the_run_refuses(run, tmp_path, runner, steps, code):
    fails_the_pytest_session = runner == "pytest" and code is not None
    modules = {"Body": [("Press Element", "#body")], "Loop": steps}
    if ("Execute Module", "Other") in steps:  # a module whose own loop sets ${user} too
        modules["Other"] = [("Run Loop", "Body", "${user}", "x|y")]
    with pytest.raises(OpticsError, match="Pytest execution failed") if fails_the_pytest_session else nullcontext():
        run(modules, {"TC": ["Loop"]}, elements=ELEMENTS | {"vals": "a|b", "v1": "zz"}, dry=True, runner=runner)

    report = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot()
    step = report.findall(".//kw[@name='Run Loop']")[-1]  # the loop's own, after one the module it runs holds
    assert (step.get("status"), step.get("code")) == ("FAIL" if code else "PASS", code)


_ERRORS = "error_code,match_string,description,severity\n"


@pytest.mark.parametrize("files", [
    pytest.param({"error_definitions.csv": _ERRORS + "PAY_FAIL,payment failed,Payment failed,high\n"
                                                     "PAY_FAIL,card declined,Card was declined,medium\n"},
                 id="two rows of one file"),
    pytest.param({"error_definitions.csv": _ERRORS + "PAY_FAIL,payment failed,Payment failed,high\n",
                  "more_errors.csv": _ERRORS + "PAY_FAIL,card declined,Card was declined,medium\n"},
                 id="one row in each of two files"),
])
@pytest.mark.parametrize("shown, found", [
    pytest.param("Payment failed, try again", ["high | payment failed | Payment failed"], id="first definition"),
    pytest.param("Card declined", ["medium | card declined | Card was declined"], id="later definition"),
    pytest.param("Payment failed: card declined",
                 ["high | payment failed | Payment failed", "medium | card declined | Card was declined"], id="both definitions"),
])
def test_every_definition_of_a_code_is_looked_for_on_the_error_screen(
        run, device, monkeypatch, tmp_path, files, shown, found):
    monkeypatch.setitem(SCREEN, "#toast", shown)
    monkeypatch.setattr(OpticsBuilder, "get_element_source", lambda self: InstanceFallback([device]))
    monkeypatch.setattr(OpticsBuilder, "get_driver", lambda self: InstanceFallback([device]))
    for name, text in files.items():
        (tmp_path / name).write_text(text, encoding="utf-8")

    run({"Ok": [("Press Element", "${title_label}")]}, {"TC": ["Ok"]})

    report = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot()
    failures = [each.get("message") for each in report.findall(".//testcase[@name='on-screen-error-detection']/failure")]
    assert sorted(failures) == sorted(f"PAY_FAIL | {match}" for match in found)
