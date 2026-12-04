"""TestRunner on a session with no driver: the keywords are plain functions, the events are recorded."""
import pytest

from optics_framework.common import test_context
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.events import EventStatus
from optics_framework.common.runner.printers import NullResultPrinter
from optics_framework.common.runner.test_runnner import TestRunner as _TestRunner
from tests.units.fakes import FakeSession, RecordingEvents, elements

RUNNING, PASS, FAIL, ERROR, NOT_RUN = (EventStatus.RUNNING, EventStatus.PASS, EventStatus.FAIL, EventStatus.ERROR,
                                       EventStatus.NOT_RUN)
SESSION = {"session_id": "s1"}
TEST = {**SESSION, "kind": "test"}
NOT_A_KEYWORD = {**SESSION, "hint": "Run 'optics list' to see the keywords."}
NOT_FOUND = {**SESSION, "hint": "Make sure that the screen shows the element when this step starts, or correct its locator."}


def record(entity_type, name, status, message="", code=None, extra=SESSION, args=None):
    return {"entity_type": entity_type, "name": name, "status": status, "message": message, "code": code,
            "extra": extra, "args": args}


def failed(keyword, status, message, code, extra=SESSION):
    """The keyword, module M and test case T failing with one message, as the runner reports a failed step."""
    return [
        record("keyword", keyword, status, message, code, extra),
        record("module", "M", status, message, code, extra),
        record("test_case", "T", status, message, code, {**extra, **TEST}),
    ]


def started(*keywords):
    return [record("test_case", "T", RUNNING, extra=TEST), record("module", "M", RUNNING),
            *(record("keyword", k, RUNNING) for k in keywords)]


def setup(test_cases, modules, keyword_map, element_data=None):
    events = RecordingEvents()
    runner = _TestRunner(FakeSession(test_cases, modules, element_data), keyword_map, NullResultPrinter(), events)
    return runner, events


class Locators:
    """A press_element that records each locator it is given, and fails every one with ``code`` when given one."""

    def __init__(self, code=None):
        self.code, self.tried = code, []

    def press_element(self, element):
        self.tried.append(element)
        if self.code:
            raise OpticsError(self.code, message="miss")


def cards(count):
    return elements(card=[f"//v{i}" for i in range(count)])


class TestRunAll:
    async def test_a_keyword_that_passes(self):
        press = Locators()
        runner, events = setup({"T": ["M"]}, {"M": [("Press Element", ["${card}"])]},
                               {"press_element": press.press_element}, cards(2))
        await runner.run_all()
        assert press.tried == ["//v0"]
        assert events.records() == [
            *started("Press Element"), record("keyword", "Press Element", PASS), record("module", "M", PASS),
            record("test_case", "T", PASS, extra=TEST),
        ]

    async def test_every_locator_of_an_element_not_found(self):
        press = Locators(Code.X0201)
        runner, events = setup({"T": ["M"]}, {"M": [("Press Element", ["${card}"])]},
                               {"press_element": press.press_element}, cards(3))
        await runner.run_all()
        assert press.tried == ["//v0", "//v1", "//v2"]
        assert events.records()[-3:] == failed(
            "Press Element", FAIL, "All 3 tries of keyword 'Press Element' failed:\n'//v0': miss\n'//v1': miss\n'//v2': miss",
            "X0201", NOT_FOUND)

    async def test_more_locators_than_the_ladder_tries(self):
        press = Locators(Code.E0201)
        runner, events = setup({"T": ["M"]}, {"M": [("Press Element", ["${card}"])]},
                               {"press_element": press.press_element}, cards(25))
        await runner.run_all()
        assert press.tried == [f"//v{i}" for i in range(20)]
        assert events.records()[-3:] == failed(
            "Press Element", FAIL,
            "All 20 tries of keyword 'Press Element' failed (tried 20 of 25 combinations):\n(15 earlier tries not shown)\n"
            "'//v15': miss\n'//v16': miss\n'//v17': miss\n'//v18': miss\n'//v19': miss", "E0201", NOT_FOUND)

    @pytest.mark.parametrize(("code", "status", "hint"), [
        pytest.param(Code.E0105, FAIL, "Use a different keyword on this platform.",
                     id="a keyword the platform does not support"),
        pytest.param(Code.E0106, ERROR, "The device or the driver server stopped the session. Examine the device, then run again.",
                     id="a driver session that is gone"),
    ])
    async def test_an_error_that_is_not_element_not_found(self, code, status, hint):
        press = Locators(code)
        runner, events = setup({"T": ["M"]}, {"M": [("Press Element", ["${card}"])]},
                               {"press_element": press.press_element}, cards(3))
        await runner.run_all()
        assert press.tried == ["//v0"]
        assert events.records()[-3:] == failed("Press Element", status, "miss", code.value, {**SESSION, "hint": hint})

    async def test_an_unknown_keyword(self):
        runner, events = setup({"T": ["M"]}, {"M": [("Bogus Step", [])]}, {"known": lambda: None})
        await runner.run_all()
        assert events.records() == [*started("Bogus Step"), *failed("Bogus Step", FAIL, "'Bogus Step' is not a keyword.",
                                                                    "E0402", NOT_A_KEYWORD)]

    async def test_an_undefined_variable(self):
        press = Locators()
        runner, events = setup({"T": ["M"]}, {"M": [("Press Element", ["${missing}"])]}, {"press_element": press.press_element})
        await runner.run_all()
        assert press.tried == []
        assert events.records()[-3:] == failed(
            "Press Element", FAIL, "${missing} is not defined in the project's elements", "E0201",
            {**SESSION, "hint": "Add missing to an elements file, or correct the name."})

    async def test_a_step_that_is_not_a_keyword_or_a_module(self):
        runner, events = setup({"T": ["Bogus Step"]}, {}, {"known": lambda: None})
        await runner.run_all()
        assert events.records()[-2:] == [
            record("module", "Bogus Step", FAIL, "'Bogus Step' is not a keyword or a module.", "E0402", NOT_A_KEYWORD),
            record("test_case", "T", FAIL, "'Bogus Step' is not a keyword or a module.", "E0402", {**NOT_A_KEYWORD, **TEST}),
        ]

    async def test_a_popup_that_stops_the_step(self):
        tried = []

        def press_element(element):
            tried.append(element)
            test_context.popup_run.get().events.append({"type": "popup", "verdict": "limit", "rule": "Rate Us", "code": "E0407"})
            raise OpticsError(Code.E0407, message="Popup 'Rate Us' came back too often")

        runner, events = setup({"T": ["M"]}, {"M": [("Launch App", []), ("Press Element", ["${card}"])]},
                               {"press_element": press_element, "launch_app": lambda: None}, cards(2))
        await runner.run_all()
        assert tried == ["//v0"]
        message = "Popup 'Rate Us' came back too often"
        assert events.records()[-5:] == [
            record("keyword", "Press Element", RUNNING),
            record("keyword", "Press Element", FAIL, message, "E0407"),
            record("popup", "Press Element", FAIL, code="E0407", args={
                "type": "popup", "verdict": "limit", "rule": "Rate Us", "code": "E0407", "session_id": "s1", "test_case": "T",
                "module": "M", "step_index": 2}),
            record("module", "M", FAIL, message, "E0407"),
            record("test_case", "T", FAIL, message, "E0407", TEST),
        ]

    async def test_a_popup_handled_in_one_step_and_the_step_after_it(self):
        def launch_app():
            test_context.popup_run.get().events.append({"type": "popup", "verdict": "handled", "rule": "Rate Us"})

        runner, events = setup({"T": ["M"]}, {"M": [("Launch App", []), ("Press Element", ["${card}"])]},
                               {"launch_app": launch_app, "press_element": Locators().press_element}, cards(1))
        await runner.run_all()
        assert [r for r in events.records() if r["entity_type"] == "popup"] == [record("popup", "Launch App", PASS, args={
            "type": "popup", "verdict": "handled", "rule": "Rate Us", "session_id": "s1", "test_case": "T", "module": "M",
            "step_index": 1})]

    async def test_a_popup_that_stops_the_run(self):
        def log_in_elsewhere():
            test_context.popup_run.get().stop = "Another device is trying to log in"  # NOSONAR as the popup guard sets it
            raise OpticsError(Code.E0408, message="Popup 'Login elsewhere' ended the run")

        runner, events = setup({"A": ["Stop"], "B": ["Ok"], "Teardown": ["Ok"], "Suite Teardown": ["Ok"]},
                               {"Stop": [("Log In Elsewhere", [])], "Ok": [("Fine", [])]},
                               {"log_in_elsewhere": log_in_elsewhere, "fine": lambda: None})
        await runner.run_all()
        skipped = "Run stopped by a popup: Another device is trying to log in"
        teardown = {**SESSION, "kind": "teardown"}
        assert [r for r in events.records() if r["entity_type"] == "test_case" and r["status"] != RUNNING] == [
            record("test_case", "A", FAIL, "Popup 'Login elsewhere' ended the run", "E0408", TEST),
            record("test_case", "Teardown (A)", NOT_RUN, skipped, extra=teardown),
            record("test_case", "B", NOT_RUN, skipped, extra=TEST),
            record("test_case", "Teardown (B)", NOT_RUN, skipped, extra=teardown),
            record("test_case", "Suite Teardown", PASS, extra={**SESSION, "kind": "suite_teardown"}),
        ]


class TestDryRunAll:
    async def test_a_step_that_is_not_a_keyword_or_a_module(self):
        runner, events = setup({"T": ["Bogus Step"]}, {}, {})
        await runner.dry_run_all()
        assert events.records() == [
            record("test_case", "T", RUNNING, extra=TEST),
            record("module", "Bogus Step", RUNNING),
            record("module", "Bogus Step", FAIL, "'Bogus Step' is not a keyword or a module.", "E0402", NOT_A_KEYWORD),
            record("test_case", "T", FAIL, "'Bogus Step' is not a keyword or a module.", "E0402", {**NOT_A_KEYWORD, **TEST}),
        ]


class TestDryRunCheckedParametersThroughRunner:
    @pytest.mark.parametrize(
        "scenario",
        ["first_reject", "second_reject", "stacked_pass", "optional_default", "no_check"],
    )
    async def test_checked_parameter_contract_through_runner(self, scenario):
        from optics_framework.common.runner.step_params import checked_in_dry_run

        calls = []

        if scenario in {"first_reject", "second_reject", "stacked_pass"}:
            def first(instance, value):
                if value is not None:
                    calls.append(("first", value))
                    if scenario == "first_reject":
                        raise OpticsError(Code.E0403, message="first check rejected")
                return ["first_output"]

            def second(instance, value):
                if value is not None:
                    calls.append(("second", value))
                    if scenario == "second_reject":
                        raise OpticsError(Code.E0403, message="second check rejected")
                return ["second_output"]

            @checked_in_dry_run("one", first)
            @checked_in_dry_run("two", second)
            def checked_keyword(self, one, two):
                pass

            keyword_functions = {"checked_keyword": checked_keyword}
            steps = [("Checked Keyword", ["one-value", "two-value"])]
            expected_calls = [("first", "one-value")]
            if scenario in {"second_reject", "stacked_pass"}:
                expected_calls.append(("second", "two-value"))
            if scenario == "stacked_pass":
                def consume_outputs(self, first_output, second_output):
                    pass

                keyword_functions["consume_outputs"] = consume_outputs
                steps.append(("Consume Outputs", ["${first_output}", "${second_output}"]))
        elif scenario == "optional_default":
            def optional_check(instance, value):
                if value is not None:
                    calls.append(("optional", value))
                return []

            @checked_in_dry_run("optional", optional_check)
            def optional_keyword(self, required, optional="default-value"):
                pass

            keyword_functions = {"optional_keyword": optional_keyword}
            steps = [("Optional Keyword", ["required-value"])]
            expected_calls = [("optional", "default-value")]
        else:
            def plain_keyword(self, value):
                pass

            keyword_functions = {"plain_keyword": plain_keyword}
            steps = [("Plain Keyword", ["plain-value"])]
            expected_calls = []

        keyword_instance = type("KeywordSet", (), keyword_functions)()
        keyword_map = {name: getattr(keyword_instance, name) for name in keyword_functions}
        runner, events = setup({"T": ["M"]}, {"M": steps}, keyword_map)
        await runner.dry_run_all()

        assert calls == expected_calls
        if scenario == "stacked_pass":
            keywords = runner.result_printer.test_state["T"].modules[0].keywords
            assert keywords[1].resolved_name == "Consume Outputs (<first_output>, <second_output>)"
        records = events.records()
        failure = next(
            (event for event in records if event["entity_type"] == "keyword" and event["status"] == FAIL),
            None,
        )
        if scenario in {"first_reject", "second_reject"}:
            expected_message = f"{scenario.split('_')[0]} check rejected"
            assert failure is not None
            assert failure["code"] == Code.E0403
            assert failure["message"] == expected_message
        else:
            assert failure is None
            assert records[-1] == record("test_case", "T", PASS, extra=TEST)


class TestCheckedInDryRun:
    def test_stacked_checks_are_all_registered_and_run_in_decorator_order(self):
        from optics_framework.common.runner.step_params import checked_in_dry_run, dry_run_names

        calls = []

        def first(instance, value):
            calls.append(("first", value))
            return ["first_output"]

        def second(instance, value):
            calls.append(("second", value))
            return ["second_output"]

        @checked_in_dry_run("one", first)
        @checked_in_dry_run("two", second)
        def keyword(self, one, two):
            pass

        method = type("Keyword", (), {"keyword": keyword})().keyword
        assert dry_run_names(method, ["one-value", "two-value"]) == ["first_output", "second_output"]
        assert calls == [("first", "one-value"), ("second", "two-value")]

    def test_unknown_values_from_all_stacked_checks_are_counted(self):
        from optics_framework.common.runner.step_params import checked_in_dry_run, names_a_step_may_define

        @checked_in_dry_run("one", lambda instance, value: ["first_output"])
        @checked_in_dry_run("two", lambda instance, value: ["second_output"])
        def keyword(self, one, two):
            pass

        method = type("Keyword", (), {"keyword": keyword})().keyword
        assert names_a_step_may_define(method, []) == ["first_output", "second_output"]

    def test_keyword_without_a_check_keeps_the_none_fast_path(self):
        from collections import Counter
        from optics_framework.common.runner.step_params import dry_run_value
        from optics_framework.common.models import ElementData

        def keyword(self, value):
            pass

        method = type("Keyword", (), {"keyword": keyword})().keyword
        assert dry_run_value(method, ["value"], ElementData(), Counter()) is None

    def test_optional_checked_parameter_uses_its_default(self):
        from collections import Counter
        from optics_framework.common.runner.step_params import checked_in_dry_run, dry_run_value
        from optics_framework.common.models import ElementData

        seen = []

        def check(instance, value):
            seen.append(value)
            return []

        @checked_in_dry_run("optional", check)
        def keyword(self, required, optional="default-value"):
            pass

        method = type("Keyword", (), {"keyword": keyword})().keyword
        assert dry_run_value(method, ["required-value"], ElementData(), Counter()) == "default-value"
        assert seen == []
