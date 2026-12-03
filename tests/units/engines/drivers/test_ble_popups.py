"""The BLE popup path with real screen strategies and a scripted camera/OCR backend; no serial device."""
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from optics_framework.api.action_keyword import ActionKeyword
from optics_framework.api.app_management import AppManagement
from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.models import PopupDetect
from optics_framework.common.optics_builder import OpticsBuilder
from optics_framework.common.popup_guard import PopupGuard, PopupIO, PopupRun, Verdict
from optics_framework.common.strategies import StrategyManager, TextDetectionStrategy, one_capture_per_source
from optics_framework.common.text_interface import TextInterface
from optics_framework.engines.drivers import ble
from tests.units.fakes import FakeTime, PhoneCamera, given
from tests.units.popup_helpers import rule


def text(label, x, y, width=150, height=20, confidence=0.9):
    return ([(x, y), (x + width, y), (x + width, y + height), (x, y + height)], label, confidence)


BODY = [text("Pay", 100, 500)]
BANNER = [text("New message", 30, 60), text("Dismiss", 300, 100), *BODY]
DISMISS = rule("Message", detect={"text_contains": ["new message"]},
               action={"type": "tap", "target": "Dismiss"}, check="before_every_step")


class Camera(PhoneCamera):
    def __init__(self, driver, scenes):
        super().__init__(None, driver)
        self.scenes, self.reads = scenes, 0

    def capture(self):
        index = min(self.reads, len(self.scenes) - 1)
        self.reads += 1
        return np.full((1000, 500, 3), index, dtype=np.uint8)


class OCR(TextInterface):
    def __init__(self, scenes):
        self.scenes = scenes

    def detect_text(self, frame):
        rows = given(self.scenes[int(frame[0, 0, 0])])
        return " ".join(row[1] for row in rows), rows


@pytest.fixture
def rig(monkeypatch):
    if ble.airhand is None:
        pytest.skip("the BLE popup path needs the optional ble extra")
    dongle = Mock(identity="test dongle")
    monkeypatch.setattr(ble.airhand, "Dongle", lambda *a, **kw: dongle)

    def build(*scenes, rules=(), strict_element_match=False):
        config = Config(save_captures=False, popup_rules=list(rules), strict_element_match=strict_element_match)
        events = EventSDK(ConfigHandler(config))
        driver = ble.BLEDriver({"capabilities": {"platform": "android", "brightness": None,
                                                "frame": {"width": 500, "height": 1000}}}, event_sdk=events)
        camera = Camera(driver, scenes)
        builder = OpticsBuilder(SimpleNamespace(config=config, event_sdk=events))
        builder._instances.update(driver=InstanceFallback([driver]), element_source=InstanceFallback([camera]),
                                  text_detection=InstanceFallback([OCR(scenes)]), image_detection=None)
        AppManagement(builder)
        return SimpleNamespace(driver=driver, camera=camera, builder=builder, dongle=dongle)

    return build


@pytest.mark.parametrize(("detect", "matched"), [
    ({"text_contains": ["not here", "NEW MESSAGE"]}, ["text_contains"]),
    ({"text_contains": ["not here"]}, None),
    ({"text_contains": ["New message"], "resource_id": "dismiss"}, None),
    ({"resource_id": "dismiss"}, None),
    ({"xpath": "//button"}, None),
])
def test_ble_rules_require_every_detect_criterion(rig, detect, matched):
    screen = rig(BANNER).driver.popup_screen(None)
    assert screen.matches(PopupDetect(**detect)) == matched
    assert not screen.app_id


@pytest.mark.parametrize(("target", "point"), [
    ("Dismiss", (375, 110)), ("text=DISMISS", (375, 110)), ("TEXT_ONLY:Dismiss", (375, 110)),
    ("Accept", None), ("id:dismiss", None), ("xpath=//button", None),
])
def test_ble_popup_taps_use_the_ocr_target(rig, target, point):
    assert rig(BANNER).driver.popup_screen(None).point_of(target) == point


def guard(rig, *rules):
    clock, run = FakeTime(), PopupRun()
    io = PopupIO(read_source=lambda: None, screen_of=rig.driver.popup_screen,
                 tap=lambda target: False, tap_at=rig.driver.press_coordinates,
                 back=rig.driver.go_back, alert=lambda button: None, run_module=lambda name: None,
                 read_alert=lambda: None, screenshot=lambda: None,
                 save_image=lambda image, name: None, save_text=lambda source, name: None)
    popup = PopupGuard(lambda: rules, io, lambda: run, clock=clock.monotonic, sleep=clock.sleep)
    popup.begin_step("press_element", "Pay")
    return popup, run


@pytest.mark.parametrize(("rows", "unknown"), [
    (BANNER, True),
    ([*BANNER, text("Crossing content", 20, 20, width=180, height=280)], False),
    ([*BANNER, text("Status", 20, 15, height=20)], True),
    ([*BANNER, text("Clipped body", 480, 150, height=100)], False),
    ([text("New message", 30, 60), text("Not now", 300, 100), *BODY], True),
    ([text("New message", 30, 60), text("Close", 300, 100, width=60), *BODY], True),
    ([text("New message", 30, 60), text("Not", 300, 100, width=35), text("now", 340, 95, width=45, height=25), *BODY], True),
    ([text("New message", 30, 60), text("Not", 100, 100, width=35), text("now", 340, 100, width=45), *BODY], False),
    ([text("Settings", 20, 65), text("Please close account", 20, 100, width=300), *BODY], False),
    ([text("Settings", 20, 65), text("Close", 20, 100, width=80), text("your account", 105, 100), *BODY], False),
    ([text("Settings", 20, 65), text("Please", 20, 100, width=65), text("Close", 90, 100, width=70), *BODY], False),
    ([text("Settings", 20, 60), text("Close", 20, 100, width=75), text("your account", 20, 122), *BODY], False),
    ([text("12:30", 10, 5), text("Settings", 20, 65), *BODY], False),
    ([text("Settings", 20, 65)], False),
    ([text("Settings", 20, 65), text("Wi-Fi", 20, 100), *BODY], False),
    ([text("Settings", 20, 65), text("Close", 300, 65), *BODY], False),
    ([text("New message", 30, 150), text("Dismiss", 300, 200), text("Other text", 20, 250), *BODY], False),
    ([text("New message", 30, 350), text("Dismiss", 300, 390), *BODY], False),
])
def test_only_a_separated_top_banner_is_an_unknown_popup(rig, rows, unknown):
    device = rig(rows)
    assert device.driver.popup_screen(None).has_dialog() is unknown
    popup, run = guard(device, rule("Other", detect={"text_contains": ["unrelated"]}))
    outcome = popup.on_failure()
    assert outcome.code == (Code.E0206 if unknown else None)
    assert bool(run.unknown) is unknown
    if unknown:
        assert "New message" in run.events[-1]["popup_text"]
        assert "Pay" not in run.events[-1]["popup_text"]


@pytest.mark.parametrize(("after", "verdict", "reads"), [
    ([BANNER, BODY], Verdict.HANDLED, 3),
    ([ValueError("OCR unavailable"), BODY], Verdict.HANDLED, 3),
    ([ValueError("OCR unavailable")], Verdict.STOP, 2),
    ([[text("Dismiss", 300, 100, confidence=0.05)]], Verdict.HANDLED, 2),
    ([[text("Dismiss", 480, 100)]], Verdict.STOP, 2),
    ([[text("New message", 480, 60), *BODY]], Verdict.STOP, 2),
    ([[]], Verdict.HANDLED, 2),
])
def test_dismissal_polls_fresh_readable_frames(rig, after, verdict, reads):
    device = rig(BANNER, *after)
    popup, run = guard(device, DISMISS)
    with one_capture_per_source():
        outcome = popup.before_step()
    assert outcome.verdict == verdict
    assert outcome.code == (Code.E0408 if verdict == Verdict.STOP else None)
    assert device.camera.reads >= reads
    device.dongle.tap.assert_called_once_with(0.75, 0.11)
    assert run.events[-1]["popup_gone"] is (verdict == Verdict.HANDLED)


def test_a_failed_initial_ocr_read_neither_matches_nor_reports_an_unknown_popup(rig):
    device = rig(ValueError("OCR unavailable"))
    screen = device.driver.popup_screen(None)
    assert screen.readable is False
    assert screen.matches(PopupDetect(text_contains=["New message"])) is None
    popup, run = guard(device, DISMISS)
    assert popup.on_failure().verdict == Verdict.NONE
    device.dongle.tap.assert_not_called()


def test_a_ble_keyword_dismisses_the_banner_then_presses_its_target(rig, fake_time):
    device = rig(BANNER, BODY, rules=[DISMISS])
    ActionKeyword(device.builder).press_element("Pay")
    assert [call.args for call in device.dongle.tap.call_args_list] == [(0.75, 0.11), (0.35, 0.51)]


def test_a_ble_driver_without_an_attached_reader_keeps_a_blank_popup_screen(rig):
    device = rig(BANNER)
    device.driver.attach_screen(None)
    screen = device.driver.popup_screen(None)
    assert screen.readable is False
    assert screen.has_dialog() is False


def test_losing_the_camera_screen_is_not_a_confirmed_dismissal(rig):
    device = rig(BANNER, OpticsError(Code.E0305, "camera moved"))
    popup, _ = guard(device, DISMISS)
    with pytest.raises(OpticsError) as lost:
        popup.before_step()
    assert lost.value.code == Code.E0305


def test_ble_popup_events_include_configured_platform(rig):
    popup, run = guard(rig(BANNER, BODY), DISMISS)
    assert popup.before_step().verdict == Verdict.HANDLED
    assert run.events[-1]["platform"] == "android"


@pytest.mark.parametrize(("strict", "point"), [(False, (375, 110)), (True, None)])
def test_ble_popup_targets_follow_strict_setting(rig, strict, point):
    device = rig([text("Dismissx", 300, 100)], strict_element_match=strict)
    assert device.driver.popup_screen(None).point_of("Dismiss") == point


@pytest.mark.parametrize("rows", [[text("icon", 100, 100, confidence=0.05)], ValueError("OCR failed")])
def test_screen_rows_filter_noise_but_propagate_real_ocr_errors(rig, rows):
    device = rig(rows)
    screen = StrategyManager(device.builder.get_element_source(), device.builder.get_text_detection(), None)
    if isinstance(rows, ValueError):
        ocr = TextDetectionStrategy(device.camera, device.builder.get_text_detection(), screen)
        with pytest.raises(ValueError, match="OCR failed"):
            ocr.screen_elements()
    else:
        assert screen.get_interactive_elements() == []


@pytest.mark.parametrize("failure_at", ["search", "opened"])
def test_failed_ocr_during_checked_launch_tries_the_next_method(rig, fake_time, monkeypatch, failure_at):
    monkeypatch.setattr(ble, "time", fake_time)
    home = [text("Home", 100, 500)]
    search = [text("Search", 100, 200)]
    results = [text("Settings", 30, 60), text("Settings", 100, 500)]
    failed = [ValueError("OCR failed")] if failure_at == "search" else [results, ValueError("OCR failed")]
    device = rig(home, search, *failed, [text("Settings", 100, 500)], [text("Wi-Fi", 100, 500)])
    device.driver.launch_app("Settings")
    assert device.driver._opens_with == "home_icon"
    device.dongle.tap.assert_called_once()


@pytest.mark.parametrize(("x", "width"), [(351, 150), (100, 0)])
def test_rejected_popup_bounds_explain_an_unreadable_screen(rig, caplog, monkeypatch, x, width):
    device = rig([*BANNER, text("Private body", x, 500, width=width)])
    monkeypatch.setattr(internal_logger, "propagate", True)
    with caplog.at_level("DEBUG", logger="optics.internal"):
        screen = device.driver.popup_screen(None)
    assert screen.readable is False
    assert "BLE popup OCR bounds" in caplog.text
    assert f"({x}, 500, {x + width}, 520)" in caplog.text
    assert "500x1000" in caplog.text
    assert "Private body" not in caplog.text


def test_ble_popup_reader_ignores_another_drivers_camera(rig):
    foreign = rig(BODY, BANNER)
    foreign.camera.reads = 1
    device = rig(BODY, BANNER)
    device.builder._instances["element_source"] = InstanceFallback([foreign.camera, device.camera])
    AppManagement(device.builder)
    popup, _ = guard(device, DISMISS)
    assert popup.before_step().verdict == Verdict.NONE
    device.dongle.tap.assert_not_called()
    assert foreign.camera.reads == 1
    assert device.camera.reads == 1
