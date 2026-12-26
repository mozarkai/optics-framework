"""The BLE popup path with real screen strategies and a scripted camera/OCR backend; no serial device."""
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from optics_framework.api.action_keyword import ActionKeyword
from optics_framework.api.app_management import AppManagement
from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.decision_model import POPUP_HANDLING, Decider, Decision
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.models import PopupDetect
from optics_framework.common.optics_builder import OpticsBuilder
from optics_framework.common.popup_guard import PopupGuard, PopupIO, PopupRun, Verdict
from optics_framework.common.strategies import StrategyManager, one_capture_per_source
from optics_framework.common.text_interface import TextInterface
from optics_framework.engines.drivers import ble
from tests.units.fakes import FakeTime, PhoneCamera, ScriptedDecisionModel, given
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
])
def test_ble_rules_require_every_detect_criterion(rig, detect, matched):
    screen = rig(BANNER).driver.popup_screen(None)
    assert screen.matches(PopupDetect(**detect)) == matched
    assert not screen.app_id


@pytest.mark.parametrize(("target", "point"), [
    ("Dismiss", (375, 110)), ("text=DISMISS", (375, 110)), ("TEXT_ONLY:Dismiss", (375, 110)),
    ("Accept", None), ("id:dismiss", None),
])
def test_ble_popup_taps_use_the_ocr_target(rig, target, point):
    assert rig(BANNER).driver.popup_screen(None).point_of(target) == point


def guard(rig, *rules, decider=None):
    clock, run = FakeTime(), PopupRun()
    io = PopupIO(read_source=lambda: None, screen_of=rig.driver.popup_screen,
                 tap=lambda target: False, tap_at=rig.driver.press_coordinates,
                 back=rig.driver.go_back, alert=lambda button: None, run_module=lambda name: None,
                 read_alert=lambda: None, screenshot=lambda: None,
                 save_image=lambda image, name: None, save_text=lambda source, name: None)
    popup = PopupGuard(lambda: rules, io, lambda: run, clock=clock.monotonic, sleep=clock.sleep, decider=decider)
    popup.begin_step("press_element", "Pay")
    return popup, run


def test_text_alone_is_no_popup_and_a_decision_model_closes_one(rig):
    device = rig(BANNER)
    popup, _ = guard(device, rule("Other", detect={"text_contains": ["unrelated"]}))
    assert popup.on_failure().verdict == Verdict.NONE

    device = rig(BANNER, BANNER, BODY)
    model = ScriptedDecisionModel(Decision(("2",), "it hides the message", "fake"))
    popup, _ = guard(device, decider=Decider({POPUP_HANDLING: model}))
    assert popup.on_failure().verdict == Verdict.HANDLED
    device.dongle.tap.assert_called_once_with(0.75, 0.11)
    [(_, options)] = model.shown
    assert [option.text for option in options[:-1]] == ["tap New message", "tap Dismiss", "tap Pay", "back"]


@pytest.mark.parametrize(("after", "verdict", "reads"), [
    ([BANNER, BODY], Verdict.HANDLED, 3),
    ([ValueError("OCR unavailable"), BODY], Verdict.HANDLED, 3),
    ([ValueError("OCR unavailable")], Verdict.STOP, 2),
    ([[text("Dismiss", 480, 100)]], Verdict.STOP, 2),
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


def test_losing_the_camera_screen_is_not_a_confirmed_dismissal(rig):
    device = rig(BANNER, OpticsError(Code.E0305, "camera moved"))
    popup, _ = guard(device, DISMISS)
    with pytest.raises(OpticsError) as lost:
        popup.before_step()
    assert lost.value.code == Code.E0305


@pytest.mark.parametrize(("strict", "point"), [(False, (375, 110)), (True, None)])
def test_ble_popup_targets_follow_strict_setting(rig, strict, point):
    device = rig([text("Dismissx", 300, 100)], strict_element_match=strict)
    assert device.driver.popup_screen(None).point_of("Dismiss") == point


def test_screen_rows_filter_noise_but_propagate_real_ocr_errors(rig):
    device = rig([text("icon", 100, 100, confidence=0.05)])
    screen = StrategyManager(device.builder.get_element_source(), device.builder.get_text_detection(), None)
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
