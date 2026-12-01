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

GESTURES = (
    "drag_element", "drag_coordinates",
    "long_press_element", "long_press_coordinates",
    "pinch_element", "pinch_coordinates",
)


def _event_sdk():
    return EventSDK(ConfigHandler(Config()))


# ---------------------------------------------------------------------------
# What each driver offers
# ---------------------------------------------------------------------------

def _appium(platform="Android"):
    driver = Appium(
        {"url": "http://127.0.0.1:4723", "capabilities": {"platformName": platform}},
        event_sdk=_event_sdk(),
    )
    driver.driver = RecordingDriver(platform)
    return driver


@pytest.mark.parametrize("capability", GESTURES)
def test_appium_offers_every_gesture(capability):
    assert _appium().supports(capability)


@pytest.mark.parametrize("capability", GESTURES)
def test_playwright_offers_every_gesture(capability):
    assert object.__new__(Playwright).supports(capability)


@pytest.mark.parametrize(("capability", "offered"), [
    ("drag_element", True),
    ("long_press_element", True),
    ("drag_coordinates", False),
    ("long_press_coordinates", False),
    ("pinch_element", False),
    ("pinch_coordinates", False),
])
def test_selenium_offers_a_mouse_drag_and_a_hold_but_no_pinch(capability, offered):
    assert object.__new__(SeleniumDriver).supports(capability) is offered


@pytest.mark.parametrize("capability", GESTURES)
def test_a_bluetooth_keyboard_and_mouse_defines_no_gesture(capability):
    # A BLE driver is a keyboard and pointer with no touch screen; it cannot
    # be built here without a dongle, so the check is structural: none of the
    # gesture methods is defined on it, so the interface's E0105 default stands.
    assert capability not in BLEDriver.__dict__


# ---------------------------------------------------------------------------
# Appium: the W3C action payloads
# ---------------------------------------------------------------------------

class RecordingDriver:
    """A driver that keeps the W3C action payloads it is asked to run."""

    def __init__(self, platform="Android"):
        self.capabilities = {"platformName": platform}
        self.actions = []

    def execute(self, command, params=None):
        self.actions.append((command, params))
        return {}


class Element:
    """An element at (x, y) with a size, so its centre is known."""

    def __init__(self, x, y, width=20, height=20):
        self.location = {"x": x, "y": y}
        self.size = {"width": width, "height": height}


def _pointers(driver):
    """The pointer inputs of the one W3C action set the driver ran."""
    assert len(driver.driver.actions) == 1
    return driver.driver.actions[0][1]["actions"]


def _types(actions):
    return [step["type"] for step in actions]


def test_a_drag_holds_before_it_moves_so_a_list_picks_the_row_up():
    appium = _appium()
    appium.drag_element(Element(10, 20), Element(70, 80))
    pointers = _pointers(appium)
    assert len(pointers) == 1
    assert pointers[0]["parameters"]["pointerType"] == "touch"
    steps = pointers[0]["actions"]
    assert _types(steps) == ["pointerMove", "pointerDown", "pause", "pointerMove", "pointerUp"]
    assert (steps[0]["x"], steps[0]["y"]) == (20, 30)
    assert steps[2]["duration"] == 800
    assert (steps[3]["x"], steps[3]["y"]) == (80, 90)


def test_a_long_press_holds_for_the_duration_asked():
    appium = _appium()
    appium.long_press_element(Element(10, 20), duration_ms=2500)
    steps = _pointers(appium)[0]["actions"]
    assert _types(steps) == ["pointerMove", "pointerDown", "pause", "pointerUp"]
    assert steps[2]["duration"] == 2500


def test_a_pinch_in_moves_two_fingers_together_onto_the_centre():
    appium = _appium()
    appium.pinch_element(Element(100, 100), direction="in", distance=100)
    pointers = _pointers(appium)
    assert len(pointers) == 2
    assert [pointer["parameters"]["pointerType"] for pointer in pointers] == ["touch", "touch"]
    first = pointers[0]["actions"]
    second = pointers[1]["actions"]
    assert [(step["x"], step["y"]) for step in first if step["type"] == "pointerMove"] == [(10, 110), (110, 110)]
    assert [(step["x"], step["y"]) for step in second if step["type"] == "pointerMove"] == [(210, 110), (110, 110)]


def test_a_pinch_out_moves_two_fingers_apart_from_the_centre():
    appium = _appium()
    appium.pinch_element(Element(100, 100), direction="out", distance=100)
    pointers = _pointers(appium)
    first = pointers[0]["actions"]
    second = pointers[1]["actions"]
    assert [(step["x"], step["y"]) for step in first if step["type"] == "pointerMove"] == [(110, 110), (10, 110)]
    assert [(step["x"], step["y"]) for step in second if step["type"] == "pointerMove"] == [(110, 110), (210, 110)]


def test_an_appium_pinch_in_a_direction_that_is_not_in_or_out_is_refused():
    appium = _appium()
    with pytest.raises(OpticsError) as failure:
        appium.pinch_element(Element(100, 100), direction="sideways")
    assert failure.value.code == Code.E0403
    assert appium.driver.actions == []


def test_a_pinch_on_a_desktop_session_is_refused_because_a_mouse_has_no_second_finger():
    appium = _appium(platform="Mac")
    with pytest.raises(OpticsError) as failure:
        appium.pinch_element(Element(100, 100))
    assert failure.value.code == Code.E0105


# ---------------------------------------------------------------------------
# Playwright: mouse gestures, and CDP touch for touch profiles and pinches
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
    def __init__(self):
        self.sent = []

    async def send(self, method, params=None):
        self.sent.append((method, params))


class FakeContext:
    def __init__(self):
        self.session = FakeCDPSession()

    async def new_cdp_session(self, page):
        return self.session


class FakePage:
    def __init__(self):
        self.mouse = FakeMouse()
        self.context = FakeContext()
        self.waited = []

    async def wait_for_timeout(self, ms):
        self.waited.append(ms)


class FakeLocator:
    def __init__(self, box):
        self.box = box

    async def bounding_box(self, timeout=None):
        return self.box


def _playwright(touch=False):
    driver = object.__new__(Playwright)
    driver.page = FakePage()
    driver._touch = touch
    driver.event_sdk = None
    driver.element_timeout_s = lambda: 5
    driver._as_locator = lambda element: FakeLocator({"x": 100, "y": 100, "width": 20, "height": 20})
    return driver


def test_a_mouse_drag_moves_from_one_point_to_another():
    driver = _playwright()
    asyncio.run(driver._drag_async((10, 20), (80, 90), 500))
    assert driver.page.mouse.log == [
        ("move", 10, 20, 1), ("down",), ("move", 80, 90, 10), ("up",),
    ]
    assert driver.page.waited == [200, 500]


def test_a_mouse_long_press_holds_for_the_duration_asked():
    driver = _playwright()
    asyncio.run(driver._long_press_async((30, 40), 2500))
    assert driver.page.mouse.log == [("move", 30, 40, 1), ("down",), ("up",)]
    assert driver.page.waited == [2500]


def test_a_touch_drag_sends_touch_events_through_cdp():
    driver = _playwright(touch=True)
    asyncio.run(driver._drag_async((10, 20), (80, 90), 500))
    sent = driver.page.context.session.sent
    assert sent[0] == ("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": 10, "y": 20, "id": 0}]})
    assert sent[-1] == ("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    assert sent[-2][1]["touchPoints"] == [{"x": 80, "y": 90, "id": 0}]
    assert driver.page.mouse.log == []


def test_a_pinch_out_opens_two_fingers_from_the_centre():
    driver = _playwright(touch=True)
    asyncio.run(driver._pinch_async((110, 110), "out", 100, 500))
    sent = driver.page.context.session.sent
    assert sent[0][1]["touchPoints"] == [{"x": 110, "y": 110, "id": 0}, {"x": 110, "y": 110, "id": 1}]
    assert sent[-2][1]["touchPoints"] == [{"x": 10, "y": 110, "id": 0}, {"x": 210, "y": 110, "id": 1}]
    assert sent[-1] == ("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})


def test_a_pinch_element_finds_the_element_then_pinches_it():
    driver = _playwright(touch=True)
    asyncio.run(driver._pinch_element_async("Map", "in", 100, 500, None))
    sent = driver.page.context.session.sent
    assert sent[0][1]["touchPoints"] == [{"x": 10, "y": 110, "id": 0}, {"x": 210, "y": 110, "id": 1}]
    assert sent[-2][1]["touchPoints"] == [{"x": 110, "y": 110, "id": 0}, {"x": 110, "y": 110, "id": 1}]


def test_a_playwright_pinch_in_a_direction_that_is_not_in_or_out_is_refused():
    driver = _playwright(touch=True)
    with pytest.raises(OpticsError) as failure:
        asyncio.run(driver._pinch_async((110, 110), "sideways", 100, 500))
    assert failure.value.code == Code.E0403
    assert driver.page.context.session.sent == []
