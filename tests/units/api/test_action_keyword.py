"""ActionKeyword on a fake phone: the real strategies over a fake driver and element source."""
import pytest

from optics_framework.common.error import Code, OpticsError
from tests.units.fakes import Layer, Node, Phone, phone_keywords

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


class TestDragLongPressPinch:
    MILK = Node("Milk", (10, 20))
    BREAD = Node("Bread", (80, 90))

    def test_a_row_dragged_onto_another_row(self, keywords):
        phone, action = keywords(self.MILK, self.BREAD)
        action.drag_element("Milk", "Bread")
        assert phone.drags == [((10, 20), (80, 90), 500)]

    def test_a_slow_drag_and_the_event_name_reach_the_driver(self, keywords):
        phone, action = keywords(self.MILK, self.BREAD)
        action.drag_element("Milk", "Bread", duration="2000", event_name="reordered")
        assert (phone.drags, phone.named) == ([((10, 20), (80, 90), 2000)], ["reordered"])

    def test_a_drag_with_no_drop_target(self, keywords):
        phone, action = keywords(self.MILK)
        with pytest.raises(OpticsError) as failure:
            action.drag_element("Milk", "Bread")
        # X0201, not E0201: the source was found, but the act itself failed
        # on every located result because the drop target is not on screen.
        assert failure.value.code == Code.X0201
        assert phone.drags == []

    def test_a_drag_on_a_web_page_uses_points(self, keywords):
        phone, action = keywords(Node("Milk", (10, 20), web=True), Node("Bread", (80, 90), web=True))
        action.drag_element("Milk", "Bread")
        assert phone.drags == [((10, 20), (80, 90), 500)]

    def test_a_long_press_held_for_a_second_by_default(self, keywords):
        phone, action = keywords(Node("Menu", (30, 40)))
        action.long_press_element("Menu")
        assert phone.long_presses == [((30, 40), 1000)]

    def test_a_long_press_with_a_duration_and_an_event_name(self, keywords):
        phone, action = keywords(Node("Menu", (30, 40)))
        action.long_press_element("Menu", duration="2500", event_name="menu opened")
        assert (phone.long_presses, phone.named) == ([((30, 40), 2500)], ["menu opened"])

    @pytest.mark.parametrize("keyword, args", [
        pytest.param("long_press_element", {"duration": "abc"}, id="a long press with a non-number duration"),
        pytest.param("long_press_element", {"duration": "50"}, id="a long press shorter than the hold a finger needs"),
        pytest.param("pinch_element", {"direction": "sideways"}, id="a pinch in a direction that is not in or out"),
    ])
    def test_a_gesture_with_a_bad_value_is_refused_before_it_touches_the_screen(self, keywords, keyword, args):
        phone, action = keywords(Node("Map", (50, 50)))
        with pytest.raises(OpticsError) as failure:
            getattr(action, keyword)("Map", **args)
        assert failure.value.code == Code.E0403
        assert (phone.long_presses, phone.pinches) == ([], [])

    def test_a_pinch_in_closes_onto_the_map(self, keywords):
        phone, action = keywords(Node("Map", (50, 50)))
        action.pinch_element("Map")
        assert phone.pinches == [((50, 50), "in", 100, 500)]

    def test_a_pinch_out_opens_the_map_up(self, keywords):
        phone, action = keywords(Node("Map", (50, 50)))
        action.pinch_element("Map", direction="out", distance="200", duration="800", event_name="zoomed in")
        assert (phone.pinches, phone.named) == ([((50, 50), "out", 200, 800)], ["zoomed in"])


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
