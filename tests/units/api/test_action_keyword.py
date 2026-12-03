"""ActionKeyword on a fake phone: the real strategies over a fake driver and element source."""
import asyncio
from dataclasses import dataclass

import pytest

from optics_framework.common.error import Code, OpticsError
from tests.units.fakes import Layer, Node, Phone, PhoneDriver, ScriptedModel, phone_keywords

COUNTRY = (50, 10)


@pytest.fixture
def keywords(tmp_path, fake_time):
    def build(*nodes, drawing=0, below=(), far=0, **options):
        phone = Phone(nodes, below=below, drawing=drawing, far=far)
        return phone, phone_keywords(phone, tmp_path, **options).action_keyword
    return build


class TestPressElement:
    def test_the_event_name_reaches_the_driver(self, keywords):
        phone, action = keywords(Node("Pay", (60, 80)))
        action.press_element("Pay", event_name="paid")
        assert (phone.taps, phone.named) == ([(60, 80)], ["paid"])

    def test_a_point_on_a_web_page_is_pressed(self, keywords):
        phone, action = keywords(Node("Pay", (60, 80), web=True))
        action.press_element("Pay")
        assert phone.taps == [(60, 80)]

    def test_a_session_that_ends_during_the_lookup_stops_the_step_as_a_dead_session(self, keywords):
        phone, action = keywords(Node("Pay", (60, 80)))
        phone.gone = True
        with pytest.raises(OpticsError) as caught:
            action.press_element("Pay")
        assert caught.value.code == Code.E0106


    def test_a_text_the_camera_reads_once_the_screen_has_drawn_it(self, keywords):
        phone, action = keywords(Node("Pay", (60, 80)), drawing=2, camera=True, ocr=True)
        action.press_element("Pay")
        assert phone.taps == [(60, 80)]

    @pytest.mark.parametrize(("options", "waited"), [
        pytest.param({"camera": True, "ocr": True}, True, id="the camera looks again until its wait runs out"),
        pytest.param({"ocr": True}, False, id="a source that reads the app fails at once"),
    ])
    def test_a_text_that_never_shows(self, keywords, fake_time, options, waited):
        phone, action = keywords(Node("Pay", (60, 80)), drawing=99, **options)
        with pytest.raises(OpticsError) as missed:
            action.press_element("Pay")
        assert (missed.value.code, fake_time.now > 1, phone.taps) == (Code.E0201, waited, [])


class TestLongPressElement:
    def test_the_press_reaches_the_centre_plus_the_offset_for_its_duration(self, keywords):
        phone, action = keywords(Node("Row", (60, 80)))
        action.long_press_element("Row", duration_ms="1500", offset_x="3", offset_y="-2", event_name="held")
        assert (phone.gestures, phone.named) == ([("long_press", 63, 78, 1500)], ["held"])


class Page:
    """A Selenium page: it measures an element as a 10 x 10 box at its position and says whether a point reaches it."""

    def __init__(self, node):
        self.node = node

    def execute_script(self, _script, _element, *args):
        if len(args) == 1:
            return [*self.node.location.values(), 10, 10]
        return not self.node.covered


class Locator:
    """A Playwright locator that is measured as a 10 x 10 box and says whether a point reaches it."""

    def __init__(self, node):
        self.node = node
        self.page = self

    async def scroll_into_view_if_needed(self):
        return None

    async def bounding_box(self):
        return {**self.node.location, "width": 10, "height": 10}

    async def evaluate(self, _script, _point=None):
        if _point is None:
            return [1, 0, 0]
        return not self.node.covered


@dataclass(eq=False)
class WebNode(Node):
    """An element handle of a web driver: ``covered`` means that another element is on top of it."""

    covered: bool = False
    driver: str = "selenium"

    @property
    def parent(self):
        return Page(self) if self.driver == "selenium" else None

    def __getattr__(self, name):
        if self.driver == "playwright" and name in ("bounding_box", "evaluate", "page", "scroll_into_view_if_needed"):
            return getattr(Locator(self), name)
        raise AttributeError(name)


@pytest.fixture(params=["selenium", "playwright"])
def web(request, monkeypatch):
    monkeypatch.setattr(PhoneDriver, "run", lambda _self, coro: asyncio.run(coro), raising=False)
    return request.param


class TestGesturesOnAWebPage:
    GESTURES = {
        "long_press": lambda action: action.long_press_element("Row", offset_x="2"),
        "drag": lambda action: action.drag_from_element("Row", "Slot", duration_ms="900", hold_ms="0"),
        "pinch": lambda action: action.pinch_element("Row", "out"),
    }

    @pytest.mark.parametrize("gesture", GESTURES)
    def test_an_element_that_nothing_covers_gets_the_gesture(self, keywords, web, gesture):
        phone, action = keywords(WebNode("Row", (20, 30), driver=web), WebNode("Slot", (70, 90), driver=web))
        self.GESTURES[gesture](action)
        assert len(phone.gestures) == 1

    @pytest.mark.parametrize("gesture", GESTURES)
    def test_an_element_that_another_one_covers_is_skipped_and_gets_no_input(self, keywords, web, gesture):
        phone, action = keywords(
            WebNode("Row", (20, 30), driver=web, covered=True), WebNode("Slot", (70, 90), driver=web)
        )
        with pytest.raises(OpticsError) as failure:
            self.GESTURES[gesture](action)
        assert (failure.value.code, phone.gestures) == (Code.X0201, [])

    def test_a_covered_drop_target_gets_no_input(self, keywords, web):
        phone, action = keywords(
            WebNode("Row", (20, 30), driver=web), WebNode("Slot", (70, 90), driver=web, covered=True)
        )
        with pytest.raises(OpticsError) as failure:
            action.drag_from_element("Row", "Slot")
        assert (failure.value.code, phone.gestures) == (Code.X0201, [])


class TestSelfHealGestures:
    def test_a_failed_press_heals_by_pinching_the_map_and_the_model_is_offered_the_pinch(self, tmp_path, fake_time):
        phone = Phone([Node("Map", (60, 80))])
        pinch = {"action": "keyword", "keyword": "pinch_element", "params": ["Map", "out", "3"], "completed": True,
                 "reason": "zoom in on the map"}
        model = ScriptedModel(pinch)
        action = phone_keywords(phone, tmp_path, llm=model).action_keyword
        action.press_element("Zoom")
        assert phone.gestures[0][:5] == ("pinch", 60, 80, "out", 3.0)
        assert "pinch_element" in model.prompts[0]


class TestDragFromElement:
    def test_the_drag_runs_from_one_centre_to_the_other_with_its_timing(self, keywords):
        phone, action = keywords(Node("Card", (20, 30)), Node("Slot", (70, 90)))
        action.drag_from_element("Card", "Slot", duration_ms="900", hold_ms="0", event_name="moved")
        assert (phone.gestures, phone.named) == ([("drag", 20, 30, 70, 90, 900, 0)], ["moved"])

    def test_a_destination_that_is_missing_is_named_and_nothing_is_sent(self, keywords):
        phone, action = keywords(Node("Card", (20, 30)))
        with pytest.raises(OpticsError) as failure:
            action.drag_from_element("Card", "Slot")
        assert (failure.value.code, "Slot" in str(failure.value), phone.gestures) == (Code.E0201, True, [])


class TestPinchElement:
    @pytest.mark.parametrize(("direction", "scale", "ratio"), [
        pytest.param("out", "2", 2.0, id="spreading zooms in by the scale"),
        pytest.param("in", "2", 0.5, id="a scale above 1 with in is its inverse"),
        pytest.param(" IN ", "0.25", 0.25, id="a scale below 1 with in is kept"),
    ])
    def test_the_ratio_and_a_spread_of_the_elements_width(self, keywords, direction, scale, ratio):
        phone, action = keywords(Node("Map", (40, 60)))
        action.pinch_element("Map", direction, scale, event_name="zoomed")
        assert (phone.gestures, phone.named) == ([("pinch", 40, 60, direction.strip().lower(), ratio, 8)], ["zoomed"])

    def test_a_point_the_camera_reads_has_no_spread(self, keywords):
        phone, action = keywords(Node("Map", (40, 60), ocr=True), camera=True, ocr=True)
        action.pinch_element("Map", "out")
        assert phone.gestures == [("pinch", 40, 60, "out", 2.0, None)]


class TestGestureKeywordsRefuse:
    CALLS = {
        "long_press": lambda action, **bad: action.long_press_element("Row", **bad),
        "drag": lambda action, **bad: action.drag_from_element("Row", "Row", **bad),
        "pinch": lambda action, **bad: action.pinch_element("Row", **{"direction": "in", **bad}),
    }

    @pytest.mark.parametrize(("gesture", "bad"), [
        pytest.param("long_press", {"duration_ms": "0"}, id="a long press of no time"),
        pytest.param("long_press", {"offset_x": "left"}, id="an offset that is not a number"),
        pytest.param("drag", {"duration_ms": "60001"}, id="a drag that takes too long"),
        pytest.param("drag", {"hold_ms": "-1"}, id="a negative hold"),
        pytest.param("pinch", {"direction": "sideways"}, id="a direction that is neither in nor out"),
        pytest.param("pinch", {"scale": "1"}, id="a scale of 1"),
        pytest.param("pinch", {"scale": "11"}, id="a scale above 10"),
    ])
    def test_bad_params_fail_before_any_lookup(self, keywords, gesture, bad):
        phone, action = keywords(Node("Row", (60, 80)))
        with pytest.raises(OpticsError) as failure:
            self.CALLS[gesture](action, **bad)
        assert (failure.value.code, phone.lookups, phone.gestures) == (Code.E0403, [], [])

    @pytest.mark.parametrize("gesture", ["long_press", "drag", "pinch"])
    def test_a_driver_without_the_gesture_fails_before_any_lookup(self, tmp_path, fake_time, gesture):
        phone = Phone([Node("Row", (60, 80))])
        action = phone_keywords(phone, tmp_path, gestures=False).action_keyword
        with pytest.raises(OpticsError) as failure:
            self.CALLS[gesture](action)
        assert (failure.value.code, phone.lookups) == (Code.E0105, [])


class TestEnterText:
    FIELDS = (Node("field", (5, 50)), Node("field", (50, 20)), Node("field", (50, 80)))

    @pytest.mark.parametrize(("args", "typed_at"), [
        pytest.param({}, (5, 50), id="the first match"),
        pytest.param({"index": "2"}, (50, 80), id="the match an index names"),
        pytest.param({"aoi_x": "10", "index": "1"}, (50, 20), id="a match inside the area of interest"),
    ])
    def test_the_field_it_types_into(self, keywords, args, typed_at):
        phone, action = keywords(*self.FIELDS)
        action.enter_text("field", "hello", **args)
        assert phone.typed == [(typed_at, "hello")]

    def test_a_match_outside_the_area_of_interest(self, keywords):
        phone, action = keywords(*self.FIELDS)
        with pytest.raises(OpticsError) as failure:
            action.enter_text("field", "hello", aoi_x="10")
        assert failure.value.code == Code.E0201
        assert phone.typed == []


class TestSelectDropdownOption:
    def test_an_option_the_list_does_not_have(self, keywords):
        options = Layer([Node("list", (50, 60), kind="android.widget.ListView"), Node("Only Option", (50, 40))], hides=False)
        phone, action = keywords(Node("Country", COUNTRY, opens=options))
        with pytest.raises(OpticsError) as failure:
            action.select_dropdown_option("Country", "Missing Option", timeout="30")
        assert (failure.value.code, failure.value.message) == (Code.E0201, (
            "Option 'Missing Option' not found in dropdown 'Country'. Available options: ['list', 'Only Option', 'Country']"))
        assert phone.taps == [COUNTRY]
        assert phone.swipes == [(50, 60, "up", 5)]


class TestSwipeUntilElementAppears:
    def test_an_element_already_shown(self, keywords):
        phone, action = keywords(Node("Terms", (50, 50)))
        action.swipe_until_element_appears("Terms", "up", "10")
        assert phone.swipes == []


class TestScrollUntilElementAppears:
    def test_an_element_several_scrolls_down(self, keywords):
        phone, action = keywords(Node("Feed", (50, 50)), below=[Node("Add to cart", (50, 60))], far=3, camera=True, ocr=True)
        action.scroll_until_element_appears("Add to cart", "down", "10")
        assert phone.swipes == ["down"] * 4


class TestDirections:
    @pytest.mark.parametrize(("method", "args"), [
        pytest.param("scroll", ("dwon",), id="Scroll,dwon"),
        pytest.param("swipe", ("10", "20", "sideways"), id="a swipe"),
        pytest.param("swipe_by_percentage", ("50", "50", "dwon"), id="a swipe by percentage"),
        pytest.param("swipe_from_element", ("Terms", "diagonal", "100"), id="a swipe from an element"),
        pytest.param("scroll_from_element", ("Terms", "", "100"), id="an empty direction"),
        pytest.param("swipe_until_element_appears", ("Terms", "dwon", "10"), id="a swipe until an element already shown"),
        pytest.param("scroll_until_element_appears", ("Terms", None, "10"), id="a missing direction"),
        pytest.param("scroll", (3,), id="a number"),
    ])
    def test_an_unknown_direction_fails_before_anything_is_located_or_moved(self, keywords, method, args):
        phone, action = keywords(Node("Terms", (50, 50)))
        keyword = getattr(action, method)
        with pytest.raises(OpticsError) as refused:
            keyword(*args)
        assert refused.value.code == Code.E0403
        assert refused.value.message.startswith("'direction' must be one of up, down, left, right, got ")
        assert (phone.swipes, phone.lookups, phone.captures) == ([], [], 0)

    @pytest.mark.parametrize(("method", "args", "moved"), [
        pytest.param("scroll", ("up",), ["up"], id="scroll up"),
        pytest.param("scroll", ("down",), ["down"], id="scroll down"),
        pytest.param("scroll", ("left",), ["left"], id="scroll left"),
        pytest.param("scroll", ("right",), ["right"], id="scroll right"),
        pytest.param("swipe", ("10", "20"), [(10, 20, "right", 50)], id="a swipe keeps its default direction"),
        pytest.param("swipe_by_percentage", ("50", "50", "up", "25"), [(50, 50, "up", 25)], id="a swipe by percentage"),
        pytest.param("swipe_from_element", ("Terms", "left", "100"), [(50, 50, "left", 100)], id="a swipe from an element"),
        pytest.param("scroll_from_element", ("Terms", "down", "100"), [(50, 50, "down", 100)], id="a scroll from an element"),
        pytest.param("scroll", ("Down",), ["down"], id="a capital letter"),
        pytest.param("swipe_from_element", ("Terms", " UP ", "100"), [(50, 50, "up", 100)], id="capitals and spaces"),
    ])
    def test_the_direction_that_reaches_the_driver(self, keywords, method, args, moved):
        # Located as a point, so a swipe from the element goes to the driver's swipe, which the phone records.
        phone, action = keywords(Node("Terms", (50, 50), web=True))
        getattr(action, method)(*args)
        assert phone.swipes == moved
