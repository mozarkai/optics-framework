"""Drag, long press and pinch: what each driver offers, and the gestures it sends."""
import asyncio

import pytest

pytest.importorskip("appium")
pytest.importorskip("playwright")
pytest.importorskip("selenium")

from optics_framework.common.config_handler import Config, ConfigHandler  # noqa: E402
from optics_framework.common.error import Code, OpticsError  # noqa: E402
from optics_framework.common.eventSDK import EventSDK  # noqa: E402
from optics_framework.engines.drivers.appium import Appium  # noqa: E402
from optics_framework.engines.drivers.ble import BLEDriver  # noqa: E402
from optics_framework.engines.drivers.playwright import Playwright  # noqa: E402
from optics_framework.engines.drivers.selenium import SeleniumDriver  # noqa: E402

GESTURES = ("long_press", "drag", "pinch", "pinch_element")


def _event_sdk():
    return EventSDK(ConfigHandler(Config()))


# ---------------------------------------------------------------------------
# What each driver offers
# ---------------------------------------------------------------------------

def _appium(platform="Android"):
    return Appium(
        {"url": "http://127.0.0.1:4723", "capabilities": {"platformName": platform}},
        event_sdk=_event_sdk(),
    )


@pytest.mark.parametrize("capability", GESTURES)
def test_appium_offers_every_gesture(capability):
    assert _appium().supports(capability)


@pytest.mark.parametrize("capability", GESTURES)
def test_playwright_offers_every_gesture(capability):
    assert object.__new__(Playwright).supports(capability)


@pytest.mark.parametrize(("capability", "offered"), [
    ("long_press", True),
    ("drag", True),
    ("pinch", False),
    ("pinch_element", False),
])
def test_selenium_offers_a_mouse_drag_and_a_hold_but_no_pinch(capability, offered):
    assert object.__new__(SeleniumDriver).supports(capability) is offered


@pytest.mark.parametrize("capability", GESTURES)
def test_a_bluetooth_keyboard_and_mouse_refuses_every_gesture(capability):
    # A BLE driver is a keyboard and pointer with no touch screen; it cannot
    # be built here without a dongle, so the refusal is checked as behaviour:
    # calling the gesture is refused with E0105, whatever the driver defines.
    driver = object.__new__(BLEDriver)
    call = {
        "long_press": lambda: driver.long_press((10, 10), 1000),
        "drag": lambda: driver.drag((10, 10), (50, 50), 1000),
        "pinch": lambda: driver.pinch(10, 10, "out", 50),
        "pinch_element": lambda: driver.pinch_element("Photo", "out", 50),
    }[capability]
    with pytest.raises(OpticsError) as failure:
        call()
    assert failure.value.code == Code.E0105


# ---------------------------------------------------------------------------
# Playwright: mouse gestures, and CDP touch for pinches
# ---------------------------------------------------------------------------

class FakeMouse:
    def __init__(self):
        self.log = []

    async def move(self, x, y, steps=1):
        self.log.append(("move", x, y, steps))

    async def down(self):
        self.log.append(("down",))

    async def up(self):
        self.log.append(("up",))


class FakeCDPSession:
    def __init__(self, fail_on=None):
        self.sent = []
        self.detached = []
        self.fail_on = fail_on

    async def send(self, method, params=None):
        self.sent.append((method, params))
        if self.fail_on is not None and len(self.sent) == self.fail_on:
            raise RuntimeError("CDP broke")

    async def detach(self):
        self.detached.append(True)


class FakeContext:
    def __init__(self, session):
        self.session = session

    async def new_cdp_session(self, page):
        return self.session


class FakePage:
    def __init__(self, session=None):
        self.mouse = FakeMouse()
        self.context = FakeContext(session or FakeCDPSession())
        self.waited = []
        self.viewport_size = {"width": 1280, "height": 720}

    async def wait_for_timeout(self, ms):
        self.waited.append(ms)

    async def evaluate(self, script, *args):
        return {"width": 1280, "height": 720}


class FakeLocator:
    def __init__(self, box, hit=True, hit_at=None, frame_centre=None):
        self.box = box
        self.hit = hit
        # The point the hit test passes at, when it depends on the point:
        # an element inside an iframe is hit only at its frame-local centre.
        self.hit_at = hit_at
        # The centre its own frame's document sees, when that differs from
        # the main frame's box (an iframe offset from the page origin).
        self.frame_centre = frame_centre
        self.scrolled = []

    async def bounding_box(self, timeout=None):
        return self.box

    async def scroll_into_view_if_needed(self, timeout=None):
        self.scrolled.append(True)

    async def evaluate(self, script, *args):
        if "getBoundingClientRect" in script:
            if self.frame_centre is not None:
                return list(self.frame_centre)
            return [self.box["x"] + self.box["width"] / 2, self.box["y"] + self.box["height"] / 2]
        if self.hit_at is not None:
            return tuple(args[0]) == self.hit_at if args else self.hit
        return self.hit


def _playwright(touch=False, boxes=None, hit=True):
    driver = object.__new__(Playwright)
    driver.page = FakePage()
    driver._touch = touch
    driver.event_sdk = None
    driver.element_timeout_s = lambda: 5
    driver._call_budget_s = lambda seconds: seconds
    driver.run = lambda coro, timeout_s=None: asyncio.run(coro)
    boxes = boxes or {}
    default = FakeLocator({"x": 100, "y": 100, "width": 20, "height": 20}, hit)
    driver._as_locator = lambda element: boxes.get(element, default)
    return driver


def test_a_mouse_drag_moves_from_one_point_to_another_in_steps():
    driver = _playwright()
    driver.drag((10, 20), (80, 90), 500)
    log = driver.page.mouse.log
    assert log[0] == ("move", 10, 20, 1)
    assert log[1] == ("down",)
    assert log[-2] == ("move", 80, 90, 1)
    assert log[-1] == ("up",)
    assert len(log) == 28
    assert driver.page.waited == [20.0] * 25


def test_a_mouse_long_press_holds_for_the_duration_asked():
    driver = _playwright()
    driver.long_press((30, 40), 2500)
    assert driver.page.mouse.log == [("move", 30, 40, 1), ("down",), ("up",)]
    assert driver.page.waited == [2500]


def test_a_drag_between_elements_uses_their_centres():
    boxes = {
        "Milk": FakeLocator({"x": 10, "y": 20, "width": 20, "height": 20}),
        "Bread": FakeLocator({"x": 70, "y": 80, "width": 20, "height": 20}),
    }
    driver = _playwright(boxes=boxes)
    driver.drag("Milk", "Bread", 500)
    moves = [entry for entry in driver.page.mouse.log if entry[0] == "move"]
    assert [(entry[1], entry[2]) for entry in moves] == [(20, 30)] + [(20 + 60 * s / 25, 30 + 60 * s / 25) for s in range(1, 26)]
    assert all(locator.scrolled for locator in boxes.values())


def test_a_touch_profile_refuses_a_drag_and_a_long_press():
    driver = _playwright(touch=True)
    for gesture in (lambda: driver.drag((10, 20), (80, 90), 500), lambda: driver.long_press((30, 40), 1000)):
        with pytest.raises(OpticsError) as failure:
            gesture()
        assert failure.value.code == Code.E0105
    assert driver.page.mouse.log == []


def test_a_point_the_element_does_not_cover_is_refused():
    driver = _playwright(boxes={"Milk": FakeLocator({"x": 10, "y": 20, "width": 20, "height": 20}, hit=False)})
    with pytest.raises(OpticsError) as failure:
        driver.drag("Milk", (80, 90), 500)
    assert failure.value.code == Code.E0401
    assert driver.page.mouse.log == []


def test_a_long_press_on_an_element_an_overlay_covers_is_refused():
    driver = _playwright(boxes={"Menu": FakeLocator({"x": 10, "y": 20, "width": 20, "height": 20}, hit=False)})
    with pytest.raises(OpticsError) as failure:
        driver.long_press("Menu", 1000)
    assert failure.value.code == Code.E0401
    assert driver.page.mouse.log == []


def test_a_drag_may_still_drop_on_an_element_an_overlay_covers():
    boxes = {
        "Milk": FakeLocator({"x": 10, "y": 20, "width": 20, "height": 20}),
        "Bread": FakeLocator({"x": 70, "y": 80, "width": 20, "height": 20}, hit=False),
    }
    driver = _playwright(boxes=boxes)
    driver.drag("Milk", "Bread", 500)
    moves = [entry for entry in driver.page.mouse.log if entry[0] == "move"]
    assert (moves[0][1], moves[0][2]) == (20, 30)
    assert (moves[-1][1], moves[-1][2]) == (80, 90)


def test_a_hit_test_in_an_iframe_uses_the_frames_own_coordinates():
    # The main frame puts the element's centre at (350, 50): it sits in an
    # iframe at x=300, whose own document sees the same element at (50, 50)
    # and only hits it there. The drag goes ahead, and the mouse still uses
    # the main-frame point.
    boxes = {
        "Milk": FakeLocator({"x": 340, "y": 40, "width": 20, "height": 20}, hit_at=(50, 50), frame_centre=(50, 50)),
        "Bread": FakeLocator({"x": 70, "y": 80, "width": 20, "height": 20}),
    }
    driver = _playwright(boxes=boxes)
    driver.drag("Milk", "Bread", 500)
    moves = [entry for entry in driver.page.mouse.log if entry[0] == "move"]
    assert (moves[0][1], moves[0][2]) == (350, 50)
    assert (moves[-1][1], moves[-1][2]) == (80, 90)


class FakeSeleniumDriver:
    """A driver that answers element rects and captures the W3C actions a real ActionChains encodes."""

    def __init__(self, rects):
        self.rects = rects
        self.actions = None

    def execute(self, command, params=None):
        from selenium.webdriver.remote.command import Command

        if command == Command.GET_ELEMENT_RECT:
            return {"value": self.rects[params["id"]]}
        if command == Command.W3C_ACTIONS:
            self.actions = params["actions"]
            return {}
        raise RuntimeError(command)


def test_a_selenium_drag_holds_and_moves_in_steps_over_the_duration():
    from selenium.webdriver.remote.webelement import WebElement

    driver = object.__new__(SeleniumDriver)
    fake = FakeSeleniumDriver({
        "source": {"x": 10, "y": 20, "width": 20, "height": 20},
        "target": {"x": 70, "y": 80, "width": 20, "height": 20},
    })
    driver.driver = fake
    driver.drag(WebElement(fake, "source"), WebElement(fake, "target"), 500)
    pointer = next(source for source in fake.actions if source["type"] == "pointer")
    moves = pointer["actions"]
    down = next(i for i, action in enumerate(moves) if action["type"] == "pointerDown")
    up = next(i for i, action in enumerate(moves) if action["type"] == "pointerUp")
    held = moves[down:up + 1]
    # The drag moves from the source centre (20, 30) to the target centre
    # (80, 90) in 25 steps of whole pixels: no step is fractional, so the
    # pointer ends exactly on the target instead of rounding short.
    steps = [action for action in held if action["type"] == "pointerMove"]
    assert len(steps) == 25
    assert all(isinstance(action["x"], int) and isinstance(action["y"], int) for action in steps)
    assert (sum(action["x"] for action in steps), sum(action["y"] for action in steps)) == (60, 60)
    # The hold lasts the requested 500 ms: each step's move and pause share
    # its 20 ms, instead of the 250 ms default per move.
    assert sum(action.get("duration", 0) for action in held) == 500


def test_a_selenium_drag_from_a_point_is_refused():
    driver = object.__new__(SeleniumDriver)
    driver.driver = object()
    with pytest.raises(OpticsError) as failure:
        driver.drag((10, 20), (80, 90), 500)
    assert failure.value.code == Code.E0105


def test_a_pinch_out_opens_two_fingers_from_the_centre():
    driver = _playwright()
    driver.pinch(110, 110, "out", 50)
    sent = driver.page.context.session.sent
    assert sent[0][1]["touchPoints"] == [{"x": 110, "y": 110, "id": 0}, {"x": 110, "y": 110, "id": 1}]
    assert sent[-2][1]["touchPoints"] == [{"x": -70, "y": 110, "id": 0}, {"x": 290, "y": 110, "id": 1}]
    assert sent[-1] == ("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    assert driver.page.context.session.detached == [True]


def test_a_pinch_element_finds_the_element_then_pinches_it():
    driver = _playwright()
    driver.pinch_element("Map", "in", 50)
    sent = driver.page.context.session.sent
    assert sent[0][1]["touchPoints"] == [{"x": 105, "y": 110, "id": 0}, {"x": 115, "y": 110, "id": 1}]
    assert sent[-2][1]["touchPoints"] == [{"x": 110, "y": 110, "id": 0}, {"x": 110, "y": 110, "id": 1}]
    assert driver.page.context.session.detached == [True]


def test_a_pinch_that_fails_halfway_still_detaches_its_cdp_session():
    driver = _playwright()
    driver.page.context = FakeContext(FakeCDPSession(fail_on=2))
    with pytest.raises(RuntimeError, match="CDP broke"):
        driver.pinch(110, 110, "out", 50)
    assert driver.page.context.session.detached == [True]


def test_a_playwright_pinch_in_a_direction_that_is_not_in_or_out_is_refused():
    driver = _playwright()
    with pytest.raises(OpticsError) as failure:
        driver.pinch(110, 110, "sideways", 50)
    assert failure.value.code == Code.E0403
    assert driver.page.context.session.sent == []
