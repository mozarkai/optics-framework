import asyncio
import xml.etree.ElementTree as ET  # nosec B405

import pytest

from optics_framework.api.action_keyword import ActionKeyword
from optics_framework.api.verifier import Verifier
from optics_framework.common.ai_self_heal import HealRecord
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.optics_builder import OpticsBuilder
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

    def __init__(self):
        self.calls = []
        self.heals = {}
        self._heals = HealRecord()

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
    ("name,pin\nalice,pin-4821\nx|y,pin-7395\n", "name == 'x|y';", [("x|y", "pin-7395")]),
    ('name,pin\nalice,pin-4821\n"[1, 2]",pin-7395\n', "name == '[1, 2]';", [("[1, 2]", "pin-7395")]),
], ids=["several rows", "one row", "a value holding |", "one row with a pipe", "one row resembling a JSON list"])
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


@pytest.mark.parametrize("overwrite", [
    ("Evaluate", "${names}", "'x|y'"),
    ("Evaluate", "${copy}", "'x|y'", "store_as=names"),
], ids=["remove and add", "store_as"])
def test_overwriting_a_table_with_identical_text_restores_literal_loop_parsing(run, device, tmp_path, overwrite):
    (tmp_path / "names.csv").write_text("name\nx|y\n", encoding="utf-8")
    results = run({
        "Body": [("Enter Text", "#field", "${item}")],
        "M": [("Read Data", "${names}", "names.csv"),
              ("Enter Text", "#field", "${names}"),
              ("Run Loop", "Body", "${item}", "${names}"),
              overwrite,
              ("Run Loop", "Body", "${item}", "${names}")],
    }, {"TC": ["M"]})

    assert results["TC"].status == "PASS"
    assert device.calls == [("enter_text", "#field", value) for value in ("x|y", "x|y", "x", "y")]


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


def test_a_secret_read_from_the_screen_is_masked_in_every_log_line(run, device, tmp_path):
    run({"M": [("Get Text", "#user", "store_as=user_api_key"),
               ("Press Element", '//field[@text="${user_api_key}"]')]}, {"TC": ["M"]})

    assert ("press_element", '//field[@text="bob@example.com"]') in device.calls
    assert "bob@example.com" not in _logs(tmp_path)
    assert "Text of element: ****" in _logs(tmp_path)


@pytest.mark.parametrize("source", ["users.csv", "ENV:USERS_JSON"])
def test_a_secret_read_data_reads_is_masked_in_every_log_line(run, tmp_path, monkeypatch, source):
    (tmp_path / "users.csv").write_text("user,password\nalice,Hunter2Secret!\nbob,Other9Secret!\n", encoding="utf-8")
    monkeypatch.setenv("USERS_JSON", '[{"user": "alice", "password": "Hunter2Secret!"}, {"user": "bob", "password": "Other9Secret!"}]')
    results = run({"M": [("Read Data", "${password}", source, "user == 'alice';select=password")]}, {"TC": ["M"]})

    assert results["TC"].status == "PASS"
    logs = _logs(tmp_path)
    assert "Hunter2Secret!" not in logs
    assert "Other9Secret!" not in logs


@pytest.mark.parametrize("name", ["password1", "OTPCode"])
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


def test_a_dry_run_counts_a_name_evaluate_defines_by_a_named_param(run):
    results = run({"M": [("Evaluate", "param1=${total}", "param2=1 + 1"), ("Press Element", "//row[@n='${total}']")]},
                  {"TC": ["M"]}, dry=True)

    assert results["TC"].status == "PASS"


READ = [("Get Text", "${price_label}", "store_as=price")]


@pytest.mark.parametrize("modules, status, reason", [
    ({"Read": READ, "M": [("Execute Module", "Read"), ("Evaluate", "${old}", "${price}")]}, "PASS", None),
    ({"Read": READ, "M": [("Run Loop", "Read", "2"), ("Press Element", "${price}")]}, "PASS", None),
    ({"Read": READ, "M": [("Run Loop", "Read", "${item}", "${missing}")]}, "FAIL", "${missing} is not defined"),
    ({"Read": READ, "M": [("Execute Module", "module_name=Read"), ("Press Element", "${price}")]}, "PASS", None),
    ({"Read": [("Sleep", "0")], "M": [("Evaluate", "${target}", "'Read'"), ("Execute Module", "${target}")]}, "PASS", None),
    ({"Read": READ, "Outer": [("Read",)], "M": [("Execute Module", "Outer"), ("Press Element", "${price}")]}, "PASS", None),
    ({"Self": [("Run Loop", "Self", "1")], "M": [("Execute Module", "Self")]}, "FAIL", "'Self' runs itself"),
    ({"Read": [("Get Txt", "#price")], "M": [("Execute Module", "Read")]}, "FAIL", "Get Txt"),
    ({"M": [("Execute Module", "Missing")]}, "FAIL", "Missing"),
], ids=["execute module", "run loop", "missing iterable", "named param", "name only the run knows", "module as a step", "runs itself", "bad step inside", "missing module"])
def test_a_dry_run_walks_the_modules_execute_module_and_run_loop_run(run, device, modules, status, reason):
    results = run(modules, {"TC": ["M"]}, dry=True)

    assert results["TC"].status == status
    assert reason is None or reason in _reasons(results, "TC")[0]
    assert device.calls == []


@pytest.mark.parametrize("target, modules", [
    ("Missing", {"Choose": [("Evaluate", "${target}", "'Read'")], "M": [("Condition", "True", "Choose"), ("Execute Module", "${target}")]}),
    ("Read", {"M": [("Execute Module", "${target}", "store_as=target"), ("Press Element", "${price}")]}),
], ids=["a step dry run skips may change it", "the step stores over it"])
def test_a_dry_run_walks_a_module_named_by_an_elements_value_only_while_that_value_holds(run, device, target, modules):
    results = run({"Read": READ, **modules}, {"TC": ["M"]}, elements=ELEMENTS | {"target": target}, dry=True)

    assert (results["TC"].status, device.calls) == ("PASS", [])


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
         "Loop": [("Run Loop", "Body", "${user}", '["a|b", "c"]', "${role}", "${first}|e")]},
        {"TC": ["Loop"]}, elements={"first": "d"},
    )

    assert results["TC"].status == "PASS"
    assert device.calls == [("enter_text", "#field", "a|b:d"), ("enter_text", "#field", "c:e")]


@pytest.mark.parametrize("args", [(), ("${item}", "[a, b")], ids=["missing iterable", "malformed JSON list"])
def test_invalid_run_loop_arguments_fail_with_e0403(run, device, tmp_path, args):
    results = run(
        {"Body": [("Press Element", "#body")], "Loop": [("Run Loop", "Body", *args)]},
        {"TC": ["Loop"]},
    )

    assert results["TC"].status == "FAIL"
    assert device.calls == []
    report = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot()
    step = report.find(".//kw[@name='Run Loop']")
    assert step.get("code") == Code.E0403.value
