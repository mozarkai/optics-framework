from __future__ import annotations

import threading
from typing import Callable, List, Optional, Tuple

import pytest
from textual.widgets import Input, Label, OptionList, Static

from optics_framework.helper.live import (
    ActionResult,
    ActionStatus,
    NLRunStatus,
    NLStep,
    NLStepKind,
    NLSummary,
)
from optics_framework.helper.live_tui import LiveTUI

pytestmark = pytest.mark.white_box


class _FakeController:
    """Minimal controller double for headless Textual Pilot tests."""

    def __init__(
        self,
        *,
        nl_available: bool = True,
        switchable: bool = False,
        devices: Optional[List[Tuple[str, str]]] = None,
    ) -> None:
        self.driver_type = "appium" if switchable else "playwright"
        self.live_log_path: Optional[str] = "/tmp/optics_live_test.log"
        self.saved = True
        self.recorded: List[Tuple[str, List[str]]] = []
        self._nl_available = nl_available
        self._switchable = switchable
        self._devices = devices or []
        self._target = "emulator-5554" if switchable else "playwright:chromium"
        self.executed_keywords: List[str] = []
        self.switched_devices: List[str] = []
        self.nl_aborted = False
        self.nl_started = threading.Event()
        self.nl_release = threading.Event()

    def active_target(self) -> str:
        return self._target

    def keyword_names(self) -> List[str]:
        return ["enter_text", "launch_app", "press_element"]

    def keyword_signature(self, keyword: str) -> Optional[str]:
        sigs = {
            "launch_app": "launch_app",
            "press_element": "press_element <element> [index]",
            "enter_text": "enter_text <element> <text>",
        }
        return sigs.get(keyword)

    def element_names(self) -> List[str]:
        return ["login_btn", "username"]

    def element_first_locator(self, name: str) -> Optional[str]:
        return {"login_btn": "//button[@id='login']", "username": "id:user"}.get(name)

    def run_keyword(self, raw: str) -> ActionResult:
        self.executed_keywords.append(raw)
        if raw.startswith("fail_me"):
            return ActionResult(raw=raw, status=ActionStatus.FAIL, elapsed=0.12, message="boom")
        return ActionResult(
            raw=raw,
            status=ActionStatus.PASS,
            elapsed=0.05,
            strategy="XPathStrategy",
        )

    def natural_language_available(self) -> bool:
        return self._nl_available

    def run_natural_language(
        self,
        instruction: str,
        on_step: Callable[[NLStep], None],
        abort_check: Callable[[], bool],
    ) -> NLSummary:
        self.nl_started.set()
        self.nl_release.wait(timeout=5)
        on_step(NLStep(kind=NLStepKind.THINKING, text="Looking at screen"))
        on_step(
            NLStep(
                kind=NLStepKind.KEYWORD,
                text="press_element ${login_btn}",
                result=ActionResult(
                    raw="press_element ${login_btn}",
                    status=ActionStatus.PASS,
                    elapsed=0.02,
                ),
            )
        )
        self.nl_aborted = abort_check()
        return NLSummary(
            instruction=instruction,
            status=NLRunStatus.ABORTED if self.nl_aborted else NLRunStatus.PASS,
            steps=1,
            elapsed=0.25,
            message="done",
        )

    def supports_device_switching(self) -> bool:
        return self._switchable

    def list_devices(self) -> List[Tuple[str, str]]:
        return list(self._devices)

    def switch_device(self, serial: str) -> None:
        self.switched_devices.append(serial)
        self._target = serial

    def supports_adb_hotplug(self) -> bool:
        return False

    def list_android_devices(self) -> List[str]:
        return []

    def capture_screenshot(self) -> str:
        return "/tmp/shot.png"


def _history_text(tui: LiveTUI) -> str:
    return "\n".join(
        str(widget.render())
        for widget in tui.screen_stack[0].query(".history-entry")
    )


class TestStartupAndSubmission:
    async def test_startup_runs_launch_app_and_renders_status_and_entries(self):
        ctrl = _FakeController()
        tui = LiveTUI(ctrl)

        async with tui.run_test(size=(100, 30)) as pilot:
            await tui.workers.wait_for_complete()
            await pilot.pause()

            status = str(tui.query_one("#status-bar", Static).render())
            assert "playwright:chromium" in status
            assert "rec ●" in status
            assert ctrl.executed_keywords == ["launch_app"]

            await pilot.press(*"fail_me", "enter")
            await tui.workers.wait_for_complete()
            await pilot.pause()

            rendered = _history_text(tui)
            assert "Session log: /tmp/optics_live_test.log" in rendered
            assert "launch_app" in rendered
            assert "fail_me" in rendered
            assert "boom" in rendered


class TestInputHistoryCompletionAndGhost:
    async def test_history_recall_and_tab_completion_and_right_arrow_ghost(self):
        ctrl = _FakeController()
        tui = LiveTUI(ctrl)

        async with tui.run_test(size=(100, 30)) as pilot:
            await tui.workers.wait_for_complete()
            await pilot.pause()

            inp = tui.query_one("#command-input", Input)
            await pilot.press(*"press_element ${log")
            await pilot.pause()

            completions = tui.query_one("#completions", OptionList)
            assert completions.display is True

            await pilot.press("tab", "enter")
            await pilot.pause()
            assert inp.value == "press_element ${login_btn}"
            assert completions.display is False

            # Right arrow at end-of-line must not insert ghost signature hints.
            await pilot.press("space")
            await pilot.pause()
            await pilot.press("right")
            await pilot.pause()
            assert inp.value == "press_element ${login_btn} "
            assert "<element>" not in inp.value

            # Submit, then recall via Up/Down.
            await pilot.press("enter")
            await tui.workers.wait_for_complete()
            await pilot.pause()
            assert inp.value == ""

            await pilot.press("up")
            await pilot.pause()
            assert inp.value == "press_element ${login_btn} "

            await pilot.press("down")
            await pilot.pause()
            assert inp.value == ""

    async def test_shift_tab_cycles_keyword_completions(self):
        ctrl = _FakeController()
        tui = LiveTUI(ctrl)

        async with tui.run_test(size=(100, 30)) as pilot:
            await tui.workers.wait_for_complete()
            await pilot.pause()

            inp = tui.query_one("#command-input", Input)
            await pilot.press("e")
            await pilot.pause()
            await pilot.press("tab", "shift+tab", "enter")
            await pilot.pause()
            assert inp.value == "enter_text"


class TestNaturalLanguageMode:
    async def test_ctrl_n_toggles_nl_mode_and_renders_steps(self):
        ctrl = _FakeController()
        ctrl.nl_release.set()
        tui = LiveTUI(ctrl)

        async with tui.run_test(size=(100, 30)) as pilot:
            await tui.workers.wait_for_complete()
            await pilot.pause()

            await pilot.press("ctrl+n")
            await pilot.pause()
            assert str(tui.query_one("#input-prefix", Label).render()) == "ai › "
            assert "AI ●" in str(tui.query_one("#status-bar", Static).render())

            # Keyword completion stays suppressed in NL mode.
            await pilot.press(*"press")
            await pilot.pause()
            assert tui.query_one("#completions", OptionList).display is False

            await pilot.press(*" the login button", "enter")
            await tui.workers.wait_for_complete()
            await pilot.pause()

            rendered = _history_text(tui)
            assert "[ai] press the login button" in rendered
            assert "thinking: Looking at screen" in rendered
            assert "press_element ${login_btn}" in rendered

    async def test_ctrl_x_aborts_active_nl_run(self):
        ctrl = _FakeController()
        tui = LiveTUI(ctrl)

        async with tui.run_test(size=(100, 30)) as pilot:
            await tui.workers.wait_for_complete()
            await pilot.pause()

            await pilot.press("ctrl+n")
            await pilot.press(*"click login", "enter")
            await pilot.pause()
            assert ctrl.nl_started.wait(timeout=2)

            await pilot.press("ctrl+x")
            await pilot.pause()
            ctrl.nl_release.set()
            await tui.workers.wait_for_complete()
            await pilot.pause()

            assert ctrl.nl_aborted is True
            assert "aborted" in _history_text(tui)


class TestOverlaysAndPopups:
    async def test_ctrl_k_keyword_browser_picks_keyword_into_input(self):
        ctrl = _FakeController()
        tui = LiveTUI(ctrl)

        async with tui.run_test(size=(100, 30)) as pilot:
            await tui.workers.wait_for_complete()
            await pilot.pause()

            await pilot.press("ctrl+k")
            await pilot.pause()
            assert len(tui.screen_stack) == 2

            await pilot.press("down", "enter")
            await pilot.pause()
            assert len(tui.screen_stack) == 1
            assert tui.query_one("#command-input", Input).value == "launch_app "

    async def test_elements_popup_and_escape_dismiss(self):
        ctrl = _FakeController()
        tui = LiveTUI(ctrl)

        async with tui.run_test(size=(100, 30)) as pilot:
            await tui.workers.wait_for_complete()
            await pilot.pause()

            await pilot.press(*"/elements", "enter")
            await pilot.pause()
            assert len(tui.screen_stack) == 2
            assert "login_btn" in str(tui.screen.query_one("#popup-body").render())

            await pilot.press("escape")
            await pilot.pause()
            assert len(tui.screen_stack) == 1

    async def test_device_picker_switches_selected_device(self):
        ctrl = _FakeController(
            switchable=True,
            devices=[("emulator-5554", "android"), ("PIXEL_9", "android")],
        )
        tui = LiveTUI(ctrl)

        async with tui.run_test(size=(100, 30)) as pilot:
            await tui.workers.wait_for_complete()
            await pilot.pause()

            await pilot.press(*"/device", "enter")
            await pilot.pause()
            assert len(tui.screen_stack) == 2

            await pilot.press("down", "enter")
            await pilot.pause()
            assert len(tui.screen_stack) == 1
            assert ctrl.switched_devices == ["PIXEL_9"]
            assert "PIXEL_9" in str(tui.query_one("#status-bar", Static).render())


class TestQuitConfirmation:
    async def test_ctrl_c_requires_confirmation_when_unsaved_steps_exist(self):
        ctrl = _FakeController()
        ctrl.saved = False
        ctrl.recorded = [("press_element", ["${login_btn}"])]
        tui = LiveTUI(ctrl)

        async with tui.run_test(size=(100, 30)) as pilot:
            await tui.workers.wait_for_complete()
            await pilot.pause()

            await pilot.press("ctrl+c")
            await pilot.pause()
            assert tui.is_running is True
            assert "1 recorded step(s) are unsaved" in _history_text(tui)

            await pilot.press("ctrl+c")
            await pilot.pause()
            assert tui.is_running is False
