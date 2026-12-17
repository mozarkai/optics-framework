"""Where Swipe From Element puts the finger: inside the element, and inside the app."""
import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.engines.drivers import appium as appium_module
from optics_framework.engines.drivers.appium import Appium

SCREEN = {"x": 0, "y": 0, "width": 1080, "height": 2400}
DIRECTIONS = ("up", "down", "left", "right")
# An element one pixel wide or tall, pressed against the edge the swipe travels toward.
AGAINST_THE_EDGE = {
    "up": (0, 0, 1080, 1),
    "down": (0, SCREEN["height"] - 1, 1080, 1),
    "left": (0, 0, 1, 2400),
    "right": (SCREEN["width"] - 1, 0, 1, 2400),
}


class _Element:
    def __init__(self, x, y, width, height):
        self.location = {"x": x, "y": y}
        self.size = {"width": width, "height": height}


@pytest.fixture
def moves(monkeypatch):
    """The points the gesture moves to, collected from a fake pointer."""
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
    """An Appium driver on a phone, so swipe_element takes the touch path."""
    instance = object.__new__(Appium)
    # What Appium.__init__ sets without a capture_responses capability; the @network_action
    # wrapper on swipe_element reads both before it hands over to the method.
    instance._capture_responses = False
    instance._network_action_active = False
    monkeypatch.setattr(Appium, "_require_driver", lambda self: object())
    monkeypatch.setattr(Appium, "_active_platform", lambda self: "android")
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
    driver.swipe_element(_Element(x, y, width, height), direction, 300)
    start_x, start_y = moves[0]
    assert x < start_x < x + width
    assert y < start_y < y + height


@pytest.mark.parametrize("direction", DIRECTIONS)
@pytest.mark.parametrize("length", [100, 300, 600, 4000])
def test_a_swipe_ends_on_the_screen(moves, driver, direction, length):
    driver.swipe_element(_Element(0, 0, 1080, 220), direction, length)
    end_x, end_y = moves[-1]
    assert SCREEN["x"] <= end_x < SCREEN["x"] + SCREEN["width"]
    assert SCREEN["y"] <= end_y < SCREEN["y"] + SCREEN["height"]


@pytest.mark.parametrize(("direction", "axis", "sign"), [
    ("up", 1, -1), ("down", 1, 1), ("left", 0, -1), ("right", 0, 1),
])
def test_a_swipe_travels_the_way_it_was_asked_to(moves, driver, direction, axis, sign):
    driver.swipe_element(_Element(300, 1000, 300, 200), direction, 300)
    assert len(moves) >= 2
    assert (moves[-1][axis] - moves[0][axis]) * sign > 0


@pytest.mark.parametrize("direction", DIRECTIONS)
def test_an_element_already_against_that_edge_is_refused_not_pressed(moves, driver, direction):
    """Clamping the end can land it on the start, and a press on the spot would report a swipe that never happened."""
    flush = _Element(*AGAINST_THE_EDGE[direction])
    with pytest.raises(OpticsError) as refused:
        driver.swipe_element(flush, direction, 300)
    assert refused.value.code == Code.E0401
    assert moves == []


def test_an_element_reaching_past_the_window_is_touched_where_it_shows(moves, driver):
    """Only the part inside the window can be touched, so the centre comes from that part."""
    driver.swipe_element(_Element(0, 2000, 1080, 4000), "up", 300)
    assert moves[0] == (540, (2000 + SCREEN["height"]) // 2)


def test_a_window_away_from_the_origin_keeps_the_swipe_inside_it(moves, driver, monkeypatch):
    window = {"x": 100, "y": 200, "width": 800, "height": 600}
    monkeypatch.setattr(Appium, "app_areas", lambda self: [window])
    driver.swipe_element(_Element(100, 700, 800, 100), "down", 400)
    assert moves[-1] == (500, window["y"] + window["height"] - 1)
