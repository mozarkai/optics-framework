"""Playwright long press, drag and pinch: what reaches the page, in which order, and where."""
import asyncio

import pytest

pytest.importorskip("playwright")

from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.engines.drivers.playwright import Playwright, PlaywrightError  # noqa: E402


class Page:
    """A page that records its mouse, its waits and the CDP messages sent to it; ``fail`` makes the nth of a kind raise
    and ``hang`` makes a kind never return."""

    def __init__(self, zoom=1.0, fail=(None, 0), error=None, hang=None, detach_fails=False):
        self.log = []
        self.mouse = self
        self.context = self
        self.zoom = zoom
        self.fail = fail
        self.error = error
        self.hang = hang
        self.detach_fails = detach_fails

    async def _record(self, *entry):
        self.log.append(entry)
        kind, nth = self.fail
        if entry[0] == kind and sum(e[0] == kind for e in self.log) == nth:
            raise PlaywrightError(self.error or f"{kind} failed")
        if entry[0] == self.hang:
            await asyncio.Event().wait()

    async def move(self, x, y):
        await self._record("move", x, y)

    async def down(self):
        await self._record("down")

    async def up(self):
        await self._record("up")

    async def wait_for_timeout(self, ms):
        await self._record("wait", ms)

    async def evaluate(self, script):
        return self.zoom

    async def new_cdp_session(self, page):
        assert page is self
        if self.hang == "new_cdp_session":
            await asyncio.Event().wait()
        return self

    async def send(self, method, params):
        if method == "Input.dispatchTouchEvent":
            await self._record(params["type"], *[(p["x"], p["y"]) for p in params["touchPoints"]])
        else:
            await self._record(method, params)

    async def detach(self):
        await self._record("detach")
        if self.detach_fails:
            raise PlaywrightError("detach failed")


class Events:
    def __init__(self):
        self.captured = []

    def capture_event(self, name):
        self.captured.append(name)


def on_page(page, browser="chromium", touch=False, action_timeout_ms=15000):
    driver = Playwright({"capabilities": {"browser": browser, "action_timeout_ms": action_timeout_ms}}, event_sdk=Events())
    driver.page = page
    driver._touch = touch
    return driver


@pytest.mark.parametrize("touch, zoom, gesture, expected", [
    (False, 1.0, lambda d: d.drag_coordinates(10, 20, 110, 20, duration_ms=100, hold_ms=300, event_name="dragged"),
     [("move", 10, 20), ("down",), ("wait", 300), ("wait", 50.0), ("move", 60.0, 20.0), ("wait", 50.0),
      ("move", 110.0, 20.0), ("up",)]),
    (False, 1.0, lambda d: d.long_press_coordinates(10, 20, duration_ms=1200, event_name="dragged"),
     [("move", 10, 20), ("down",), ("wait", 1200), ("up",)]),
    (True, 0.5, lambda d: d.drag_coordinates(10, 20, 30, 20, duration_ms=100, hold_ms=200, event_name="dragged"),
     [("touchStart", (20.0, 40.0)), ("wait", 200), ("wait", 50.0), ("touchMove", (40.0, 40.0)), ("wait", 50.0),
      ("touchMove", (60.0, 40.0)), ("touchEnd",), ("detach",)]),
    (True, 0.5, lambda d: d.long_press_coordinates(10, 20, duration_ms=1200, event_name="dragged"),
     [("touchStart", (20.0, 40.0)), ("wait", 1200), ("touchEnd",), ("detach",)]),
], ids=["desktop drag", "desktop long press", "zoomed phone drag", "zoomed phone long press"])
def test_a_gesture_holds_then_moves_in_steps_at_page_points_and_records_its_event_once(touch, zoom, gesture, expected):
    driver = on_page(Page(zoom=zoom), touch=touch)
    gesture(driver)
    assert driver.page.log == expected
    assert driver.event_sdk.captured == ["dragged"]


@pytest.mark.parametrize("touch, fail, release", [
    (False, ("down", 1), [("down",), ("up",)]),
    (False, ("move", 2), [("up",)]),
    (True, ("touchStart", 1), [("touchStart", (0.0, 0.0)), ("touchEnd",), ("detach",)]),
    (True, ("touchMove", 1), [("touchEnd",), ("detach",)]),
    (True, ("touchEnd", 1), [("touchEnd",), ("touchCancel",), ("detach",)]),
], ids=["mouse down fails", "mouse move fails", "touch start fails", "touch move fails", "touch end fails"])
def test_the_pointer_is_released_and_the_failure_is_not_retried_when_the_gesture_fails(touch, fail, release):
    page = Page(fail=fail)
    driver = on_page(page, touch=touch)
    with pytest.raises(OpticsError) as raised:
        driver.drag_coordinates(0, 0, 100, 0, duration_ms=100, hold_ms=0)
    assert raised.value.code == Code.E0405
    assert "failed" in raised.value.message
    assert isinstance(raised.value.__cause__, PlaywrightError)
    assert page.log[-len(release):] == release
    assert driver.event_sdk.captured == []


@pytest.mark.parametrize("touch, fail", [(False, ("down", 1)), (True, ("touchEnd", 1))], ids=["desktop", "phone"])
def test_a_failed_long_press_is_not_retried(touch, fail):
    driver = on_page(Page(fail=fail), touch=touch)
    with pytest.raises(OpticsError) as raised:
        driver.long_press_coordinates(0, 0, duration_ms=100, event_name="held")
    assert raised.value.code == Code.E0405
    assert driver.event_sdk.captured == []


@pytest.mark.parametrize("touch", [False, True], ids=["desktop", "phone"])
def test_a_failed_pinch_is_not_retried(touch):
    page = Page(fail=("Input.synthesizePinchGesture", 1))
    driver = on_page(page, touch=touch)
    with pytest.raises(OpticsError) as raised:
        driver.pinch_coordinates(10, 10, "out", 2.0)
    assert raised.value.code == Code.E0405
    assert page.log[-1] == ("detach",)
    assert driver.event_sdk.captured == []


@pytest.mark.parametrize("touch, gesture, fail", [
    (False, lambda d: d.drag_coordinates(0, 0, 10, 0, duration_ms=100, hold_ms=0), ("down", 1)),
    (True, lambda d: d.long_press_coordinates(0, 0, duration_ms=100), ("touchStart", 1)),
    (False, lambda d: d.pinch_coordinates(10, 10, "out", 2.0), ("Input.synthesizePinchGesture", 1)),
], ids=["drag", "phone long press", "pinch"])
def test_a_closed_browser_during_a_gesture_is_raised_as_it_is(touch, gesture, fail):
    driver = on_page(Page(fail=fail, error="Target page, context or browser has been closed"), touch=touch)
    with pytest.raises(PlaywrightError):
        gesture(driver)


@pytest.mark.parametrize("touch, gesture", [
    (True, lambda d: d.long_press_coordinates(0, 0, duration_ms=100)),
    (False, lambda d: d.pinch_coordinates(10, 10, "out", 2.0)),
    (True, lambda d: d.pinch_coordinates(10, 10, "out", 2.0)),
], ids=["phone long press", "desktop pinch", "phone pinch"])
def test_a_detach_that_fails_after_input_is_not_retried(touch, gesture):
    driver = on_page(Page(detach_fails=True), touch=touch)
    with pytest.raises(OpticsError) as raised:
        gesture(driver)
    assert raised.value.code == Code.E0405
    assert "detach failed" in raised.value.message
    assert driver.event_sdk.captured == []


@pytest.mark.parametrize("touch, gesture, fail", [
    (True, lambda d: d.long_press_coordinates(0, 0, duration_ms=100), ("touchStart", 1)),
    (False, lambda d: d.pinch_coordinates(10, 10, "out", 2.0), ("Input.synthesizePinchGesture", 1)),
], ids=["phone long press", "pinch"])
def test_a_detach_that_fails_does_not_replace_the_gesture_failure(touch, gesture, fail):
    driver = on_page(Page(fail=fail, detach_fails=True), touch=touch)
    with pytest.raises(OpticsError) as raised:
        gesture(driver)
    assert raised.value.code == Code.E0405
    assert "detach failed" not in raised.value.message
    assert f"{fail[0]} failed" in raised.value.message


@pytest.mark.parametrize("touch, gesture, hang", [
    (False, lambda d: d.long_press_coordinates(0, 0, duration_ms=100), "wait"),
    (True, lambda d: d.drag_coordinates(0, 0, 10, 0, duration_ms=100, hold_ms=0), "touchMove"),
    (False, lambda d: d.pinch_coordinates(10, 10, "out", 2.0), "Input.synthesizePinchGesture"),
], ids=["desktop long press", "phone drag", "pinch"])
def test_a_gesture_that_times_out_after_input_was_sent_is_not_retried(touch, gesture, hang):
    driver = on_page(Page(hang=hang), touch=touch, action_timeout_ms=50)
    with pytest.raises(OpticsError) as raised:
        gesture(driver)
    assert raised.value.code == Code.E0405
    assert driver.event_sdk.captured == []


@pytest.mark.parametrize("touch, hang", [(False, "move"), (True, "new_cdp_session")], ids=["desktop", "phone"])
def test_a_gesture_that_times_out_before_any_input_can_be_retried(touch, hang):
    driver = on_page(Page(hang=hang), touch=touch, action_timeout_ms=50)
    with pytest.raises(OpticsError) as raised:
        driver.long_press_coordinates(0, 0, duration_ms=100)
    assert raised.value.code == Code.E0102


@pytest.mark.parametrize("touch, zoom, expected", [
    (False, 1.0, {"x": 100, "y": 200, "scaleFactor": 0.5, "gestureSourceType": "mouse"}),
    (True, 0.5, {"x": 200.0, "y": 400.0, "scaleFactor": 0.5, "gestureSourceType": "touch"}),
], ids=["desktop", "zoomed phone"])
def test_a_pinch_sends_the_finger_distance_ratio_as_the_scale_factor(touch, zoom, expected):
    driver = on_page(Page(zoom=zoom), touch=touch)
    driver.pinch_coordinates(100, 200, "in", 0.5, spread=300, event_name="pinched")
    assert driver.page.log == [("Input.synthesizePinchGesture", expected), ("detach",)]
    assert driver.event_sdk.captured == ["pinched"]


GESTURES = {
    "long_press_coordinates": lambda d: d.long_press_coordinates(10, 10, duration_ms=1),
    "drag_coordinates": lambda d: d.drag_coordinates(10, 10, 20, 20, duration_ms=1, hold_ms=0),
    "pinch_coordinates": lambda d: d.pinch_coordinates(10, 10, "out", 2.0),
}


@pytest.mark.parametrize("browser, touch, capability, supported, browser_named", [
    ("firefox", False, "pinch_coordinates", False, "firefox"),
    ("webkit", True, "pinch_coordinates", False, "webkit"),
    ("webkit", True, "long_press_coordinates", False, "webkit"),
    ("firefox", True, "drag_coordinates", False, "firefox"),
    ("firefox", False, "drag_coordinates", True, None),
    ("webkit", False, "long_press_coordinates", True, None),
    ("chromium", True, "long_press_coordinates", True, None),
    ("chromium", True, "pinch_coordinates", True, None),
])
def test_supports_agrees_with_what_the_gesture_does(browser, touch, capability, supported, browser_named):
    driver = on_page(Page(), browser=browser, touch=touch)
    assert driver.supports(capability) is supported
    if supported:
        GESTURES[capability](driver)
        assert driver.page.log
        return
    with pytest.raises(OpticsError) as refused:
        GESTURES[capability](driver)
    assert refused.value.code == Code.E0105
    assert browser_named in str(refused.value)
    assert driver.page.log == []
