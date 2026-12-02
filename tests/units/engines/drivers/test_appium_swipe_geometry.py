"""Where an element swipe puts the finger: inside the element, and inside the app."""
import pytest

from optics_framework.engines.drivers import appium as appium_module
from optics_framework.engines.drivers.appium import Appium

SCREEN = {"x": 0, "y": 0, "width": 1080, "height": 2400}
DIRECTIONS = ("up", "down", "left", "right")


class _Element:
    def __init__(self, x, y, width, height):
        self.location = {"x": x, "y": y}
        self.size = {"width": width, "height": height}


@pytest.fixture
def moves(monkeypatch):
    """Drive the real method with a fake pointer and collect the points it moves to."""
    recorded: list[tuple[int, int]] = []

    class FakeSource:
        def create_pointer_move(self, *, duration=0, x=0, y=0, origin=None):
            recorded.append((x, y))

    class FakePointer:
        def __init__(self):
            self.source = FakeSource()

        def move_to_location(self, x, y):
            recorded.append((x, y))
            return self

        def pointer_down(self): return self
        def pointer_up(self): return self
        def pause(self, seconds): return self

    class FakeActions:
        def __init__(self, *args, **kwargs):
            self.pointer_action = FakePointer()

        def perform(self): ...

    monkeypatch.setattr(appium_module, "ActionBuilder", lambda driver, mouse=None: FakeActions())
    return recorded


@pytest.fixture
def driver(monkeypatch):
    instance = object.__new__(Appium)
    # What Appium.__init__ sets without a capture_responses capability; the @network_action
    # wrapper on swipe_element reads both before it hands over to the method.
    instance._capture_responses = False
    instance._network_action_active = False
    monkeypatch.setattr(Appium, "_require_driver", lambda self: object())
    monkeypatch.setattr(Appium, "app_areas", lambda self: [SCREEN])
    instance.event_sdk = type("E", (), {
        "get_current_time_for_events": lambda self: 0,
        "capture_event_with_time_input": lambda self, *args: None,
    })()
    return instance


@pytest.mark.parametrize("direction", DIRECTIONS)
@pytest.mark.parametrize(("x", "y", "width", "height"), [
    pytest.param(0, 0, 1080, 220, id="a row against the top edge"),
    pytest.param(0, 2180, 1080, 220, id="a row against the bottom edge"),
    pytest.param(780, 1000, 300, 200, id="a card against the right edge"),
    pytest.param(390, 1100, 300, 200, id="a card in the middle"),
])
def test_a_swipe_starts_on_the_element(moves, driver, direction, x, y, width, height):
    """The finger goes down on the element, not on its border, whichever way the swipe then travels."""
    driver._swipe_element_by_touch(_Element(x, y, width, height), direction, 300, None)
    start_x, start_y = moves[0]
    assert x < start_x < x + width
    assert y < start_y < y + height


@pytest.mark.parametrize("direction", DIRECTIONS)
@pytest.mark.parametrize("length", [100, 300, 600, 4000])
def test_a_swipe_ends_on_the_screen(moves, driver, direction, length):
    """However long the swipe, it ends somewhere the device can be touched."""
    driver._swipe_element_by_touch(_Element(0, 0, 1080, 220), direction, length, None)
    end_x, end_y = moves[-1]
    assert SCREEN["x"] <= end_x < SCREEN["x"] + SCREEN["width"]
    assert SCREEN["y"] <= end_y < SCREEN["y"] + SCREEN["height"]


@pytest.mark.parametrize(("direction", "axis", "sign"), [
    ("up", 1, -1), ("down", 1, 1), ("left", 0, -1), ("right", 0, 1),
])
def test_a_swipe_travels_the_way_it_was_asked_to(moves, driver, direction, axis, sign):
    """Holding the end on the screen must not shorten the gesture into a press on the spot."""
    driver._swipe_element_by_touch(_Element(300, 1000, 300, 200), direction, 300, None)
    assert (moves[-1][axis] - moves[0][axis]) * sign > 0


@pytest.mark.parametrize("direction", DIRECTIONS)
def test_an_element_already_against_that_edge_is_not_pressed_instead(moves, driver, direction):
    """With no room to travel there is no swipe to make, and a press is not a swipe."""
    driver._swipe_element_by_touch(_Element(0, 0, SCREEN["width"], SCREEN["height"]), direction, 4000, None)
    assert moves == [] or moves[0] != moves[-1]


def test_a_window_away_from_the_origin_keeps_the_swipe_inside_it(moves, driver, monkeypatch):
    """The last touchable pixel is one short of the far edge, wherever the window starts."""
    window = {"x": 100, "y": 200, "width": 800, "height": 600}
    monkeypatch.setattr(Appium, "app_areas", lambda self: [window])
    driver._swipe_element_by_touch(_Element(100, 700, 800, 100), "down", 400, None)
    assert moves[-1] == (500, window["y"] + window["height"] - 1)
