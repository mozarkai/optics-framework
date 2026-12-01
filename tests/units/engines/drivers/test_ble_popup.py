"""BLEScreen and BLEDriver.popup_screen: OCR-based popup handling without physical BLE hardware."""
from datetime import datetime, timezone
from types import SimpleNamespace

import numpy as np
import pytest

from optics_framework.api.action_keyword import ActionKeyword
from optics_framework.api.app_management import AppManagement
from optics_framework.common.config_handler import Config
from optics_framework.common.elementsource_interface import ElementSourceInterface
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.models import PopupDetect
from optics_framework.common.popup_guard import PopupGuard, PopupIO, PopupRun, Verdict
from optics_framework.common.popup_screen import BlankScreen
from optics_framework.common.text_interface import TextInterface
from optics_framework.engines.drivers.ble import BLEDriver, Capabilities, Frame
from optics_framework.engines.drivers.ble_popup import BLEScreen
from tests.units.popup_helpers import rule

FRAME = (1080, 2340)
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def ocr_row(text: str, x1: int, y1: int, x2: int, y2: int) -> dict:
    return {
        "text": text,
        "bounds": {"x1": x1, "y1": y1, "x2": x2, "y2": y2},
        "act": ["tap"],
        "extra": {"class": "Text"},
        "ocr": True,
        "ocr_index": 0,
    }


PLAIN_ROWS = [
    ocr_row("Balance", 80, 400, 320, 460),
    ocr_row("Transfer", 80, 520, 340, 580),
]

RATE_US_ROWS = [
    ocr_row("Rate Us", 320, 900, 760, 960),
    ocr_row("Enjoying the app?", 240, 1000, 840, 1050),
    ocr_row("Maybe Later", 120, 1140, 480, 1220),
    ocr_row("Rate Now", 600, 1140, 940, 1220),
]

BANNER_ROWS = [
    ocr_row("9:41", 40, 20, 140, 60),
    ocr_row("Messages", 80, 150, 320, 200),
    ocr_row("Alex: Are you coming?", 80, 220, 680, 270),
    ocr_row("Reply", 120, 300, 280, 350),
    ocr_row("Dismiss", 420, 300, 620, 350),
    ocr_row("Balance", 80, 800, 320, 860),
]


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.on_sleep = None

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        if self.on_sleep:
            self.on_sleep()


class TestBLEScreenMetadata:
    @pytest.mark.parametrize(
        ("rows", "expected_readable", "expected_raw"),
        [
            pytest.param(PLAIN_ROWS, True, "Balance\nTransfer", id="valid OCR rows"),
            pytest.param([], True, "", id="empty OCR list is a readable blank screen"),
            pytest.param(None, False, "", id="None means OCR failed"),
            pytest.param("not a list", False, "", id="string payload is rejected"),
            pytest.param([{"text": "Broken"}, {"bounds": {"x1": 0, "y1": 0, "x2": 10, "y2": 10}}], False, "", id="all malformed rows"),
            pytest.param([{"text": "Bad", "bounds": {"x1": 50, "y1": 50, "x2": 10, "y2": 80}}, ocr_row("OK", 10, 20, 90, 60)], True, "OK", id="skips malformed rows and keeps valid ones"),
            pytest.param([{"text": "Bool", "bounds": {"x1": False, "y1": 0, "x2": True, "y2": 10}}], False, "", id="bool bounds rejected"),
            pytest.param([{"text": "NaN", "bounds": {"x1": 0, "y1": 0, "x2": float("nan"), "y2": 10}}], False, "", id="non-finite bounds rejected"),
        ],
    )
    def test_readable_and_raw(self, rows, expected_readable, expected_raw):
        screen = BLEScreen(rows, platform="android", frame=FRAME)
        assert (screen.readable, screen.raw, screen.platform, screen.app_id, screen.alerts_outside_source) == (
            expected_readable,
            expected_raw,
            "android",
            None,
            False,
        )


class TestBLEScreenMatches:
    @pytest.mark.parametrize(
        ("rows", "detect", "matched", "missed"),
        [
            pytest.param(RATE_US_ROWS, {"text_contains": ["RATE us"]}, ["text_contains"], "", id="case-insensitive text match"),
            pytest.param(RATE_US_ROWS, {"text_contains": ["nothing", "enjoying the app"]}, ["text_contains"], "", id="any needle matches"),
            pytest.param(
                [ocr_row("Your session is", 100, 500, 500, 540), ocr_row("about to expire", 100, 550, 500, 590)],
                {"text_contains": ["session is about to expire"]},
                ["text_contains"],
                "",
                id="wrapped multi-line OCR text matches",
            ),
            pytest.param(RATE_US_ROWS, {"text_contains": ["Not present"]}, None, "text_contains", id="text miss"),
            pytest.param(RATE_US_ROWS, {"resource_id": "android:id/alertTitle"}, None, "resource_id", id="resource_id never matches OCR"),
            pytest.param(RATE_US_ROWS, {"text_contains": ["Rate Us"], "resource_id": "android:id/alertTitle"}, None, "resource_id", id="text matches but resource_id misses"),
            pytest.param(RATE_US_ROWS, {"xpath": "//*[@text='Rate Us']"}, None, "xpath", id="xpath never matches OCR"),
            pytest.param(None, {"text_contains": ["Rate Us"]}, None, "text_contains", id="unreadable screen never matches"),
            pytest.param([], {"text_contains": ["Rate Us"]}, None, "text_contains", id="empty screen does not match"),
        ],
    )
    def test_matches(self, rows, detect, matched, missed):
        screen = BLEScreen(rows, platform="ios", frame=FRAME)
        assert screen.matches(PopupDetect(**detect)) == matched
        assert screen.missed == missed


class TestBLEScreenPointOf:
    @pytest.mark.parametrize(
        ("rows", "target", "expected"),
        [
            pytest.param(RATE_US_ROWS, "Maybe Later", (300, 1180), id="plain visible text"),
            pytest.param(RATE_US_ROWS, "maybe   LATER", (300, 1180), id="case and whitespace insensitive"),
            pytest.param(RATE_US_ROWS, "text=Rate Now", (770, 1180), id="text= prefix"),
            pytest.param(RATE_US_ROWS, "TEXT_ONLY:Maybe Later", (300, 1180), id="TEXT_ONLY prefix"),
            pytest.param(
                [ocr_row("Stopwatch", 100, 200, 400, 260), ocr_row("Stop", 100, 400, 300, 460)],
                "Stop",
                (200, 430),
                id="whole-word match wins over earlier substring",
            ),
            pytest.param(
                [ocr_row("Close", 100, 200, 220, 260), ocr_row("Close", 700, 200, 820, 260)],
                "Close",
                (160, 230),
                id="multiple equal matches return first in reading order",
            ),
            pytest.param(RATE_US_ROWS, "xpath=//*[@text='Rate Now']", None, id="xpath returns None for ladder fallback"),
            pytest.param(RATE_US_ROWS, "css=.btn", None, id="css returns None"),
            pytest.param(RATE_US_ROWS, "close_button.png", None, id="image template returns None"),
            pytest.param(RATE_US_ROWS, "Missing", None, id="missing text returns None"),
            pytest.param(RATE_US_ROWS, "   ", None, id="blank target returns None"),
            pytest.param(None, "Maybe Later", None, id="unreadable screen returns None"),
        ],
    )
    def test_point_of(self, rows, target, expected):
        assert BLEScreen(rows, platform="android", frame=FRAME).point_of(target) == expected


class TestBLEScreenDialogDetection:
    @pytest.mark.parametrize(
        ("rows", "frame", "expected"),
        [
            pytest.param(
                BANNER_ROWS,
                FRAME,
                (True, "system_alert", "Messages Alex: Are you coming? Reply Dismiss", "Messages"),
                id="multi-line top notification banner with dismiss control",
            ),
            pytest.param(
                [
                    ocr_row("9:41", 40, 20, 140, 60),
                    ocr_row("Messages", 80, 150, 320, 200),
                    ocr_row("Alex: Are you coming?", 80, 220, 680, 270),
                    ocr_row("Reply", 120, 300, 280, 350),
                    ocr_row("Dismiss", 300, 300, 480, 350),
                    ocr_row("Balance", 80, 800, 320, 860),
                ],
                FRAME,
                (True, "system_alert", "Messages Alex: Are you coming? Reply Dismiss", "Messages"),
                id="adjacent Reply and Dismiss boxes merged into one run are detected as banner",
            ),
            pytest.param(
                [
                    ocr_row("9:41", 40, 20, 140, 60),
                    ocr_row("Update available", 80, 150, 460, 200),
                    ocr_row("Version 2.1 is ready", 80, 220, 560, 270),
                    ocr_row("Not", 420, 300, 500, 350),
                    ocr_row("now", 515, 300, 610, 350),
                    ocr_row("Balance", 80, 800, 320, 860),
                ],
                FRAME,
                (True, "system_alert", "Update available Version 2.1 is ready Not now", "Update available"),
                id="split OCR dismiss label Not + now is detected as banner",
            ),
            pytest.param(
                [
                    ocr_row("9:41", 40, 20, 140, 60),
                    ocr_row("Messages", 80, 150, 320, 200),
                    ocr_row("Alex: Are you coming?", 80, 220, 680, 270),
                    ocr_row("Reply", 120, 300, 280, 350),
                    ocr_row("Dismiss", 420, 300, 620, 350),
                    ocr_row("Body row 1", 80, 450, 420, 500),
                    ocr_row("Body row 2", 80, 520, 420, 570),
                    ocr_row("Body row 3", 80, 590, 420, 640),
                    ocr_row("Body row 4", 80, 660, 420, 710),
                ],
                FRAME,
                (True, "system_alert", "Messages Alex: Are you coming? Reply Dismiss", "Messages"),
                id="banner separated by 100px gap from dense body rows is detected without body text",
            ),
            pytest.param(
                [
                    ocr_row("Notifications", 80, 160, 420, 210),
                    ocr_row("Tap here to", 80, 230, 320, 280),
                    ocr_row("dismiss", 335, 230, 490, 280),
                    ocr_row("alerts", 505, 230, 640, 280),
                    ocr_row("Balance", 80, 800, 320, 860),
                ],
                FRAME,
                (False, "in_app", "Notifications Tap here to dismiss alerts Balance", "Notifications"),
                id="split OCR dismiss word inside ordinary sentence is rejected",
            ),
            pytest.param(
                [ocr_row("9:41", 40, 20, 140, 60), ocr_row("5G", 900, 20, 960, 60)],
                FRAME,
                (False, "in_app", "9:41 5G", "9:41"),
                id="status bar alone is not a banner",
            ),
            pytest.param(
                [ocr_row("< Back", 40, 180, 200, 240), ocr_row("Settings", 400, 180, 660, 240), ocr_row("Close", 860, 180, 1020, 240)],
                FRAME,
                (False, "in_app", "< Back Settings Close", "< Back"),
                id="single-line navigation bar with Close is not a banner",
            ),
            pytest.param(
                [ocr_row("My Account", 80, 160, 420, 220), ocr_row("Checking ••1234", 80, 240, 500, 290), ocr_row("Balance", 80, 800, 320, 860)],
                FRAME,
                (False, "in_app", "My Account Checking ••1234 Balance", "My Account"),
                id="multi-line header without dismiss control is not a banner",
            ),
            pytest.param(
                [ocr_row("Notifications", 80, 160, 420, 210), ocr_row("Tap here to dismiss alerts", 80, 230, 780, 280), ocr_row("Balance", 80, 800, 320, 860)],
                FRAME,
                (False, "in_app", "Notifications Tap here to dismiss alerts Balance", "Notifications"),
                id="dismiss word inside prose sentence is not a dismiss control",
            ),
            pytest.param(
                [
                    ocr_row("Messages", 80, 450, 320, 500),
                    ocr_row("New message", 80, 520, 420, 570),
                    ocr_row("Dismiss", 80, 590, 280, 640),
                    ocr_row("Body right below", 80, 660, 500, 710),
                ],
                FRAME,
                (False, "in_app", "Messages New message Dismiss Body right below", "Messages"),
                id="continuous body text touching top band is not a separated banner",
            ),
            pytest.param(RATE_US_ROWS, FRAME, (False, "in_app", "Rate Us Enjoying the app? Maybe Later Rate Now", "Rate Us"), id="centered dialog requires named rule"),
            pytest.param(BANNER_ROWS, None, (False, "in_app", "9:41 Messages Alex: Are you coming? Reply Dismiss Balance", "9:41"), id="no frame disables banner heuristic"),
            pytest.param(None, FRAME, (False, "in_app", "", ""), id="unreadable screen has no dialog"),
        ],
    )
    def test_has_dialog_kind_text_and_title(self, rows, frame, expected):
        screen = BLEScreen(rows, platform="android", frame=frame)
        actual = (screen.has_dialog(), screen.kind(), screen.popup_text(), screen.popup_title())
        assert actual == expected

    def test_popup_text_respects_limit(self):
        screen = BLEScreen([ocr_row("x" * 250, 10, 300, 500, 360)], platform="android", frame=FRAME)
        assert len(screen.popup_text()) == 200
        assert len(screen.popup_title()) == 200


class TestBLEDriverPopupScreen:
    def _bare_ble_driver(self, reader):
        driver = object.__new__(BLEDriver)
        driver.capabilities = Capabilities(platform="ios", frame=Frame(width=1080, height=2340))
        driver._read_screen = reader
        return driver

    def test_without_attached_screen_returns_blank_screen(self):
        driver = self._bare_ble_driver(None)
        screen = driver.popup_screen(None)
        assert isinstance(screen, BlankScreen)
        assert not screen.readable

    def test_with_attached_screen_reads_ocr_rows_into_ble_screen(self):
        driver = self._bare_ble_driver(lambda: RATE_US_ROWS)
        screen = driver.popup_screen(None)
        assert isinstance(screen, BLEScreen)
        assert screen.platform == "ios"
        assert screen.point_of("Maybe Later") == (300, 1180)

    def test_non_fatal_ocr_error_returns_unreadable_ble_screen(self):
        def broken():
            raise OpticsError(Code.E0303, message="empty frame")

        driver = self._bare_ble_driver(broken)
        screen = driver.popup_screen(None)
        assert isinstance(screen, BLEScreen)
        assert not screen.readable

    @pytest.mark.parametrize("code", [Code.E0106, Code.E0305])
    def test_fatal_session_or_camera_errors_propagate(self, code):
        def fatal():
            raise OpticsError(code, message="lost")

        driver = self._bare_ble_driver(fatal)
        with pytest.raises(OpticsError) as caught:
            driver.popup_screen(None)
        assert caught.value.code == code


class TestPopupGuardWithBLEScreen:
    def _guard(self, screens, *rules):
        reads = iter(screens)
        last = screens[-1]
        tapped_points = []
        backs = []

        def next_screen(_source):
            nonlocal last
            try:
                last = next(reads)
            except StopIteration:
                pass
            return BLEScreen(last, platform="android", frame=FRAME)

        io = PopupIO(
            read_source=lambda: None,
            screen_of=next_screen,
            tap=lambda _t: False,
            tap_at=lambda x, y: tapped_points.append((x, y)),
            back=lambda: backs.append(True),
            alert=lambda _b: None,
            run_module=lambda _m: None,
            read_alert=lambda: None,
            screenshot=lambda: None,
            save_image=lambda _img, _name: None,
            save_text=lambda _text, _name: None,
        )
        run, clock = PopupRun(id="ble1"), _Clock()
        guard = PopupGuard(lambda: list(rules), io, lambda: run, sleep=clock.sleep, clock=clock, now=lambda: NOW)
        guard.begin_step("press_element", "Transfer")
        return guard, run, tapped_points, backs

    def test_named_rule_taps_ocr_center_and_confirms_dismissal(self):
        guard, run, points, _ = self._guard([RATE_US_ROWS, PLAIN_ROWS], rule())
        outcome = guard.on_failure()
        assert outcome.verdict is Verdict.HANDLED
        assert points == [(300, 1180)]
        assert run.count("Rate Us", Verdict.HANDLED) == 1

    def test_unreadable_ocr_never_counts_as_dismissed(self):
        guard, _, points, _ = self._guard([RATE_US_ROWS, None, None], rule())
        outcome = guard.on_failure()
        assert (outcome.verdict, outcome.code) == (Verdict.STOP, Code.E0408)
        assert points == [(300, 1180)]

    def test_unknown_top_banner_raises_e0206_without_pressing(self):
        guard, run, points, backs = self._guard([BANNER_ROWS], rule())
        outcome = guard.on_failure()
        assert (outcome.verdict, outcome.code) == (Verdict.UNKNOWN_POPUP, Code.E0206)
        assert points == []
        assert backs == []
        assert len(run.unknown) == 1


class _FakeCameraSource(ElementSourceInterface):
    def __init__(self, driver, frames):
        self.driver = driver
        self._frames = list(frames)
        self.captures = 0

    def capture(self):
        idx = min(self.captures, len(self._frames) - 1)
        self.captures += 1
        return self._frames[idx]

    def locate(self, element, index=None):
        return None

    def assert_elements(self, elements, timeout=30, rule="any"):
        raise NotImplementedError

    def get_interactive_elements(self, filter_config=None):
        raise NotImplementedError


class _FakeOCR(TextInterface):
    def __init__(self, by_frame_tag):
        self._by_tag = by_frame_tag

    def detect_text(self, input_data):
        tag = int(input_data[0, 0, 0])
        return input_data, self._by_tag[tag]


def _frame_with_tag(tag: int) -> np.ndarray:
    frame = np.full((2340, 1080, 3), 20, dtype=np.uint8)
    frame[0, 0, 0] = tag
    return frame


def _det(text: str, x1: int, y1: int, x2: int, y2: int):
    return (((x1, y1), (x2, y1), (x2, y2), (x1, y2)), text, 0.99)


def test_action_keyword_dismisses_ble_popup_with_delayed_frame_change(fake_time):
    """Inside ActionKeyword's one_capture_per_source(), delayed popup dismissal still gets fresh camera frames."""
    driver = object.__new__(BLEDriver)
    driver.capabilities = Capabilities(platform="android", frame=Frame(width=1080, height=2340))
    driver._read_screen = None
    taps: list[tuple[int, int]] = []
    driver.press_coordinates = lambda x, y, event_name=None: taps.append((x, y))

    # Frame 0: popup shown during initial locate + popup check
    # Frame 1: popup still animating right after tap (first _gone poll)
    # Frame 2: popup gone, target "Transfer" visible (second _gone poll + retry locate)
    frames = [_frame_with_tag(0), _frame_with_tag(0), _frame_with_tag(1), _frame_with_tag(2), _frame_with_tag(2)]
    by_tag = {
        0: [_det("Rate Us", 320, 900, 760, 960), _det("Maybe Later", 120, 1140, 480, 1220)],
        1: [_det("Rate Us", 320, 900, 760, 960), _det("Maybe Later", 120, 1140, 480, 1220)],
        2: [_det("Transfer", 80, 520, 340, 580)],
    }

    source = _FakeCameraSource(driver, frames)
    ocr = _FakeOCR(by_tag)
    config = Config(popup_rules=[rule()], save_captures=False)
    builder = SimpleNamespace(
        session_config=config,
        session=None,
        event_sdk=SimpleNamespace(capture_event=lambda *_a, **_kw: None),
        get_driver=lambda: InstanceFallback([driver]),
        get_element_source=lambda: InstanceFallback([source]),
        get_text_detection=lambda: InstanceFallback([ocr]),
        get_image_detection=lambda: None,
        get_llm=lambda: None,
    )

    AppManagement(builder)
    actions = ActionKeyword(builder)
    actions._popup._sleep = fake_time.sleep
    actions._popup._clock = fake_time.monotonic
    actions.press_element("Transfer")

    assert taps == [(300, 1180), (210, 550)]
