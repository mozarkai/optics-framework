"""Gesture support and E0105 refusals across Appium (mobile/desktop/TV), Playwright, Selenium and BLE."""
from __future__ import annotations

import pytest
from selenium.webdriver.remote.command import Command

from optics_framework.common.error import Code, OpticsError
from optics_framework.engines.drivers.appium import Appium
from optics_framework.engines.drivers.ble import BLEDriver
from optics_framework.engines.drivers.playwright import Playwright
from optics_framework.engines.drivers.selenium import SeleniumDriver


class _RecordingW3CDriver:
    """Fake WebDriver recording every W3C actions payload passed to ``execute``."""

    def __init__(self) -> None:
        self.payloads: list[dict] = []

    def execute(self, command: str, params: dict | None = None) -> None:
        if command == Command.W3C_ACTIONS and params is not None:
            self.payloads.append(params)


class _RecordingEventSDK:
    def __init__(self) -> None:
        self.events: list[str] = []

    def get_current_time_for_events(self) -> str:
        return "2026-01-01T00:00:00"

    def capture_event(self, event_name: str) -> None:
        self.events.append(event_name)

    def capture_event_with_time_input(self, event_name: str, _ts: str) -> None:
        self.events.append(event_name)


def _appium(platform_name: str) -> tuple[Appium, _RecordingW3CDriver, _RecordingEventSDK]:
    sdk = _RecordingEventSDK()
    driver = Appium(
        {"url": "http://127.0.0.1:4723", "capabilities": {"platformName": platform_name}},
        event_sdk=sdk,  # type: ignore[arg-type]
    )
    fake = _RecordingW3CDriver()
    driver.driver = fake  # type: ignore[assignment]
    return driver, fake, sdk


class TestAppiumGestures:
    @pytest.mark.parametrize("platform", ["Android", "iOS"])
    def test_mobile_long_press_builds_touch_hold_actions(self, platform):
        driver, fake, sdk = _appium(platform)
        driver.long_press_coordinates(120, 340, duration_ms=1200, event_name="held")

        assert len(fake.payloads) == 1
        [chain] = fake.payloads[0]["actions"]
        assert chain["parameters"] == {"pointerType": "touch"}
        assert chain["actions"] == [
            {"type": "pointerMove", "duration": 0, "x": 120, "y": 340, "origin": "viewport"},
            {"type": "pointerDown", "duration": 0, "button": 0},
            {"type": "pause", "duration": 1200},
            {"type": "pointerUp", "duration": 0, "button": 0},
        ]
        assert sdk.events == ["held"]

    @pytest.mark.parametrize("platform", ["Android", "iOS"])
    def test_mobile_drag_builds_touch_move_over_duration(self, platform):
        driver, fake, sdk = _appium(platform)
        driver.drag_coordinates(10, 20, 300, 400, duration_ms=750, event_name="dragged")

        assert len(fake.payloads) == 1
        [chain] = fake.payloads[0]["actions"]
        assert chain["parameters"] == {"pointerType": "touch"}
        assert chain["actions"] == [
            {"type": "pointerMove", "duration": 0, "x": 10, "y": 20, "origin": "viewport"},
            {"type": "pointerDown", "duration": 0, "button": 0},
            {"type": "pause", "duration": 100},
            {"type": "pointerMove", "duration": 750, "x": 300, "y": 400, "origin": "viewport"},
            {"type": "pointerUp", "duration": 0, "button": 0},
        ]
        assert sdk.events == ["dragged"]

    @pytest.mark.parametrize("platform", ["Mac", "Windows", "Linux"])
    def test_desktop_long_press_and_drag_use_mouse_pointer(self, platform):
        driver, fake, _ = _appium(platform)
        driver.long_press_coordinates(50, 60, duration_ms=500)
        driver.drag_coordinates(50, 60, 200, 220, duration_ms=400)

        assert len(fake.payloads) == 2
        assert fake.payloads[0]["actions"][0]["parameters"] == {"pointerType": "mouse"}
        assert fake.payloads[1]["actions"][0]["parameters"] == {"pointerType": "mouse"}

    def test_mobile_pinch_in_moves_two_fingers_toward_center(self):
        driver, fake, sdk = _appium("Android")
        driver.pinch_coordinates(500, 400, "in", 100, event_name="zoomed_out")

        assert len(fake.payloads) == 1
        fingers = fake.payloads[0]["actions"]
        assert len(fingers) == 2
        assert all(f["parameters"] == {"pointerType": "touch"} for f in fingers)
        f1_moves = [(a["x"], a["y"]) for a in fingers[0]["actions"] if a["type"] == "pointerMove"]
        f2_moves = [(a["x"], a["y"]) for a in fingers[1]["actions"] if a["type"] == "pointerMove"]
        assert f1_moves == [(400, 400), (480, 400)]
        assert f2_moves == [(600, 400), (520, 400)]
        assert sdk.events == ["zoomed_out"]

    def test_mobile_pinch_out_moves_two_fingers_away_from_center(self):
        driver, fake, _ = _appium("iOS")
        driver.pinch_coordinates(500, 400, "out", 80)

        fingers = fake.payloads[0]["actions"]
        f1_moves = [(a["x"], a["y"]) for a in fingers[0]["actions"] if a["type"] == "pointerMove"]
        f2_moves = [(a["x"], a["y"]) for a in fingers[1]["actions"] if a["type"] == "pointerMove"]
        assert f1_moves == [(480, 400), (420, 400)]
        assert f2_moves == [(520, 400), (580, 400)]

    def test_pinch_clamps_left_finger_to_non_negative_x(self):
        driver, fake, _ = _appium("Android")
        driver.pinch_coordinates(20, 100, "out", 100)

        f1_moves = [(a["x"], a["y"]) for a in fake.payloads[0]["actions"][0]["actions"] if a["type"] == "pointerMove"]
        assert f1_moves == [(0, 100), (0, 100)]

    def test_pinch_invalid_direction_raises_e0403(self):
        driver, _, _ = _appium("Android")
        with pytest.raises(OpticsError) as exc:
            driver.pinch_coordinates(100, 100, "left", 50)
        assert exc.value.code == Code.E0403

    @pytest.mark.parametrize("platform", ["Mac", "Windows", "Linux"])
    def test_desktop_refuses_pinch_with_e0105(self, platform):
        driver, _, _ = _appium(platform)
        assert not driver.supports("pinch_coordinates")
        with pytest.raises(OpticsError) as exc:
            driver.pinch_coordinates(100, 100, "in", 50)
        assert exc.value.code == Code.E0105

    @pytest.mark.parametrize("platform", ["TizenTV", "LGTV"])
    @pytest.mark.parametrize(
        "method,args",
        [
            ("long_press_coordinates", (100, 100, 500)),
            ("drag_coordinates", (10, 20, 30, 40, 500)),
            ("pinch_coordinates", (100, 100, "in", 50)),
        ],
    )
    def test_tv_refuses_all_gestures_with_e0105(self, platform, method, args):
        driver, _, _ = _appium(platform)
        assert not driver.supports(method)
        fn = getattr(driver, method)
        with pytest.raises(OpticsError) as exc:
            fn(*args)
        assert exc.value.code == Code.E0105


class _RecordingMouse:
    def __init__(self, log: list) -> None:
        self._log = log

    async def move(self, x: int, y: int, steps: int = 1) -> None:
        self._log.append(("move", x, y, steps))

    async def down(self) -> None:
        self._log.append(("down",))

    async def up(self) -> None:
        self._log.append(("up",))


class _RecordingPage:
    def __init__(self) -> None:
        self.log: list = []
        self.mouse = _RecordingMouse(self.log)

    async def wait_for_timeout(self, ms: int) -> None:
        self.log.append(("wait", ms))


class TestPlaywrightGestures:
    def test_long_press_and_drag_drive_page_mouse(self):
        sdk = _RecordingEventSDK()
        pw = Playwright({"capabilities": {"headless": True}}, event_sdk=sdk)  # type: ignore[arg-type]
        page = _RecordingPage()
        pw.page = page

        pw.long_press_coordinates(100, 150, duration_ms=700, event_name="held")
        pw.drag_coordinates(10, 20, 210, 220, duration_ms=500, event_name="dragged")

        assert page.log == [
            ("move", 100, 150, 1),
            ("down",),
            ("wait", 700),
            ("up",),
            ("move", 10, 20, 1),
            ("down",),
            ("move", 210, 220, 10),
            ("up",),
        ]
        assert sdk.events == ["held", "dragged"]

    def test_pinch_is_unsupported_e0105(self):
        pw = Playwright({"capabilities": {"headless": True}})
        assert not pw.supports("pinch_coordinates")
        with pytest.raises(OpticsError) as exc:
            pw.pinch_coordinates(100, 100, "in", 50)
        assert exc.value.code == Code.E0105


class TestSeleniumGestures:
    def _driver(self) -> tuple[SeleniumDriver, _RecordingW3CDriver, _RecordingEventSDK]:
        sdk = _RecordingEventSDK()
        sel = SeleniumDriver({"url": "http://127.0.0.1:4444", "capabilities": {"browserName": "chrome"}}, event_sdk=sdk)  # type: ignore[arg-type]
        fake = _RecordingW3CDriver()
        sel.driver = fake  # type: ignore[assignment]
        return sel, fake, sdk

    def test_long_press_uses_absolute_viewport_w3c_actions(self):
        sel, fake, sdk = self._driver()
        sel.long_press_coordinates(80, 90, duration_ms=900, event_name="held")

        [chain] = fake.payloads[0]["actions"]
        assert chain["actions"] == [
            {"type": "pointerMove", "duration": 0, "x": 80, "y": 90, "origin": "viewport"},
            {"type": "pointerDown", "duration": 0, "button": 0},
            {"type": "pause", "duration": 900},
            {"type": "pointerUp", "duration": 0, "button": 0},
        ]
        assert sdk.events == ["held"]

    def test_drag_uses_absolute_viewport_w3c_actions_and_duration(self):
        sel, fake, sdk = self._driver()
        sel.drag_coordinates(10, 20, 250, 300, duration_ms=650, event_name="dragged")

        [chain] = fake.payloads[0]["actions"]
        assert chain["actions"] == [
            {"type": "pointerMove", "duration": 0, "x": 10, "y": 20, "origin": "viewport"},
            {"type": "pointerDown", "duration": 0, "button": 0},
            {"type": "pointerMove", "duration": 650, "x": 250, "y": 300, "origin": "viewport"},
            {"type": "pointerUp", "duration": 0, "button": 0},
        ]
        assert sdk.events == ["dragged"]

    def test_pinch_is_unsupported_e0105(self):
        sel, _, _ = self._driver()
        assert not sel.supports("pinch_coordinates")
        with pytest.raises(OpticsError) as exc:
            sel.pinch_coordinates(100, 100, "in", 50)
        assert exc.value.code == Code.E0105


class TestBLEGestures:
    def _driver(self) -> tuple[BLEDriver, list, _RecordingEventSDK]:
        from optics_framework.engines.drivers.ble import PLATFORMS, Capabilities

        sdk = _RecordingEventSDK()
        driver = BLEDriver.__new__(BLEDriver)
        driver.event_sdk = sdk  # type: ignore[assignment]
        driver.capabilities = Capabilities(port="COM9", platform="ios", frame={"width": 1000, "height": 2000})  # type: ignore[arg-type]
        driver.platform = PLATFORMS["ios"]
        calls: list = []
        driver._drag = lambda start, end, ms: calls.append((start, end, ms))  # type: ignore[method-assign]
        driver._begin_action = lambda name: sdk.capture_event(name) if name else None  # type: ignore[method-assign]
        return driver, calls, sdk

    def test_drag_delegates_to_ble_drag_with_fractions(self):
        driver, calls, sdk = self._driver()
        driver.drag_coordinates(100, 400, 500, 1200, duration_ms=700, event_name="dragged")

        assert calls == [((0.1, 0.2), (0.5, 0.6), 700)]
        assert sdk.events == ["dragged"]

    @pytest.mark.parametrize(
        "method,args",
        [
            ("long_press_coordinates", (100, 200, 500)),
            ("pinch_coordinates", (100, 200, "in", 50)),
        ],
    )
    def test_long_press_and_pinch_raise_e0105(self, method, args):
        driver, _, _ = self._driver()
        assert not driver.supports(method)
        fn = getattr(driver, method)
        with pytest.raises(OpticsError) as exc:
            fn(*args)
        assert exc.value.code == Code.E0105
