"""TestRunner on a session with no driver: the keywords are plain functions, the events are recorded."""
import asyncio

import pytest

from optics_framework.common import keyword_outcome
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.events import EntityType, EventManager, EventStatus, EventSubscriber
from optics_framework.common.execution import BatchExecutor
from optics_framework.common.ai_self_heal import HealRecord
from optics_framework.common.models import ModuleData
from optics_framework.common.popup_guard import PopupRun
from optics_framework.common.runner.printers import NullResultPrinter
from optics_framework.common.runner.test_runnner import TestRunner as _TestRunner
from optics_framework.helper.execute import build_linked_list
from tests.units.fakes import FakeSession, RecordingEvents, elements

RUNNING, PASS, FAIL, ERROR, NOT_RUN = (EventStatus.RUNNING, EventStatus.PASS, EventStatus.FAIL, EventStatus.ERROR,
                                       EventStatus.NOT_RUN)
SESSION = {"session_id": "s1"}
TEST = {**SESSION, "kind": "test"}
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


def setup(test_cases, modules, keyword_map, element_data=None, popup_run=None):
    events = RecordingEvents()
    runner = _TestRunner(FakeSession(test_cases, modules, element_data), keyword_map, NullResultPrinter(), events, popup_run=popup_run or PopupRun(), heals=HealRecord())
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
    async def test_a_failed_case_iterator_reports_health_for_completed_steps(self, driverless_session):
        def press_element(element):
            if element == "//v0":
                raise OpticsError(Code.E0201, message="miss")
            keyword_outcome.looked(object(), True)

        session = driverless_session(cards(2))
        session.modules = ModuleData(modules={"M": [("Press Element", ["${card}"])]})
        session.test_cases = build_linked_list({"T": ["M"]}, session.modules)
        events = RecordingEvents()
        runner = _TestRunner(session, {"press_element": press_element}, NullResultPrinter(), events,
                             popup_run=PopupRun(), heals=HealRecord())

        async def cases():
            yield session.test_cases
            raise RuntimeError("case feed stopped")

        executor = BatchExecutor(session.test_cases, events, cases())
        with pytest.raises(RuntimeError, match="case feed stopped"):
            await executor.execute(session, runner)
        event, = [event for event in events.events if event.entity_type == "execution"]
        assert event.status == FAIL
        assert "case feed stopped" in event.message
        assert "${card} passed on '//v1'" in event.extra["locator_health"]

    def test_an_interrupt_during_event_dispatch_still_delivers_locator_health(self, driverless_session):
        class InterruptOnSecondCase(EventSubscriber):
            def __init__(self):
                self.events = []

            async def on_event(self, event):
                self.events.append(event)
                if event.entity_type == EntityType.TEST_CASE and event.name == "Second" and event.status == RUNNING:
                    # Simulate SIGINT landing inside asyncio's event processor: asyncio.run cancels BatchExecutor.
                    raise KeyboardInterrupt

        def press_element(element):
            if element == "//v0":
                raise OpticsError(Code.E0201, message="miss")
            keyword_outcome.looked(object(), True)

        session = driverless_session(cards(2))
        session.modules = ModuleData(modules={"M": [("Press Element", ["${card}"])], "Hold": [("Wait", [])]})
        session.test_cases = build_linked_list({"First": ["M"], "Second": ["Hold"]}, session.modules)
        events = EventManager()
        subscriber = InterruptOnSecondCase()
        events.subscribe("pool", subscriber)
        runner = _TestRunner(session, {"press_element": press_element, "wait": lambda: None},
                             NullResultPrinter(), events, popup_run=PopupRun(), heals=HealRecord())
        executor = BatchExecutor(session.test_cases, events)

        async def run():
            events.start()
            try:
                await executor.execute(session, runner)
            finally:
                events.shutdown()

        coro = run()
        with pytest.raises(KeyboardInterrupt):
            asyncio.run(coro)
        execution, = [event for event in subscriber.events if event.entity_type == EntityType.EXECUTION]
        assert (execution.status, execution.code) == (ERROR, Code.E0706.value)
        assert "${card} passed on '//v1'" in execution.extra["locator_health"]

    async def test_drain_events_and_shutdown_bounds_hanging_inline_subscriber(self, monkeypatch):
        from optics_framework.common.events import Event
        from optics_framework.common.execution import ExecutionEngine
        from optics_framework.common.session_manager import SessionManager

        seen, finished = [], []

        class HangingSubscriber(EventSubscriber):
            async def on_event(self, event):
                seen.append(event.name)
                await asyncio.Future()
                finished.append(event.name)

        monkeypatch.setenv("OPTICS_EVENT_DRAIN_TIMEOUT_S", "0.1")
        engine = ExecutionEngine(SessionManager())
        events = EventManager()
        events.subscribe("hang", HangingSubscriber())
        await events.event_queue.put(Event(entity_type=EntityType.EXECUTION, entity_id="s1", name="Execution", status=ERROR))
        await engine._drain_events_and_shutdown(events)
        assert (seen, finished, events.event_queue.empty()) == (["Execution"], [], True)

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

    async def test_a_popup_that_stops_the_step(self):
        tried, popups = [], PopupRun()

        def press_element(element):
            tried.append(element)
            popups.events.append({"type": "popup", "verdict": "limit", "rule": "Rate Us", "code": "E0407"})
            raise OpticsError(Code.E0407, message="Popup 'Rate Us' came back too often")

        runner, events = setup({"T": ["M"]}, {"M": [("Launch App", []), ("Press Element", ["${card}"])]},
                               {"press_element": press_element, "launch_app": lambda: None}, cards(2), popups)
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

    async def test_a_popup_that_stops_the_run(self):
        popups = PopupRun()

        def log_in_elsewhere():
            popups.stop = "Another device is trying to log in"  # NOSONAR as the popup guard sets it
            raise OpticsError(Code.E0408, message="Popup 'Login elsewhere' ended the run")

        runner, events = setup({"A": ["Stop"], "B": ["Ok"], "Teardown": ["Ok"], "Suite Teardown": ["Ok"]},
                               {"Stop": [("Log In Elsewhere", [])], "Ok": [("Fine", [])]},
                               {"log_in_elsewhere": log_in_elsewhere, "fine": lambda: None}, popup_run=popups)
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
