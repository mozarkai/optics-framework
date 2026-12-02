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


class TestGestures:
    def test_a_long_press_holds_the_element_for_the_duration(self, keywords):
        phone, action = keywords(Node("Item", (60, 80)))
        action.long_press_element("Item", duration="800", event_name="held")
        assert (phone.holds, phone.named) == ([((60, 80), 800)], ["held"])

    def test_a_duration_outside_the_range_is_refused(self, keywords):
        phone, action = keywords(Node("Item", (60, 80)))
        with pytest.raises(OpticsError) as refused:
            action.long_press_element("Item", duration="5")
        assert (refused.value.code, phone.holds) == (Code.E0403, [])

    def test_a_drag_goes_from_the_element_to_the_destination(self, keywords):
        phone, action = keywords(Node("Item", (60, 80)), Node("Slot", (10, 20)))
        action.drag_element("Item", "Slot")
        assert phone.drags == [((60, 80), (10, 20))]

    def test_a_drag_drops_where_the_destination_is_after_the_element_is_found(self, keywords):
        item, slot = Node("Item", (60, 80)), Node("Slot", (10, 20))
        phone, action = keywords(item, slot)
        find = phone.find

        def find_and_scroll(text, index=0):
            found = find(text, index)
            if text == "Item":
                slot.at = (10, 5)
            return found

        phone.find = find_and_scroll
        action.drag_element("Item", "Slot")
        assert phone.drags == [((60, 80), (10, 5))]

    def test_a_drag_picks_up_where_the_element_is_after_the_destination_is_found(self, keywords):
        item, slot = Node("Item", (60, 80)), Node("Slot", (10, 20))
        phone, action = keywords(item, slot)
        find = phone.find
        slot_lookups = []

        def find_and_scroll(text, index=0):
            found = find(text, index)
            if text == "Slot":
                slot_lookups.append(1)
                if len(slot_lookups) == 2:
                    item.at = (60, 30)
            return found

        phone.find = find_and_scroll
        action.drag_element("Item", "Slot")
        assert phone.drags == [((60, 30), (10, 20))]

    def test_a_drag_whose_element_is_missing_leaves_no_step_for_self_heal(self, keywords):
        phone, action = keywords(Node("Slot", (10, 20)))
        with pytest.raises(OpticsError):
            action.drag_element("Item", "Slot")
        assert (phone.drags, list(action._recent_steps)) == ([], [])

    def test_a_drag_to_a_missing_destination_does_nothing(self, keywords):
        phone, action = keywords(Node("Item", (60, 80)))
        with pytest.raises(OpticsError) as missed:
            action.drag_element("Item", "Slot")
        assert (missed.value.code, phone.drags) == (Code.E0201, [])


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
