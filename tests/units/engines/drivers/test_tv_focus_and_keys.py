"""A TV has no pointer: the driver walks D-pad focus onto an element and ENTER selects it.

``TvWebApp`` takes the script runner, the remote press and the event SDK as arguments, so a
screen of focusable tiles and a recorded list of key presses stand in for the TV.
"""
import re

import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.utils import SpecialKey
from optics_framework.engines.drivers.appium_tv import (
    W3C_ELEMENT,
    TvWebApp,
    _FIELD_FOR_JS,
    _FIELD_TEXT_JS,
    _FOCUS_JS,
    _KEY_JS,
    directions,
)

pytestmark = pytest.mark.white_box

STAMP = "2026-12-04T00:00:00Z"


class Node:
    """One element of the TV's page, as the driver gets it back from a lookup."""

    def __init__(self, name: str, left: float, tag: str = "DIV", text: str = "", char: str | None = None):
        self.id = name
        self.tag_name = tag
        self.rect = (left, 0.0, 100.0, 50.0)
        self.text = text
        self.char = char
        self.typed: list[str] = []

    def send_keys(self, value):
        self.typed.append(value)
        self.text += str(value)


def a_keyboard(letters: str, backspace: bool = True) -> list[Node]:
    """One key per letter, laid out in a row, with a backspace key after them."""
    keys = [Node(f"key-{c}", left=n * 100.0, text=c, char=c) for n, c in enumerate(letters)]
    if backspace:
        keys.append(Node("key-back", left=len(letters) * 100.0, text="Backspace", char="\b"))
    return keys


class Events:
    """The event SDK the driver stamps a selection with; counts the presses each stamp was asked for after."""

    def __init__(self, presses: list[str]):
        self._presses = presses
        self.captured: list[tuple[str, object]] = []
        self.stamped_after: list[int] = []

    def get_current_time_for_events(self):
        self.stamped_after.append(len(self._presses))
        return STAMP

    def capture_event_with_time_input(self, name, timestamp):
        self.captured.append((name, timestamp))

    def capture_event(self, name):
        self.captured.append((name, None))


class Screen:
    """A row of tiles the remote walks through, and the arguments each script call arrived with."""

    def __init__(self, tiles: list[Node], focus: int = 0):
        self.tiles = tiles
        self.focus = focus
        self.presses: list[str] = []
        self.refs: list[object] = []
        self.shown = set(tiles)
        self.events = Events(self.presses)
        self.field: Node | None = None
        self.deaf = False

    def press(self, key: str) -> None:
        self.presses.append(key)
        step = {"RIGHT": 1, "LEFT": -1}.get(key)
        if step is not None:
            self.focus = max(0, min(len(self.tiles) - 1, self.focus + step))
        elif key == "ENTER":
            self._key_struck(self.tiles[self.focus])

    def _key_struck(self, node: Node) -> None:
        """ENTER on an on-screen keyboard key writes into the field the keyboard serves."""
        if self.field is None or node.char is None or self.deaf:
            return
        self.field.text = self.field.text[:-1] if node.char == "\b" else self.field.text + node.char

    def _node(self, ref):
        wanted = ref.get(W3C_ELEMENT) if isinstance(ref, dict) else getattr(ref, "id", None)
        reachable = self.tiles + ([self.field] if self.field else [])
        return next((t for t in reachable if t.id == wanted), None)

    def script(self, js: str, *args):
        self.refs.extend(args)
        if js == _FOCUS_JS:
            target = self._node(args[0])
            here = self.tiles[self.focus]
            return {
                "focused": list(here.rect),
                "how": "dom",
                "markers": [],
                "text": here.id,
                "on_target": target is here,
                "target": list(target.rect) if target in self.shown else None,
                "centre": [960.0, 540.0, 1.0, 1.0],
            }
        if js == _FIELD_FOR_JS:
            return self._node(args[0])
        if js == _FIELD_TEXT_JS:
            node = self._node(args[0])
            return node.text if node else ""
        if js == _KEY_JS:
            return [self._key_for(*args[:2]), any(t.char for t in self.tiles)]
        raise AssertionError(f"the fake TV got an unexpected script: {js[:40]}")

    def _key_for(self, want, names):
        """The keyboard key the driver asked for, by the character it types or by a name pattern."""
        if names:
            wanted = {str(n) for n in names}
            return next((t for t in self.tiles if t.char in wanted), None)
        if want.get("regex"):
            pattern = re.compile(want["regex"], re.IGNORECASE)
            return next((t for t in self.tiles if t.char and pattern.search(t.text)), None)
        return None


def tv_with(tiles: list[Node], focus: int = 0) -> tuple[TvWebApp, Screen]:
    screen = Screen(tiles, focus)
    return TvWebApp(screen.script, screen.press, screen.events), screen


def a_row(count: int = 4) -> list[Node]:
    return [Node(f"tile-{n}", left=n * 100.0) for n in range(count)]


def test_focus_walks_right_to_the_target_and_enter_selects_it():
    tiles = a_row()
    app, screen = tv_with(tiles)

    app.press_element(tiles[3], repeat=1)

    assert screen.focus == 3
    assert screen.presses == ["RIGHT", "RIGHT", "RIGHT", "ENTER"]


def test_focus_walks_left_when_the_target_is_behind_it():
    tiles = a_row()
    app, screen = tv_with(tiles, focus=3)

    app.press_element(tiles[0], repeat=1)

    assert screen.presses == ["LEFT", "LEFT", "LEFT", "ENTER"]


def test_a_repeat_selects_the_element_that_many_times_without_walking_again():
    tiles = a_row()
    app, screen = tv_with(tiles)

    app.press_element(tiles[1], repeat=3)

    assert screen.presses == ["RIGHT", "ENTER", "ENTER", "ENTER"]


def test_focus_on_the_target_already_presses_enter_and_no_direction():
    tiles = a_row()
    app, screen = tv_with(tiles, focus=2)

    app.press_element(tiles[2], repeat=1)

    assert screen.presses == ["ENTER"]


@pytest.mark.parametrize(
    ("event_name", "captured"),
    [(None, []), ("tile opened", [("tile opened", STAMP)])],
)
def test_a_selection_stamps_the_time_before_pressing_whether_or_not_it_names_an_event(event_name, captured):
    tiles = a_row()
    app, screen = tv_with(tiles)

    app.press_element(tiles[1], repeat=2, event_name=event_name)

    # One stamp, taken after the walk and before the first ENTER, so an event captured afterwards
    # times the press itself and not the work that followed it.
    assert screen.events.stamped_after == [1]
    assert screen.events.captured == captured


def test_an_element_the_screen_does_not_show_fails_the_step():
    tiles = a_row()
    app, screen = tv_with(tiles)
    screen.shown = set()

    with pytest.raises(OpticsError) as caught:
        app.press_element(tiles[3], repeat=1)

    assert caught.value.code is Code.E0201
    assert screen.presses == []


def test_the_driver_sends_the_legacy_element_key_the_tv_chromedriver_reads():
    tiles = a_row()
    app, screen = tv_with(tiles)

    app.get_text_element(tiles[1])

    sent = [ref for ref in screen.refs if isinstance(ref, dict)]
    assert sent
    assert all(ref["ELEMENT"] == ref[W3C_ELEMENT] for ref in sent)


def test_get_text_reads_what_the_field_holds():
    field = Node("field", left=0.0, tag="INPUT", text="Jane")
    app, _ = tv_with([field])

    assert app.get_text_element(field) == "Jane"


@pytest.mark.parametrize(
    ("tag", "key", "typed", "pressed"),
    [
        ("INPUT", SpecialKey.ENTER, "", None),
        ("INPUT", SpecialKey.TAB, "", None),
        ("INPUT", SpecialKey.BACKSPACE, "", None),
        ("INPUT", SpecialKey.ESCAPE, "", None),
        ("DIV", SpecialKey.ESCAPE, None, "BACK"),
        ("DIV", SpecialKey.UP, None, "UP"),
        ("DIV", SpecialKey.DOWN, None, "DOWN"),
        ("DIV", SpecialKey.LEFT, None, "LEFT"),
        ("DIV", SpecialKey.RIGHT, None, "RIGHT"),
    ],
)
def test_a_special_key_reaches_the_field_or_the_remote(tag, key, typed, pressed):
    field = Node("field", left=0.0, tag=tag)
    app, screen = tv_with([field])

    app.enter_text_element(field, key)

    assert field.typed == ([typed] if typed else [])
    assert screen.presses == ([pressed] if pressed else [])


@pytest.mark.parametrize("key", [SpecialKey.HOME, SpecialKey.PAGE_UP, SpecialKey.F1, SpecialKey.VOLUME_UP])
def test_a_key_neither_the_remote_nor_the_keyboard_has_is_refused(key):
    field = Node("field", left=0.0, tag="INPUT")
    app, screen = tv_with([field])

    with pytest.raises(OpticsError) as caught:
        app.enter_text_element(field, key)

    assert caught.value.code is Code.E0105
    assert field.typed == []
    assert screen.presses == []


def test_a_real_input_takes_the_text_without_walking_a_keyboard():
    field = Node("field", left=0.0, tag="INPUT")
    app, screen = tv_with([field])

    app.enter_text_element(field, "trail runner")

    assert field.typed == ["trail runner"]
    assert screen.presses == []


def test_a_real_input_is_cleared_in_place():
    field = Node("field", left=0.0, tag="INPUT", text="old")
    field.clear = lambda: setattr(field, "text", "")
    app, screen = tv_with([field])

    app.clear_text_element(field)

    assert field.text == ""
    assert screen.presses == []


def tv_with_keyboard(letters: str = "trailu n", holds: str = "") -> tuple[TvWebApp, Screen, Node]:
    """A TV showing an app-drawn field and an on-screen keyboard, with nothing focused but the first key."""
    keys = a_keyboard(letters)
    app, screen = tv_with(keys)
    screen.field = Node("field", left=0.0, tag="DIV", text=holds)
    return app, screen, screen.field


def test_typing_on_an_app_keyboard_walks_to_each_key_and_the_field_shows_the_text():
    app, screen, field = tv_with_keyboard()

    app.enter_text_element(field, "rat")

    assert field.text == "rat"
    assert screen.presses.count("ENTER") == 3


def test_a_character_the_on_screen_keyboard_has_no_key_for_fails_the_step():
    app, screen, field = tv_with_keyboard(letters="abc")

    with pytest.raises(OpticsError) as caught:
        app.enter_text_element(field, "z")

    assert caught.value.code is Code.E0201


def test_typing_that_never_reaches_the_field_does_not_let_a_retry_type_it_again():
    app, screen, field = tv_with_keyboard()
    screen.deaf = True

    with pytest.raises(OpticsError) as caught:
        app.enter_text_element(field, "rat")

    assert caught.value.code is Code.E0405
    assert field.text == ""


def test_clearing_an_app_drawn_field_presses_backspace_until_the_text_stops_changing():
    app, screen, field = tv_with_keyboard(holds="rat")

    app.clear_text_element(field)

    assert field.text == ""
    # The loop learns the field is empty only from a press that changes nothing, so it costs one press per
    # character plus one. Each press is about a second on a real TV, so the extra one is worth keeping in view.
    assert screen.presses.count("ENTER") == len("rat") + 1


def test_clearing_a_field_the_backspace_does_not_reach_is_reported():
    app, screen, field = tv_with_keyboard(holds="rat")
    screen.deaf = True

    app.clear_text_element(field)

    assert field.text == "rat"


@pytest.mark.parametrize(
    ("name", "focused", "target", "first"),
    [
        ("straight right", (0, 0, 10, 10), (100, 0, 10, 10), "RIGHT"),
        ("straight left", (100, 0, 10, 10), (0, 0, 10, 10), "LEFT"),
        ("straight below", (0, 0, 10, 10), (0, 100, 10, 10), "DOWN"),
        ("straight above", (0, 100, 10, 10), (0, 0, 10, 10), "UP"),
        ("mostly right, a little down", (0, 0, 10, 10), (200, 20, 10, 10), "RIGHT"),
        ("mostly down, a little right", (0, 0, 10, 10), (20, 200, 10, 10), "DOWN"),
        ("touching on the same row", (0, 0, 10, 10), (10, 0, 10, 10), "RIGHT"),
        ("overlapping on x, below", (0, 0, 100, 10), (50, 100, 100, 10), "DOWN"),
    ],
)
def test_the_first_key_points_at_the_target(name, focused, target, first):
    assert directions(focused, target)[0] == first, name


def test_a_target_the_focus_already_covers_needs_no_key():
    assert directions((0, 0, 10, 10), (0, 0, 10, 10)) == []
