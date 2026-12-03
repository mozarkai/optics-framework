"""Submit through the TUI input while a controller operation is held in flight."""
import asyncio
import threading
import subprocess
from types import SimpleNamespace

import pytest
from prompt_toolkit.keys import Keys

from optics_framework.helper import live_tui
from optics_framework.helper.live import ActionResult, ActionStatus, NLSummary, NLRunStatus, SaveConflictError

pytestmark = [pytest.mark.white_box, pytest.mark.usefixtures("pt_app_session")]


class Controller:
    def __init__(self):
        self.calls = []
        self.saved = True
        self.recorded = []
        self.started = asyncio.Event()
        self.release = threading.Event()
        self.loop = asyncio.get_running_loop()
        self.outcome = ActionStatus.PASS
        self.target = "first"
        self.record_result = False
        self.save_error = None
        self.saved_batches = []

    def _call(self, text):
        self.calls.append((text, self.target))
        if len(self.calls) == 1:
            self.loop.call_soon_threadsafe(self.started.set)
            if not self.release.wait(5):
                raise TimeoutError("test did not release the controller")

    def run_keyword(self, text):
        self._call(text)
        if self.outcome == "raise":
            raise RuntimeError("device disconnected")
        if self.record_result:
            self.recorded.append(text)
            self.saved = False
        return ActionResult(raw=text, status=self.outcome)

    def run_natural_language(self, text, on_step, aborted):
        self._call(f"ai: {text}")
        return NLSummary(
            instruction=text,
            status=NLRunStatus.ABORTED if aborted() else NLRunStatus.PASS,
            steps=0, elapsed=0, message="",
        )

    def capture_screenshot(self):
        self._call("screenshot")
        return "capture.png"

    def supports_device_switching(self):
        return True

    def list_devices(self):
        return [("second", "android")]

    def switch_device(self, serial, platform=None):
        self._call(f"device: {serial}")
        self.target = serial

    def active_target(self):
        return self.target

    active_platform = "android"

    @property
    def active_target_label(self):
        return self.target

    def element_names(self):
        return ["Login"]

    def element_first_locator(self, name):
        return "id=login"

    def natural_language_available(self):
        return True

    def save(self, test_case, module_name, *, allow_append=False):
        if self.save_error == "conflict" and not allow_append:
            raise SaveConflictError([("module", module_name)])
        if self.save_error == "disk":
            raise OSError("disk full")
        if self.save_error == "empty":
            raise ValueError("Nothing recorded to save")
        self.saved_batches.append(list(self.recorded))
        self.recorded.clear()
        self.saved = True
        return SimpleNamespace(
            appended_module=allow_append, appended_test_case=False,
            step_count=len(self.saved_batches[-1]), module_name=module_name,
            modules_path="modules.csv", test_case=test_case, test_cases_path="tests.csv",
            artifacts_path=None,
        )


class App:
    def __init__(self):
        self.tasks = []
        self.exited = False

    def create_background_task(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.append(task)
        return task

    def invalidate(self):
        pass

    def exit(self):
        self.exited = True

    async def finish(self):
        while self.tasks:
            await asyncio.wait_for(self.tasks.pop(0), 5)


def session(monkeypatch):
    controller = Controller()
    tui = live_tui.LiveTUI(controller)
    app = App()
    monkeypatch.setattr(live_tui, "get_app", lambda: app)
    return controller, tui, app


def submit(tui, text):
    tui.input_buffer.text = text
    tui._on_enter()


def press(tui, key):
    binding = tui.app.key_bindings.get_bindings_for_keys((key,))[-1]
    binding.handler(SimpleNamespace())


def messages(tui):
    return "\n".join(entry.message or entry.raw for entry in tui.entries)


def test_commands_keep_order_across_keywords_screenshots_modes_and_devices(monkeypatch):
    async def journey():
        ctrl, tui, app = session(monkeypatch)
        submit(tui, "launch_app")
        await asyncio.wait_for(ctrl.started.wait(), 5)
        try:
            submit(tui, "press_element Login")
            submit(tui, "/screenshot")
            press(tui, Keys.ControlN)
            submit(tui, "fill the form")
            press(tui, Keys.ControlN)
            submit(tui, "/device second")
            submit(tui, "press_element Submit")
            assert ctrl.calls == [("launch_app", "first")]
            assert "5 queued" in "".join(text for _, text in tui._render_status())
        finally:
            ctrl.release.set()
        await app.finish()
        assert ctrl.calls == [
            ("launch_app", "first"), ("press_element Login", "first"),
            ("screenshot", "first"), ("ai: fill the form", "first"),
            ("device: second", "first"), ("press_element Submit", "second"),
        ]
        assert " queued" not in "".join(text for _, text in tui._render_status())
    asyncio.run(journey())


@pytest.mark.parametrize("outcome", [ActionStatus.FAIL, "raise"])
def test_failure_discards_dependent_commands_and_accepts_new_work(monkeypatch, outcome):
    async def journey():
        ctrl, tui, app = session(monkeypatch)
        ctrl.outcome = outcome
        submit(tui, "launch_app")
        await asyncio.wait_for(ctrl.started.wait(), 5)
        submit(tui, "press_element Login")
        ctrl.release.set()
        await app.finish()
        assert ctrl.calls == [("launch_app", "first")]
        assert "Cleared 1 queued command" in messages(tui)
        ctrl.outcome = ActionStatus.PASS
        submit(tui, "launch_app")
        await app.finish()
        assert ctrl.calls == [("launch_app", "first"), ("launch_app", "first")]
    asyncio.run(journey())


@pytest.mark.parametrize("ai", [False, True])
def test_ctrl_c_clears_pending_work_without_exiting_or_overlapping_active_work(monkeypatch, ai):
    async def journey():
        ctrl, tui, app = session(monkeypatch)
        if ai:
            press(tui, Keys.ControlN)
        submit(tui, "first action")
        await asyncio.wait_for(ctrl.started.wait(), 5)
        try:
            submit(tui, "discard this")
            press(tui, Keys.ControlC)
            assert app.exited is False
            assert "Cleared 1 queued command" in messages(tui)
            if not ai:
                submit(tui, "new action")
            assert len(ctrl.calls) == 1
        finally:
            ctrl.release.set()
        await app.finish()
        expected = [("ai: first action" if ai else "first action", "first")]
        if not ai:
            expected.append(("new action", "first"))
        assert ctrl.calls == expected
        if ai:
            assert "aborted" in messages(tui)
    asyncio.run(journey())


@pytest.mark.parametrize("unsaved", [False, True])
def test_ctrl_c_quits_when_idle_and_preserves_unsaved_confirmation(monkeypatch, unsaved):
    async def journey():
        ctrl, tui, app = session(monkeypatch)
        if unsaved:
            ctrl.saved = False
            ctrl.recorded = ["launch_app"]
        press(tui, Keys.ControlC)
        if unsaved:
            assert app.exited is False
            assert "recorded step(s) are unsaved" in messages(tui)
            press(tui, Keys.ControlC)
        assert app.exited is True
        assert ctrl.calls == []
    asyncio.run(journey())


@pytest.mark.parametrize("popup", [True, False])
def test_idle_ctrl_c_closes_popup_or_list_before_quitting(monkeypatch, popup):
    async def journey():
        _, tui, app = session(monkeypatch)
        if popup:
            submit(tui, "/help")
        else:
            tui.open_overlay("Keywords", [("launch_app", "launch_app")], tui._pick_keyword)
        press(tui, Keys.ControlC)
        assert not tui.popup_active
        assert not tui.overlay_active
        assert app.exited is False
        press(tui, Keys.ControlC)
        assert app.exited is True
    asyncio.run(journey())


@pytest.mark.parametrize("command,title,content", [
    ("/help", "Help", "command reference"),
    ("/elements", "Elements", "id=login"),
])
@pytest.mark.parametrize("paused", [False, True])
def test_read_only_popups_open_without_waiting_for_queued_work(monkeypatch, command, title, content, paused):
    async def journey():
        ctrl, tui, app = session(monkeypatch)
        submit(tui, "first action")
        await asyncio.wait_for(ctrl.started.wait(), 5)
        try:
            if paused:
                submit(tui, "/save")
            submit(tui, "next action")
            if paused:
                ctrl.release.set()
                await app.finish()
            submit(tui, command)
            assert tui.popup_active
            assert tui.popup_title == title
            assert content in tui.popup_text
            assert "1 queued" in "".join(text for _, text in tui._render_status())
            assert ctrl.calls == [("first action", "first")]
            press(tui, Keys.Escape)
            if paused:
                submit(tui, "/save Login LoginSteps")
        finally:
            ctrl.release.set()
        await app.finish()
        assert ctrl.calls == [("first action", "first"), ("next action", "first")]
    asyncio.run(journey())


@pytest.mark.parametrize("quit_command,unsaved", [("/quit", False), ("ctrl-d", False), ("/quit", True)])
def test_quitting_waits_for_active_work_and_drops_the_queue(monkeypatch, quit_command, unsaved):
    async def journey():
        ctrl, tui, app = session(monkeypatch)
        ctrl.record_result = unsaved
        submit(tui, "launch_app")
        await asyncio.wait_for(ctrl.started.wait(), 5)
        try:
            submit(tui, "discard this")
            if quit_command == "ctrl-d":
                press(tui, Keys.ControlD)
            else:
                submit(tui, quit_command)
            submit(tui, "also discard this")
            assert app.exited is False
        finally:
            ctrl.release.set()
        await app.finish()
        if unsaved:
            assert app.exited is False
            assert "recorded step(s) are unsaved" in messages(tui)
            submit(tui, "/quit")
        assert app.exited is True
        assert ctrl.calls == [("launch_app", "first")]
    asyncio.run(journey())


@pytest.mark.parametrize("initial_failure", [True, False])
def test_monitor_handles_new_connections_after_startup(monkeypatch, initial_failure):
    async def journey():
        ctrl, tui, app = session(monkeypatch)
        first_poll = ["first", "second"]
        polls = iter([first_poll, ["first", "second"], ["first", "second"]])

        def devices():
            result = next(polls, None)
            if result is None:
                raise asyncio.CancelledError
            if initial_failure and result is first_poll:
                raise subprocess.TimeoutExpired("adb", 10)
            return result

        ctrl.list_android_devices = devices
        ctrl.supports_adb_hotplug = lambda: True
        switches = []
        monkeypatch.setattr(tui, "_auto_init_device", lambda serial, app: switches.append(serial))
        sleep = asyncio.sleep
        monkeypatch.setattr(asyncio, "sleep", lambda seconds: sleep(0))
        tui._start_device_monitor()
        with pytest.raises(asyncio.CancelledError):
            await app.finish()
        assert switches == (["second"] if initial_failure else [])

    asyncio.run(journey())


@pytest.mark.parametrize("cancel", [False, True])
def test_hotplug_switch_reserves_the_device_until_it_finishes(monkeypatch, cancel):
    async def journey():
        ctrl, tui, app = session(monkeypatch)
        tui._auto_init_device("second", app)
        await asyncio.wait_for(ctrl.started.wait(), 5)
        try:
            submit(tui, "press_element Login")
            if cancel:
                press(tui, Keys.ControlC)
                submit(tui, "press_element Retry")
            assert ctrl.calls == [("device: second", "first")]
        finally:
            ctrl.release.set()
        await app.finish()
        expected = [
            ("device: second", "first"), ("launch_app", "second"),
            ("press_element Retry" if cancel else "press_element Login", "second"),
        ]
        assert ctrl.calls == expected
    asyncio.run(journey())


@pytest.mark.parametrize("unsaved", [False, True])
def test_quit_during_hotplug_launches_only_if_session_stays_open(monkeypatch, unsaved):
    async def journey():
        ctrl, tui, app = session(monkeypatch)
        if unsaved:
            ctrl.saved = False
            ctrl.recorded = ["previous action"]
        tui._auto_init_device("second", app)
        await asyncio.wait_for(ctrl.started.wait(), 5)
        try:
            submit(tui, "discard this")
            submit(tui, "/quit")
            assert app.exited is False
        finally:
            ctrl.release.set()
        await app.finish()
        expected = [("device: second", "first")]
        if unsaved:
            assert app.exited is False
            assert "recorded step(s) are unsaved" in messages(tui)
            expected.append(("launch_app", "second"))
            assert ctrl.calls == expected
            submit(tui, "press_element Login")
            await app.finish()
            expected.append(("press_element Login", "second"))
        else:
            assert app.exited is True
        assert ctrl.calls == expected
    asyncio.run(journey())


@pytest.mark.parametrize("initializing", [False, True])
def test_hotplug_while_busy_notifies_without_switching_later(monkeypatch, initializing):
    async def journey():
        ctrl, tui, app = session(monkeypatch)
        if initializing:
            tui._handle_connected_devices(["second", "third"], app)
        else:
            submit(tui, "first action")
        await asyncio.wait_for(ctrl.started.wait(), 5)
        try:
            submit(tui, "press_element Login")
            tui._handle_connected_devices(["second", "third"] if initializing else ["third"], app)
        finally:
            ctrl.release.set()
        await app.finish()
        expected = (
            [("device: second", "first"), ("launch_app", "second"), ("press_element Login", "second")]
            if initializing else [("first action", "first"), ("press_element Login", "first")]
        )
        assert ctrl.calls == expected
        notice = "New device detected: third — run /device to switch when ready"
        assert messages(tui).count(notice) == 1
        tui._handle_connected_devices(["second", "third"] if initializing else ["third"], app)
        await app.finish()
        assert ctrl.calls == expected
        assert messages(tui).count(notice) == 1
        submit(tui, "/device third")
        await app.finish()
        assert ctrl.calls == expected + [("device: third", "second" if initializing else "first")]
    asyncio.run(journey())



def test_full_queue_reports_rejection_without_losing_accepted_commands(monkeypatch):
    async def journey():
        ctrl, tui, app = session(monkeypatch)
        submit(tui, "launch_app")
        await asyncio.wait_for(ctrl.started.wait(), 5)
        try:
            for i in range(20):
                submit(tui, f"command {i}")
            submit(tui, "overflow")
            assert "Queue full" in messages(tui)
        finally:
            ctrl.release.set()
        await app.finish()
        assert [text for text, _ in ctrl.calls] == ["launch_app", *[f"command {i}" for i in range(20)]]
    asyncio.run(journey())


@pytest.mark.parametrize("operation", ["keyword", "ai", "screenshot", "device"])
def test_background_cancellation_clears_queue_without_starting_another_operation(monkeypatch, operation):
    async def journey():
        ctrl, tui, app = session(monkeypatch)
        if operation == "ai":
            press(tui, Keys.ControlN)
        command = {"screenshot": "/screenshot", "device": "/device second"}.get(operation, "first action")
        submit(tui, command)
        await asyncio.wait_for(ctrl.started.wait(), 5)
        try:
            submit(tui, "discard this")
            task = app.tasks.pop(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert "Cleared 1 queued command" in messages(tui)
            assert " queued" not in "".join(text for _, text in tui._render_status())
            submit(tui, "do not start during shutdown")
            assert app.tasks == []
            assert len(ctrl.calls) == 1
        finally:
            ctrl.release.set()
            await app.finish()
    asyncio.run(journey())


@pytest.mark.parametrize("choice", ["select", "escape", "ctrl-c"])
def test_device_picker_holds_following_commands_until_selection(monkeypatch, choice):
    async def journey():
        ctrl, tui, app = session(monkeypatch)
        submit(tui, "first action")
        await asyncio.wait_for(ctrl.started.wait(), 5)
        submit(tui, "/device")
        submit(tui, "press_element Submit")
        ctrl.release.set()
        await app.finish()
        assert ctrl.calls == [("first action", "first")]
        if choice == "select":
            assert tui.overlay_active
            tui._on_overlay_enter()
        elif choice == "escape":
            press(tui, Keys.Escape)
        elif choice == "ctrl-c":
            press(tui, Keys.ControlC)
        await app.finish()
        assert not tui.overlay_active
        if choice == "select":
            assert ctrl.calls == [
                ("first action", "first"), ("device: second", "first"),
                ("press_element Submit", "second"),
            ]
        else:
            assert ctrl.calls == [("first action", "first")]
        assert " queued" not in "".join(text for _, text in tui._render_status())
    asyncio.run(journey())


@pytest.mark.parametrize("unsupported", [False, True])
def test_unavailable_device_picker_preserves_following_commands(monkeypatch, unsupported):
    async def journey():
        ctrl, tui, app = session(monkeypatch)
        if unsupported:
            ctrl.supports_device_switching = lambda: False
            ctrl.driver_type = "playwright"
        else:
            ctrl.list_devices = lambda: []
        submit(tui, "first action")
        await asyncio.wait_for(ctrl.started.wait(), 5)
        try:
            submit(tui, "/device")
            submit(tui, "press_element Submit")
        finally:
            ctrl.release.set()
        await app.finish()
        assert ctrl.calls == [("first action", "first"), ("press_element Submit", "first")]
        expected_message = "Device switching is available for Appium sessions only" if unsupported else "No connected devices found"
        assert expected_message in messages(tui)
        assert "Cleared" not in messages(tui)
        assert not tui.overlay_active
    asyncio.run(journey())


@pytest.mark.parametrize("failure", ["disk", "conflict", "usage"])
@pytest.mark.parametrize("resolve", ["retry", "cancel"])
def test_failed_save_pauses_until_retry_or_cancellation_without_mixing_recordings(monkeypatch, failure, resolve):
    async def journey():
        ctrl, tui, app = session(monkeypatch)
        ctrl.record_result = True
        ctrl.save_error = failure
        submit(tui, "login action")
        await asyncio.wait_for(ctrl.started.wait(), 5)
        submit(tui, "/save" if failure == "usage" else "/save Login LoginSteps")
        submit(tui, "checkout action")
        ctrl.release.set()
        await app.finish()
        assert ctrl.calls == [("login action", "first")]
        assert ctrl.recorded == ["login action"]
        assert "paused: save" in "".join(text for _, text in tui._render_status())
        if resolve == "retry":
            if failure == "disk":
                ctrl.save_error = None
            submit(tui, "/save Login LoginSteps")
            await app.finish()
            assert ctrl.saved_batches == [["login action"]]
            assert ctrl.recorded == ["checkout action"]
        else:
            press(tui, Keys.ControlC)
            await app.finish()
            assert ctrl.recorded == ["login action"]
            assert ctrl.saved_batches == []
        assert " queued" not in "".join(text for _, text in tui._render_status())
        assert "paused:" not in "".join(text for _, text in tui._render_status())
    asyncio.run(journey())


@pytest.mark.parametrize("failure", ["disk", "conflict", "usage", "empty"])
def test_idle_save_failure_does_not_block_the_next_command(monkeypatch, failure):
    async def journey():
        ctrl, tui, app = session(monkeypatch)
        ctrl.save_error = failure
        submit(tui, "/save" if failure == "usage" else "/save Login LoginSteps")
        assert "Queue paused" not in messages(tui)
        ctrl.release.set()
        submit(tui, "launch_app")
        await app.finish()
        assert ctrl.calls == [("launch_app", "first")]
        assert app.exited is False
    asyncio.run(journey())
