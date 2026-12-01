"""optics live queues the commands typed while one runs, and runs them in order once it is done."""
import asyncio
import threading
import time

import pytest

from optics_framework.helper import live_tui
from optics_framework.helper.live import ActionResult, ActionStatus

pytestmark = [pytest.mark.white_box, pytest.mark.usefixtures("pt_app_session")]

WAIT_S = 5


class _App:
    rows, columns = 40, 100

    def __init__(self):
        self.exited = False

    def create_background_task(self, coroutine):
        return asyncio.get_running_loop().create_task(coroutine)

    def invalidate(self):
        pass

    def exit(self):
        self.exited = True


class _Controller:
    """A session whose keywords wait at a gate each, so a test decides when a command ends."""

    saved, recorded = True, []

    def __init__(self):
        self.calls = []
        self.gates = {}
        self.outcomes = {}

    def gate(self, text):
        return self.gates.setdefault(text, threading.Event())

    def run_keyword(self, text):
        self.calls.append(text)
        self.gate(text).wait(WAIT_S)
        return ActionResult(raw=text, status=self.outcomes.get(text, ActionStatus.PASS))

    def run_natural_language(self, instruction, on_step, should_abort):
        raise AssertionError("a keyword line was run as an instruction")

    def capture_screenshot(self):
        self.calls.append("/screenshot")
        return "shot.png"

    def natural_language_available(self):
        return True

    def active_target(self):
        return "phone"


@pytest.fixture
def tui(monkeypatch):
    controller = _Controller()
    live = live_tui.LiveTUI(controller)
    app = _App()
    monkeypatch.setattr(live_tui, "get_app", lambda: app)
    live.app_stub = app
    yield live
    for gate in controller.gates.values():
        gate.set()


async def until(condition):
    deadline = time.monotonic() + WAIT_S
    while not condition():
        assert time.monotonic() < deadline, "the condition never became true"
        await asyncio.sleep(0.01)


def statuses(tui):
    return [entry.status for entry in tui.entries]


def messages(tui):
    return [entry.raw for entry in tui.entries if entry.status == ActionStatus.INFO]


def status_bar(tui):
    return "".join(text for _style, text in tui._render_status())


async def test_commands_sent_while_one_runs_wait_and_then_run_in_order(tui):
    controller = tui.controller
    tui._submit("first")
    tui._submit("second")
    tui._submit("third")

    assert statuses(tui) == ["RUNNING", "QUEUED", "QUEUED"]
    assert "2 queued" in status_bar(tui)
    assert not any("Busy" in message for message in messages(tui))

    for text in ("first", "second", "third"):
        controller.gate(text).set()
    await until(lambda: statuses(tui) == ["PASS", "PASS", "PASS"])

    assert controller.calls == ["first", "second", "third"]
    assert "queued" not in status_bar(tui)


async def test_a_command_that_fails_does_not_stop_the_ones_behind_it(tui):
    controller = tui.controller
    controller.outcomes["first"] = ActionStatus.FAIL
    tui._submit("first")
    tui._submit("second")

    controller.gate("first").set()
    controller.gate("second").set()
    await until(lambda: statuses(tui) == ["FAIL", "PASS"])

    assert controller.calls == ["first", "second"]


async def test_a_queued_screenshot_runs_after_the_keyword_before_it(tui):
    controller = tui.controller
    tui._submit("first")
    tui._submit("/screenshot")

    controller.gate("first").set()
    await until(lambda: controller.calls == ["first", "/screenshot"])
    await until(lambda: not tui._busy)

    assert statuses(tui) == ["PASS", "INFO"]


async def test_ctrl_c_clears_the_queue_and_a_second_one_quits(tui):
    controller = tui.controller
    tui._submit("first")
    tui._submit("second")
    tui._submit("third")

    tui._on_interrupt()

    assert (statuses(tui), tui.app_stub.exited) == (["RUNNING", "INFO"], False)
    assert "2" in messages(tui)[-1]
    assert "queued" not in status_bar(tui)

    controller.gate("first").set()
    await until(lambda: "PASS" in statuses(tui))
    await until(lambda: not tui._busy)
    assert controller.calls == ["first"]

    tui._on_interrupt()
    assert tui.app_stub.exited is True


async def test_a_full_queue_refuses_the_next_command(tui, monkeypatch):
    monkeypatch.setattr(live_tui, "_QUEUE_LIMIT", 2)
    controller = tui.controller
    for text in ("first", "second", "third", "fourth"):
        tui._submit(text)

    assert statuses(tui) == ["RUNNING", "QUEUED", "QUEUED", "INFO"]
    assert "full" in messages(tui)[-1]

    for text in ("first", "second", "third", "fourth"):
        controller.gate(text).set()
    await until(lambda: controller.calls == ["first", "second", "third"])


async def test_a_queued_line_keeps_the_mode_it_was_typed_in(tui):
    controller = tui.controller
    tui._submit("first")
    tui._submit("second")
    tui._toggle_nl_mode()

    controller.gate("first").set()
    controller.gate("second").set()
    await until(lambda: [e.status for e in tui.entries if e.raw in ("first", "second")] == ["PASS", "PASS"])

    assert controller.calls == ["first", "second"]


async def test_help_and_quit_are_not_queued_behind_a_running_command(tui):
    tui._submit("first")

    tui._submit("/help")
    assert (tui.popup_active, statuses(tui)) == (True, ["RUNNING"])

    tui._submit("quit")
    assert tui.app_stub.exited is True

    tui.controller.gate("first").set()
    await until(lambda: not tui._busy)
