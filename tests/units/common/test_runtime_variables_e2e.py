import asyncio
import json
import re
import subprocess  # nosec B404
import sys
import xml.etree.ElementTree as ET  # nosec B405

import pytest

from optics_framework.api.action_keyword import ActionKeyword
from optics_framework.api.verifier import Verifier
from optics_framework.common.base_factory import InstanceFallback
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.optics_builder import OpticsBuilder
from optics_framework.common.runner.event_stream import OutputMode
from optics_framework.helper.execute import DryRunRunner, ExecuteRunner, RunnerArgs, run_project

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
def write_project(tmp_path):
    def write_project(modules, tests, elements=ELEMENTS):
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
        return str(tmp_path)
    return write_project


@pytest.fixture
def run(write_project, device):
    def run(modules, tests, elements=ELEMENTS, dry=False, runner="test_runner", output=None):
        folder = write_project(modules, tests, elements)
        runner_cls = DryRunRunner if dry else ExecuteRunner
        args = RunnerArgs(folder_path=folder, runner=runner, use_printer=False, output=output)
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


def test_an_unknown_name_in_an_evaluate_expression_gets_evaluates_own_error(run):
    results = run({"M": [("Evaluate", "${r}", "${never_stored} + 1")]}, {"TC": ["M"]})

    assert "not found in elements" in _reasons(results, "TC")[0]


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


def test_one_sessions_secret_does_not_mask_another_sessions_logs(run, tmp_path):
    run({"M": [("Get Text", "#user", "store_as=user_api_key")]}, {"TC": ["M"]})
    run({"M": [("Get Text", "#user", "store_as=user")]}, {"TC": ["M"]})

    assert _logs(tmp_path).count("Text of element: bob@example.com") == 1


def test_the_report_shows_what_each_step_stored_with_secrets_masked(run):
    results = run({"M": [("Get Text", "${price_label}", "store_as=price"),
                         ("Get Text", "#user", "store_as=user_api_key")]}, {"TC": ["M"]})

    stored = [k.stored for k in results["TC"].modules[0].keywords]
    assert stored == [{"price": "$ 29.99"}, {"user_api_key": "****"}]


def test_a_dry_run_resolves_stored_names_and_catches_the_two_mistakes(run, device):
    results = run({"Good": [("Get Text", "${price_label}", "store_as=price"), ("Press Element", "(//row)[${price}]")],
                   "Typo": [("Press Element", "(//row)[${pirce}]")],
                   "NoName": [("Get Text", "${price_label}", "store_as=")]},
                  {"TC1": ["Good"], "TC2": ["Typo"], "TC3": ["NoName"]}, dry=True)

    assert results["TC1"].status == "PASS"
    assert "'${pirce}'" in _reasons(results, "TC2")[0]
    assert "store_as needs a name" in _reasons(results, "TC3")[0]
    assert device.calls == []


def test_a_dry_run_counts_names_that_evaluate_and_read_data_define(run, tmp_path):
    (tmp_path / "people.csv").write_text("name,city\nalice,Pune\n")
    results = run({"M": [("Evaluate", "${total}", "1 + 1"), ("Read Data", "${city}", (tmp_path / "people.csv").as_posix(), "select=city"),
                         ("Press Element", "//row[@n='${total}' and @city='${city}']")]}, {"TC": ["M"]}, dry=True)

    assert results["TC"].status == "PASS"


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
], ids=["execute module", "run loop", "named param", "name only the run knows", "module as a step", "runs itself", "bad step inside", "missing module"])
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



def _progress(out, mark):
    return [line for line in out.splitlines() if mark(line)]


def test_a_piped_run_prints_one_line_per_step_and_each_reason_once(run, device, capsys):
    device.heals["#title"] = {"summary": "AI self-heal recovered 'press_element' after 1 step", "suggested_steps": []}
    run({"Ok": [("Press Element", "${title_label}")], "Broken": [("Get Text", "#missing")]},
        {"Café": ["Ok"], "Broken case": ["Broken"]}, output=OutputMode.PLAIN)

    lines = _progress(capsys.readouterr().out, lambda line: re.match(r"\d\d:\d\d:\d\d (RUNNING|PASS|HEALED|FAIL) ", line))
    assert [re.sub(r" \(\d+\.\ds\)", "", line[9:]) for line in lines] == [
        'RUNNING  test case "Café"',
        'RUNNING    module "Ok"',
        'RUNNING      keyword "Press Element"',
        "HEALED       keyword \"Press Element\": AI self-heal recovered 'press_element' after 1 step",
        'PASS       module "Ok"',
        'PASS     test case "Café"',
        'RUNNING  test case "Broken case"',
        'RUNNING    module "Broken"',
        'RUNNING      keyword "Get Text"',
        'FAIL         keyword "Get Text": No element #missing [E0201]',
        'FAIL       module "Broken" [E0201]',
        'FAIL     test case "Broken case" [E0201]',
        'FAIL     run "Execution": Some test cases failed',
    ]


def test_a_jsonl_run_prints_each_event_as_one_ascii_json_line(run, device, capsys):
    device.heals["#title"] = {"summary": "healed", "suggested_steps": []}
    run({"Ok": [("Press Element", "${title_label}")]}, {"Café": ["Ok"]}, output=OutputMode.JSONL)

    lines = _progress(capsys.readouterr().out, lambda line: line.startswith("{"))
    events = [json.loads(line) for line in lines]
    assert all(line.isascii() for line in lines)
    assert [(e["entity_type"], e["name"], e["status"]) for e in events] == [
        ("test_case", "Café", "RUNNING"), ("module", "Ok", "RUNNING"), ("keyword", "Press Element", "RUNNING"),
        ("keyword", "Press Element", "PASS"), ("module", "Ok", "PASS"), ("test_case", "Café", "PASS"),
    ]
    assert events[3]["extra"]["healed"] == "true"


def test_the_pytest_runner_prints_its_steps_and_one_run_failure(run, device, capsys):
    with pytest.raises(OpticsError):
        run({"Ok": [("Press Element", "${title_label}")], "Broken": [("Get Text", "#missing")]},
            {"TC": ["Ok"], "TC2": ["Broken"]}, runner="pytest", output=OutputMode.PLAIN)
    out = capsys.readouterr().out
    assert 'PASS         keyword "Press Element"' in out
    assert len(re.findall(r"FAIL +run ", out)) == 1


@pytest.fixture
def error_screen(device, monkeypatch, tmp_path):
    monkeypatch.setitem(SCREEN, "#toast", "Payment failed, try again")
    monkeypatch.setattr(OpticsBuilder, "get_element_source", lambda self: InstanceFallback([device]))
    monkeypatch.setattr(OpticsBuilder, "get_driver", lambda self: InstanceFallback([device]))
    (tmp_path / "error_definitions.csv").write_text(
        "error_code,match_string,description,severity\nPAY_FAIL,payment failed,Payment was declined,high\n",
        encoding="utf-8")


def test_a_piped_run_says_it_ended_on_an_error_screen(run, error_screen, tmp_path, capsys):
    run({"Ok": [("Press Element", "${title_label}")]}, {"Café": ["Ok"]}, output=OutputMode.PLAIN)

    lines = _progress(capsys.readouterr().out, lambda line: re.match(r"\d\d:\d\d:\d\d (PASS|FAIL) ", line))
    assert [re.sub(r" \(\d+\.\ds\)", "", line[9:]) for line in lines] == [
        'PASS         keyword "Press Element"',
        'PASS       module "Ok"',
        'PASS     test case "Café"',
        'FAIL     test case "on-screen-error-detection": PAY_FAIL | high | payment failed | Payment was declined',
        'FAIL     run "Execution": Some test cases failed',
    ]
    suite = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot().find("testsuite")
    assert [case.get("name") for case in suite.iter("testcase")] == ["Café", "on-screen-error-detection"]
    assert (suite.get("tests"), suite.get("failures")) == ("2", "1")


def test_a_jsonl_run_reports_the_error_screen_as_a_failed_test_case(run, error_screen, capsys):
    run({"Ok": [("Press Element", "${title_label}")]}, {"Café": ["Ok"]}, output=OutputMode.JSONL)

    events = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith("{")]
    detection = [e for e in events if e["name"] == "on-screen-error-detection"]
    assert [(e["entity_type"], e["status"], e["message"]) for e in detection] == [
        ("test_case", "FAIL", "PAY_FAIL | high | payment failed | Payment was declined")]


@pytest.mark.parametrize("output", ["tree", "plain"])
def test_the_cli_prints_a_failure_reason_only_in_its_output(tmp_path, output):
    config = CONFIG.replace("file_log: true\nlog_level: DEBUG\n", "")
    (tmp_path / "config.yaml").write_text(config, encoding="utf-8")
    (tmp_path / "modules.csv").write_text("module_name,module_step\nBroken,Press Elemnt\n", encoding="utf-8")
    (tmp_path / "test_cases.csv").write_text("test_case,test_step\nTC,Broken\nTC2,Ghost\n", encoding="utf-8")
    cli = [sys.executable, "-c", "from optics_framework.helper.cli import main; main()"]
    done = subprocess.run([*cli, "dry_run", str(tmp_path), "--output", output],  # nosec B603
                          capture_output=True, text=True, timeout=120, check=False)

    for reason in ("'Press Elemnt' is not a keyword", "'Ghost' is not a keyword or a module"):
        assert reason in done.stdout
        assert reason not in done.stderr


@pytest.mark.parametrize("keyword, params", [
    ("Enter Text", ["//input", "text=first", "text=second"]),
    ("Validate Element", ["#title", "timeout=1", "timeout=2"]),
    ("Validate Element", ["#title", "timeout=1", " timeout =2"]),
])
def test_duplicate_named_parameters_fail_the_project_step(write_project, device, tmp_path, monkeypatch, keyword, params):
    # The device fixture replaces Appium; do not probe a real server.
    monkeypatch.setenv("OPTICS_SKIP_PREFLIGHT", "1")
    folder = write_project({"M": [(keyword, *params)]}, {"TC": ["M"]})

    assert run_project(folder, use_printer=False) is False
    assert device.calls == []
    report = ET.parse(tmp_path / "execution_output" / "junit_output.xml").getroot()
    step = report.find(f".//kw[@name='{keyword}']")
    assert step is not None
    assert step.get("status") == "FAIL"
    assert step.get("code") == Code.E0403.value
    name = params[-1].split("=", 1)[0].strip()
    assert f"Named parameter '{name}' is supplied more than once." in step.get("message")


@pytest.mark.parametrize("dry", [False, True], ids=["execute", "dry-run"])
def test_duplicate_named_parameters_after_a_gap_fail_only_the_selected_step(run, device, dry):
    results = run(
        {"Broken": [("Enter Text", "//input", "", "text=first", "text=second")],
         "Good": [("Press Element", "#title")]},
        {"Invalid": ["Broken"], "Valid": ["Good"]}, dry=dry,
    )

    assert results["Invalid"].status == "FAIL"
    assert "supplied more than once" in _reasons(results, "Invalid")[0]
    assert results["Valid"].status == "PASS"
    assert device.calls == ([] if dry else [("press_element", "#title")])


@pytest.mark.parametrize("dry", [False, True], ids=["execute", "dry-run"])
def test_duplicate_named_parameters_in_an_unused_gap_row_do_not_abort_loading(run, device, dry):
    results = run(
        {"Unused": [("Enter Text", "//input", "", "text=first", "text=second")],
         "Good": [("Press Element", "#title")]},
        {"Valid": ["Good"]}, dry=dry,
    )

    assert results["Valid"].status == "PASS"
    assert device.calls == ([] if dry else [("press_element", "#title")])
