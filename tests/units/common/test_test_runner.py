"""TestRunner on a session with no driver: the keywords are plain functions, the events are recorded."""
import asyncio
import json

import pytest

from optics_framework.common import test_context
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.events import EventStatus
from optics_framework.common.runner.printers import NullResultPrinter
from optics_framework.common.runner.test_runnner import PytestRunner as _PytestRunner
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

    async def test_dry_run_catches_bad_params_and_undefined_variables(self):
        called = []

        def press_element(element):
            called.append(element)

        runner, events = setup(
            {"BadArgs": ["BadM"], "MissingVar": ["MissM"]},
            {"BadM": [("Press Element", [])], "MissM": [("Press Element", ["${missing}"])]},
            {"press_element": press_element},
        )
        await runner.dry_run_all()
        assert called == []
        kw_fails = [r for r in events.records() if r["entity_type"] == "keyword" and r["status"] == FAIL]
        assert [r["code"] for r in kw_fails] == ["E0403", "E0201"]

    async def test_dry_run_all_shares_placeholders_within_run_and_restores_store_afterward(self):
        def read_value(element):
            return element

        runner, events = setup(
            {"First": ["M1"], "Second": ["M2"]},
            {
                "M1": [("Read Value", ["${card}", "store_as=saved_card"])],
                "M2": [("Read Value", ["${saved_card}"])],
            },
            {"read_value": read_value},
            cards(1),
        )
        await runner.dry_run_all()
        assert [r["status"] for r in events.records() if r["entity_type"] == "test_case" and r["status"] != RUNNING] == [
            PASS, PASS
        ]
        assert runner.elements.get_element("saved_card") is None
        assert runner.elements.get_element("card") == ["//v0"]

    async def test_real_write_during_dry_run_persists_without_leaking_placeholders(self):
        def read_value(element):
            return element

        shared_elements = cards(1)

        class _LiveWriterEvents(RecordingEvents):
            async def publish_event(self, event):
                await super().publish_event(event)
                if event.entity_type == "test_case" and event.name == "First" and event.status == PASS:
                    shared_elements.store("live_key", "live_value")

        events = _LiveWriterEvents()
        runner = _TestRunner(
            FakeSession(
                {"First": ["M1"], "Second": ["M2"]},
                {
                    "M1": [("Read Value", ["${card}", "store_as=dry_only"])],
                    "M2": [("Read Value", ["${dry_only}"])],
                },
                shared_elements,
            ),
            {"read_value": read_value},
            NullResultPrinter(),
            events,
        )

        await runner.dry_run_all()

        assert [r["status"] for r in events.records() if r["entity_type"] == "test_case" and r["status"] != RUNNING] == [
            PASS, PASS
        ]
        assert shared_elements.get_element("live_key") == ["live_value"]
        assert shared_elements.get_element("dry_only") is None

    async def test_overlapping_dry_runs_keep_validation_stores_isolated(self):
        def read_value(element):
            return element

        shared_elements = cards(1)
        a_stored = asyncio.Event()
        b_read_done = asyncio.Event()

        class _SyncedEventsA(RecordingEvents):
            async def publish_event(self, event):
                await super().publish_event(event)
                if event.entity_type == "keyword" and event.status == PASS:
                    a_stored.set()
                    await asyncio.wait_for(b_read_done.wait(), timeout=5)

        class _SyncedEventsB(RecordingEvents):
            async def publish_event(self, event):
                if event.entity_type == "test_case" and event.status == RUNNING:
                    await asyncio.wait_for(a_stored.wait(), timeout=5)
                await super().publish_event(event)

        events_a = _SyncedEventsA()
        events_b = _SyncedEventsB()
        runner_a = _TestRunner(
            FakeSession(
                {"T": ["MA"]},
                {"MA": [("Read Value", ["${card}", "store_as=only_a"]), ("Read Value", ["${only_a}"])]},
                shared_elements,
            ),
            {"read_value": read_value},
            NullResultPrinter(),
            events_a,
        )
        runner_b = _TestRunner(
            FakeSession(
                {"T": ["MB"]},
                {"MB": [("Read Value", ["${card}", "store_as=only_b"]), ("Read Value", ["${only_a}"])]},
                shared_elements,
            ),
            {"read_value": read_value},
            NullResultPrinter(),
            events_b,
        )

        async def _run_b():
            try:
                return await runner_b.dry_run_all()
            finally:
                b_read_done.set()

        res_a, res_b = await asyncio.wait_for(
            asyncio.gather(runner_a.dry_run_all(), _run_b()), timeout=5
        )
        assert res_a is None
        assert res_b is None
        assert runner_a.result_printer.test_state["T"].status == "PASS"
        assert runner_b.result_printer.test_state["T"].status == "FAIL"
        assert b_read_done.is_set()
        assert shared_elements.get_element("only_a") is None
        assert shared_elements.get_element("only_b") is None

    async def test_concurrent_dry_run_test_case_calls_on_one_runner_are_isolated(self):
        def read_value(element):
            return element

        shared_elements = cards(1)
        a_stored = asyncio.Event()
        b_done = asyncio.Event()

        class _SyncedRunnerEvents(RecordingEvents):
            async def publish_event(self, event):
                if event.entity_type == "module" and event.name == "MB1" and event.status == RUNNING:
                    await asyncio.wait_for(a_stored.wait(), timeout=5)
                await super().publish_event(event)
                if event.entity_type == "module" and event.name == "MA" and event.status == PASS:
                    a_stored.set()
                    await asyncio.wait_for(b_done.wait(), timeout=5)

        events = _SyncedRunnerEvents()
        runner = _TestRunner(
            FakeSession(
                {"A": ["MA", "MA_READ"], "B": ["MB1", "MB2"]},
                {
                    "MA": [("Read Value", ["${card}", "store_as=only_a"])],
                    "MA_READ": [("Read Value", ["${only_a}"])],
                    "MB1": [("Read Value", ["${card}", "store_as=only_b"]), ("Read Value", ["${only_b}"])],
                    "MB2": [("Read Value", ["${only_a}"])],
                },
                shared_elements,
            ),
            {"read_value": read_value},
            NullResultPrinter(),
            events,
        )

        async def _run_b():
            try:
                return await runner.dry_run_test_case("B")
            finally:
                b_done.set()

        res_a, res_b = await asyncio.wait_for(
            asyncio.gather(runner.dry_run_test_case("A"), _run_b()), timeout=5
        )
        assert res_a.status == "PASS"
        assert res_b.status == "FAIL"
        mb1_pass = [r for r in events.records() if r["entity_type"] == "module" and r["name"] == "MB1" and r["status"] == PASS]
        assert len(mb1_pass) == 1
        assert shared_elements.get_element("only_a") is None
        assert shared_elements.get_element("only_b") is None

    async def test_dry_run_validates_candidates_in_fallback_order_and_respects_attempt_cap(self):
        called = []

        def read_value(element):
            called.append(element)
            return element

        def two_args(first, second):
            called.append((first, second))

        capped = [f"${{missing_{i}}}" for i in range(20)] + ["//reachable_only_past_cap"]
        runner, events = setup(
            {"Advances": ["AdvM"], "BadArity": ["ArityM"], "Capped": ["CapM"]},
            {
                "AdvM": [("Read Value", ["${adv}"])],
                "ArityM": [("Two Args", ["${adv}"])],
                "CapM": [("Read Value", ["${capped}"])],
            },
            {"read_value": read_value, "two_args": two_args},
            elements(adv=["${missing_first}", "//v1"], capped=capped),
        )

        await runner.dry_run_all()
        assert called == []
        tc_statuses = {
            r["name"]: r["status"]
            for r in events.records()
            if r["entity_type"] == "test_case" and r["status"] != RUNNING
        }
        assert tc_statuses == {"Advances": PASS, "BadArity": FAIL, "Capped": FAIL}
        kw_fails = [r for r in events.records() if r["entity_type"] == "keyword" and r["status"] == FAIL]
        assert [r["code"] for r in kw_fails] == ["E0403", "E0201"]
        assert "missing_19" in kw_fails[1]["message"]


class _SyncSubscriber:
    def __init__(self, target):
        self._target = target

    async def on_event(self, event):
        self._target.events.append(event)


def _pytest_setup(monkeypatch, test_cases, modules, keyword_map, element_data=None):
    monkeypatch.setattr(_PytestRunner, "instance", None)
    events = RecordingEvents()
    events.subscribers = {"rec": _SyncSubscriber(events)}
    session = FakeSession(test_cases, modules, element_data)
    session.config_handler = None
    return _PytestRunner(session, keyword_map, events), events


class TestPytestRunnerParity:
    def test_tries_fallback_locators_until_one_passes(self, monkeypatch):
        tried = []

        def press(element):
            tried.append(element)
            if element == "//v0":
                raise OpticsError(Code.X0201, message="miss")

        runner, events = _pytest_setup(
            monkeypatch, {"T": ["M"]}, {"M": [("Press Element", ["${card}"])]},
            {"press_element": press}, cards(2),
        )
        result = runner.execute_test_case_sync("T")
        assert result.status == "PASS"
        assert tried == ["//v0", "//v1"]
        assert [r["status"] for r in events.records() if r["entity_type"] == "keyword"] == [RUNNING, PASS]

    def test_exhausted_fallback_emits_fail_event_with_code_and_hint(self, monkeypatch):
        press = Locators(Code.X0201)
        runner, events = _pytest_setup(
            monkeypatch, {"T": ["M"]}, {"M": [("Press Element", ["${card}"])]},
            {"press_element": press.press_element}, cards(3),
        )
        with pytest.raises(pytest.fail.Exception):
            runner.execute_test_case_sync("T")
        assert press.tried == ["//v0", "//v1", "//v2"]
        kw_fail = next(r for r in events.records() if r["entity_type"] == "keyword" and r["status"] == FAIL)
        assert kw_fail["code"] == "X0201"
        assert kw_fail["extra"] == NOT_FOUND

    def test_dry_run_validates_params_and_missing_keyword(self, monkeypatch):
        called = []

        def press(element):
            called.append(element)

        runner, events = _pytest_setup(
            monkeypatch,
            {"Good": ["GoodM"], "BadArgs": ["BadM"], "MissingVar": ["MissingM"], "Unknown": ["UnknownM"]},
            {
                "GoodM": [("Press Element", ["${card}"])],
                "BadM": [("Press Element", [])],
                "MissingM": [("Press Element", ["${missing}"])],
                "UnknownM": [("Bogus Step", [])],
            },
            {"press_element": press},
            cards(1),
        )
        assert runner.execute_test_case_sync("Good", dry_run=True).status == "PASS"
        assert called == []
        with pytest.raises(pytest.fail.Exception):
            runner.execute_test_case_sync("BadArgs", dry_run=True)
        with pytest.raises(pytest.fail.Exception):
            runner.execute_test_case_sync("MissingVar", dry_run=True)
        with pytest.raises(pytest.fail.Exception):
            runner.execute_test_case_sync("Unknown", dry_run=True)
        kw_events = [r for r in events.records() if r["entity_type"] == "keyword"]
        assert [(r["status"], r["code"]) for r in kw_events] == [
            (PASS, None), (FAIL, "E0403"), (FAIL, "E0201"), (FAIL, "E0402"),
        ]

    def test_dry_run_validation_orders_lookup_binding_nested_vars_and_restores_elements(self, monkeypatch):
        called = []

        def read_text(element):
            called.append(element)
            return element

        def define_var(target, value):
            called.append((target, value))

        define_var._defined_variables = (
            lambda params: [params[0].removeprefix("${").removesuffix("}")] if params else []
        )
        define_var._raw_param_indices = {0}

        runner, events = _pytest_setup(
            monkeypatch,
            {
                "InvalidStore": ["InvalidStoreM"],
                "ScopedDef": ["ScopedDefM"],
                "InvalidDef": ["InvalidDefM"],
                "Scoped": ["ScopedM"],
                "UnknownWithMissing": ["UnknownMissingM"],
                "NestedMissing": ["NestedMissingM"],
            },
            {
                "InvalidStoreM": [("Read Text", ["store_as=leaked"])],
                "ScopedDefM": [("Define Var", ["${valid_var}", "hello"]), ("Read Text", ["${valid_var}"])],
                "InvalidDefM": [("Define Var", ["${broken}"])],
                "ScopedM": [("Read Text", ["${card}", "store_as=temp"]), ("Read Text", ["${temp}"])],
                "UnknownMissingM": [("Missing Keyword", ["${missing}"])],
                "NestedMissingM": [("Read Text", ["${outer}"])],
            },
            {"read_text": read_text, "define_var": define_var},
            elements(card=["//v0"], outer=["${missing_inner}"]),
        )
        with pytest.raises(pytest.fail.Exception):
            runner.execute_test_case_sync("InvalidStore", dry_run=True)
        assert runner.elements.get_element("leaked") is None

        assert runner.execute_test_case_sync("ScopedDef", dry_run=True).status == "PASS"
        assert runner.elements.get_element("valid_var") is None

        with pytest.raises(pytest.fail.Exception):
            runner.execute_test_case_sync("InvalidDef", dry_run=True)
        assert runner.elements.get_element("broken") is None

        assert runner.execute_test_case_sync("Scoped", dry_run=True).status == "PASS"
        assert runner.elements.get_element("temp") is None

        with pytest.raises(pytest.fail.Exception):
            runner.execute_test_case_sync("UnknownWithMissing", dry_run=True)
        with pytest.raises(pytest.fail.Exception):
            runner.execute_test_case_sync("NestedMissing", dry_run=True)

        assert called == []
        kw_fails = [r for r in events.records() if r["entity_type"] == "keyword" and r["status"] == FAIL]
        assert [r["code"] for r in kw_fails] == ["E0403", "E0403", "E0402", "E0201"]

    def test_failed_keyword_emits_fail_before_popup_and_survives_popup_error(self, monkeypatch):
        def failing_step():
            test_context.popup_run.get().events.append(
                {"type": "popup", "verdict": "limit", "rule": "Rate Us", "code": "E0407"}
            )
            raise OpticsError(Code.E0407, message="Popup stopped step")

        runner, events = _pytest_setup(
            monkeypatch,
            {"T": ["M"]},
            {"M": [("Failing Step", [])]},
            {"failing_step": failing_step},
        )
        popup_attempts = []

        class _FlakyPopupSubscriber:
            async def on_event(self, event):
                if event.entity_type == "popup":
                    popup_attempts.append(event)
                    raise ValueError("popup subscriber failed")

        events.subscribers["flaky"] = _FlakyPopupSubscriber()
        with pytest.raises(pytest.fail.Exception, match="Popup stopped step"):
            runner.execute_test_case_sync("T")
        assert len(popup_attempts) == 1
        assert [(r["entity_type"], r["status"], r["code"]) for r in events.records()] == [
            ("test_case", RUNNING, None),
            ("module", RUNNING, None),
            ("keyword", RUNNING, None),
            ("keyword", FAIL, "E0407"),
            ("popup", FAIL, "E0407"),
            ("module", FAIL, "E0407"),
            ("test_case", FAIL, "E0407"),
        ]

    def test_failed_keyword_records_keyword_fail_before_popup_events(self, monkeypatch):
        def failing_step():
            test_context.popup_run.get().events.append(
                {"type": "popup", "verdict": "limit", "rule": "Rate Us", "code": "E0407"}
            )
            raise OpticsError(Code.E0407, message="Popup blocked")

        runner, events = _pytest_setup(
            monkeypatch,
            {"T": ["M"]},
            {"M": [("Failing Step", [])]},
            {"failing_step": failing_step},
        )
        with pytest.raises(pytest.fail.Exception, match="Popup blocked"):
            runner.execute_test_case_sync("T")
        assert [(r["entity_type"], r["status"], r["code"]) for r in events.records()] == [
            ("test_case", RUNNING, None),
            ("module", RUNNING, None),
            ("keyword", RUNNING, None),
            ("keyword", FAIL, "E0407"),
            ("popup", FAIL, "E0407"),
            ("module", FAIL, "E0407"),
            ("test_case", FAIL, "E0407"),
        ]

    def test_records_store_as_and_heal_metadata_with_element_refs(self, monkeypatch):
        class _Device:
            def __init__(self):
                self._heal = None

            def _pop_last_heal_info(self):
                heal, self._heal = self._heal, None
                return heal

            def read_and_heal(self, element):
                self._heal = {
                    "summary": "recovered press",
                    "suggested_steps": [{"keyword": "press_element", "params": [element]}],
                }
                return f"got:{element}"

        dev = _Device()
        runner, events = _pytest_setup(
            monkeypatch, {"T": ["M"]}, {"M": [("Read And Heal", ["${card}", "store_as=out"])]},
            {"read_and_heal": dev.read_and_heal}, cards(1),
        )
        assert runner.execute_test_case_sync("T").status == "PASS"
        kw_pass = next(r for r in events.records() if r["entity_type"] == "keyword" and r["status"] == PASS)
        assert json.loads(kw_pass["extra"]["stored"]) == {"out": "got://v0"}
        assert kw_pass["extra"]["healed"] == "true"
        assert json.loads(kw_pass["extra"]["heal_steps"]) == [{"keyword": "press_element", "params": ["${card}"]}]

    def test_resolve_param_parity_between_test_and_pytest_runners(self, monkeypatch):
        test_runner, _ = setup({"T": ["M"]}, {"M": []}, {}, cards(2))
        pytest_runner, _ = _pytest_setup(monkeypatch, {"T": ["M"]}, {"M": []}, {}, cards(2))
        assert test_runner.resolve_param("${card}") == "//v0"
        assert pytest_runner.resolve_param("${card}") == "//v0"
        assert pytest_runner.resolve_param("literal") == "literal"
        with pytest.raises(OpticsError) as exc_info:
            test_runner.resolve_param("${missing}")
        assert exc_info.value.code == Code.E0201
        with pytest.raises(pytest.fail.Exception, match="Variable 'missing' not found"):
            pytest_runner.resolve_param("${missing}")
