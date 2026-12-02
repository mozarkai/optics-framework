"""Long press, drag and pinch send W3C pointer actions: touch on a phone, a mouse on a desktop, two fingers to pinch."""
import pytest
from selenium.common.exceptions import WebDriverException
from urllib3.exceptions import MaxRetryError, NewConnectionError

from optics_framework.common.error import Code, OpticsError
from optics_framework.engines.drivers.appium import MIN_FINGER_GAP_PX
from tests.units.fake_appium import AppiumServer, started_driver

ANDROID = {"platformName": "Android", "appium:automationName": "UiAutomator2", "appium:appPackage": "in.app"}
IOS = {"platformName": "iOS", "appium:automationName": "XCUITest", "appium:bundleId": "in.app"}
MAC = {"platformName": "mac", "appium:automationName": "Xa11y", "appium:appName": "Notes"}
TIZEN = {"platformName": "TizenTV", "appium:automationName": "TizenTV"}
WINDOW = {"width": 1000, "height": 2000}

POINTERS = [(ANDROID, "touch"), (IOS, "touch"), (MAC, "mouse")]
PHONES = [ANDROID, IOS]


def perform(monkeypatch, caps, gesture, *args, **kwargs):
    """The W3C actions the gesture sent, by input source id, with the server that got them."""
    server = AppiumServer({"get_window_size": WINDOW})
    getattr(started_driver(monkeypatch, server, caps), gesture)(*args, **kwargs)
    (_, payload), = server.commands("actions")
    return {source["id"]: source for source in payload["actions"]}, server


def perform_on(monkeypatch, server, gesture, *args):
    getattr(started_driver(monkeypatch, server, ANDROID), gesture)(*args)
    (_, payload), = server.commands("actions")
    return {source["id"]: source for source in payload["actions"]}, server


def moves(source):
    return [(a["x"], a["y"], a["duration"]) for a in source["actions"] if a["type"] == "pointerMove"]


def pauses(source):
    return [a["duration"] for a in source["actions"] if a["type"] == "pause"]


def finger_gap(sources, index):
    (x1, _, _), (x2, _, _) = (moves(sources[name])[index] for name in ("finger1", "finger2"))
    return abs(x2 - x1)


@pytest.mark.parametrize("caps, kind", POINTERS)
def test_long_press_uses_a_touch_on_a_phone_and_a_mouse_on_a_desktop(monkeypatch, caps, kind):
    sources, _ = perform(monkeypatch, caps, "long_press_coordinates", 120, 340)
    (source,) = sources.values()
    assert source["parameters"] == {"pointerType": kind}


@pytest.mark.parametrize("caps, kind", POINTERS)
@pytest.mark.parametrize("duration_ms", [1000, 2500])
def test_long_press_holds_the_pointer_down_for_the_duration(monkeypatch, caps, kind, duration_ms):
    sources, _ = perform(monkeypatch, caps, "long_press_coordinates", 120, 340, duration_ms)
    (source,) = sources.values()
    assert [a["type"] for a in source["actions"]] == ["pointerMove", "pointerDown", "pause", "pointerUp"]
    assert moves(source) == [(120, 340, 0)]
    assert pauses(source) == [duration_ms]


@pytest.mark.parametrize("caps, kind", POINTERS)
def test_drag_uses_a_touch_on_a_phone_and_a_mouse_on_a_desktop(monkeypatch, caps, kind):
    sources, _ = perform(monkeypatch, caps, "drag_coordinates", 10, 20, 300, 400)
    (source,) = sources.values()
    assert source["parameters"] == {"pointerType": kind}


@pytest.mark.parametrize("duration_ms, hold_ms", [(800, 500), (1500, 200)])
def test_drag_holds_at_the_start_then_moves_to_the_end_over_the_duration(monkeypatch, duration_ms, hold_ms):
    sources, _ = perform(monkeypatch, ANDROID, "drag_coordinates", 10, 20, 300, 400, duration_ms, hold_ms)
    (source,) = sources.values()
    assert [a["type"] for a in source["actions"]] == ["pointerMove", "pointerDown", "pause", "pointerMove", "pointerUp"]
    assert pauses(source) == [hold_ms]
    assert moves(source) == [(10, 20, 0), (300, 400, duration_ms)]


@pytest.mark.parametrize("caps", [ANDROID, MAC])
def test_drag_with_no_hold_moves_at_once(monkeypatch, caps):
    sources, _ = perform(monkeypatch, caps, "drag_coordinates", 10, 20, 300, 400, 800, 0)
    (source,) = sources.values()
    assert [a["type"] for a in source["actions"]] == ["pointerMove", "pointerDown", "pointerMove", "pointerUp"]


@pytest.mark.parametrize("caps", PHONES)
def test_pinch_moves_two_touch_fingers_that_start_on_different_pixels(monkeypatch, caps):
    sources, _ = perform(monkeypatch, caps, "pinch_coordinates", 500, 900, "out", 2.0)
    assert sorted(sources) == ["finger1", "finger2"]
    assert all(source["parameters"] == {"pointerType": "touch"} for source in sources.values())
    assert moves(sources["finger1"])[0] != moves(sources["finger2"])[0]
    assert [a["type"] for a in sources["finger1"]["actions"]] == [a["type"] for a in sources["finger2"]["actions"]]


@pytest.mark.parametrize("direction, scale", [("out", 2.0), ("out", 5.0), ("in", 0.5), ("in", 0.25)])
def test_pinch_ends_at_the_scale_times_the_start_distance(monkeypatch, direction, scale):
    sources, _ = perform(monkeypatch, ANDROID, "pinch_coordinates", 500, 900, direction, scale)
    assert finger_gap(sources, 1) / finger_gap(sources, 0) == pytest.approx(scale, rel=0.05)


@pytest.mark.parametrize("direction, scale, wide", [("in", 0.5, 0), ("out", 2.0, 1)])
def test_pinch_uses_forty_percent_of_the_window_width_for_the_wide_end(monkeypatch, direction, scale, wide):
    sources, _ = perform(monkeypatch, ANDROID, "pinch_coordinates", 500, 900, direction, scale)
    assert finger_gap(sources, wide) == 400


@pytest.mark.parametrize("direction, scale, wide", [("in", 0.5, 0), ("out", 2.0, 1)])
def test_pinch_takes_the_wide_end_from_the_spread(monkeypatch, direction, scale, wide):
    sources, _ = perform(monkeypatch, ANDROID, "pinch_coordinates", 500, 900, direction, scale, 300)
    assert finger_gap(sources, wide) == 300
    assert finger_gap(sources, 1 - wide) == 150


@pytest.mark.parametrize("direction, scale", [("in", 0.1), ("out", 10.0)])
def test_pinch_keeps_the_fingers_at_least_the_minimum_gap_apart(monkeypatch, direction, scale):
    sources, _ = perform(monkeypatch, ANDROID, "pinch_coordinates", 500, 900, direction, scale, 100)
    assert min(finger_gap(sources, 0), finger_gap(sources, 1)) == MIN_FINGER_GAP_PX


@pytest.mark.parametrize("direction, scale, spread", [("in", 0.5, 8), ("out", 2.0, 8), ("in", 0.25, 30), ("out", 4.0, 30)])
def test_pinch_of_a_tiny_element_still_changes_the_finger_gap_by_the_scale(monkeypatch, direction, scale, spread):
    sources, _ = perform(monkeypatch, ANDROID, "pinch_coordinates", 500, 900, direction, scale, spread)
    start, end = finger_gap(sources, 0), finger_gap(sources, 1)
    assert min(start, end) >= MIN_FINGER_GAP_PX
    assert end / start == pytest.approx(scale, rel=0.05)


@pytest.mark.parametrize("gesture, args", [
    ("long_press_coordinates", (10, 20)),
    ("drag_coordinates", (10, 20, 30, 40)),
    ("pinch_coordinates", (10, 20, "out", 2.0)),
])
@pytest.mark.parametrize("caps", PHONES)
def test_a_gesture_that_fails_midway_releases_the_pointers_and_raises_e0405(monkeypatch, caps, gesture, args):
    server = AppiumServer({"get_window_size": WINDOW, "actions": WebDriverException("device lost")})
    driver = started_driver(monkeypatch, server, caps)
    perform = getattr(driver, gesture)
    with pytest.raises(OpticsError) as caught:
        perform(*args)
    assert caught.value.code == Code.E0405  # the pointers may have moved: a retry would repeat the gesture
    assert [name for name, *_ in server.commands("actions", "clearActionState")] == ["actions", "clearActionState"]


@pytest.mark.parametrize("gesture, args", [
    ("long_press_coordinates", (10, 20)),
    ("drag_coordinates", (10, 20, 30, 40)),
    ("pinch_coordinates", (10, 20, "out", 2.0)),
])
def test_a_gesture_that_could_not_reach_the_server_raises_a_retryable_e0401(monkeypatch, gesture, args):
    unreachable = MaxRetryError(None, "http://appium/session/1/actions", NewConnectionError(None, "refused"))
    server = AppiumServer({"get_window_size": WINDOW, "actions": unreachable})
    perform = getattr(started_driver(monkeypatch, server, ANDROID), gesture)
    with pytest.raises(OpticsError) as caught:
        perform(*args)
    assert caught.value.code == Code.E0401


@pytest.mark.parametrize("direction, scale", [("out", 10.0), ("in", 0.1)])
def test_pinch_that_cannot_keep_its_ratio_in_the_window_is_refused_not_clamped(monkeypatch, direction, scale):
    server = AppiumServer({"get_window_size": {"width": 320, "height": 640}})
    driver = started_driver(monkeypatch, server, ANDROID)
    with pytest.raises(OpticsError) as caught:
        driver.pinch_coordinates(160, 300, direction, scale, 256)
    assert caught.value.code == Code.E0403
    assert not server.commands("actions")


def test_pinch_that_fits_the_window_keeps_its_ratio_exactly(monkeypatch):
    server = AppiumServer({"get_window_size": {"width": 320, "height": 640}})
    sources, _ = perform_on(monkeypatch, server, "pinch_coordinates", 160, 300, "out", 5.0, 256)
    assert finger_gap(sources, 1) / finger_gap(sources, 0) == pytest.approx(5.0, rel=0.02)


@pytest.mark.parametrize("direction, scale", [("in", 0.5), ("out", 2.0)])
@pytest.mark.parametrize("center_x, center_y", [(0, 0), (999, 1999), (5000, -30)])
def test_pinch_keeps_both_fingers_inside_the_window_for_a_centre_at_the_edge(
    monkeypatch, direction, scale, center_x, center_y
):
    sources, _ = perform(monkeypatch, ANDROID, "pinch_coordinates", center_x, center_y, direction, scale, 5000)
    for source in sources.values():
        for x, y, _ in moves(source):
            assert 0 <= x <= WINDOW["width"] - 1
            assert 0 <= y <= WINDOW["height"] - 1
    assert max(finger_gap(sources, 0), finger_gap(sources, 1)) <= WINDOW["width"] - 2


@pytest.mark.parametrize("gesture, args", [
    ("long_press_coordinates", (10, 20)),
    ("drag_coordinates", (10, 20, 30, 40)),
    ("pinch_coordinates", (10, 20, "out", 2.0)),
])
def test_a_tizen_tv_refuses_the_gesture_and_does_not_support_it(monkeypatch, gesture, args):
    server = AppiumServer({"get_window_size": WINDOW})
    driver = started_driver(monkeypatch, server, TIZEN)
    perform = getattr(driver, gesture)
    with pytest.raises(OpticsError) as caught:
        perform(*args)
    assert caught.value.code == Code.E0105
    assert not driver.supports(gesture)
    assert server.commands("actions") == []


def test_a_desktop_does_not_support_pinch_but_supports_the_other_gestures(monkeypatch):
    driver = started_driver(monkeypatch, AppiumServer(), MAC)
    assert [driver.supports(name) for name in ("long_press_coordinates", "drag_coordinates", "pinch_coordinates")] == [
        True, True, False]
    with pytest.raises(OpticsError) as caught:
        driver.pinch_coordinates(10, 20, "out", 2.0)
    assert caught.value.code == Code.E0105
