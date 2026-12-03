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


class TestDragElement:
    def test_the_element_is_dropped_on_the_target(self, keywords):
        phone, action = keywords(Node("Milk", (10, 10)), Node("Bread", (10, 50)))
        action.drag_element("Milk", "Bread")
        assert [(source.text, target.text) for source, target in phone.drags] == [("Milk", "Bread")]

    def test_a_drag_with_no_drop_target(self, keywords):
        phone, action = keywords(Node("Milk", (10, 20)))
        with pytest.raises(OpticsError) as failure:
            action.drag_element("Milk", "Bread")
        # The drop target is located first, so a missing one fails the lookup itself.
        assert failure.value.code == Code.E0201
        assert phone.drags == []

    def test_a_drag_on_a_web_page_uses_points(self, keywords):
        phone, action = keywords(Node("Milk", (10, 20), web=True), Node("Bread", (80, 90), web=True))
        action.drag_element("Milk", "Bread")
        assert phone.drags == [((10, 20), (80, 90))]

    def test_a_drag_uses_the_source_point_measured_after_the_drop_lookup_scrolls(self, tmp_path, fake_time):
        from tests.units.fakes import phone_keywords

        class ScrollingPhone(Phone):
            """A web page where locating the drop scrolls the page, so the source's point moves."""

            def find(self, text, index=0):
                node = super().find(text, index)
                if node is not None and text == "Bread":
                    for other in self.app:
                        if other is not node:
                            other.at = (other.at[0], other.at[1] - 40)
                return node

        phone = ScrollingPhone([Node("Milk", (10, 60), web=True), Node("Bread", (80, 90), web=True)])
        action = phone_keywords(phone, tmp_path).action_keyword
        action.drag_element("Milk", "Bread")
        # Locating the drop scrolled the page after the source was first
        # measured at (10, 20), so the drag starts from the fresh (10, -20)
        # rather than the stale point.
        assert phone.drags == [((10, -20), (80, 90))]

    def test_a_target_one_driver_found_never_reaches_another(self, tmp_path, fake_time):
        from optics_framework.api.action_keyword import ActionKeyword
        from optics_framework.common.config_handler import Config
        from optics_framework.common.instance_fallback import InstanceFallback
        from tests.units.fakes import PhoneBuilder, PhoneDriver, PhoneSource

        app, web = Phone([Node("Bread", (10, 50))]), Phone([Node("Milk", (10, 10))])
        drivers = [PhoneDriver(app), PhoneDriver(web)]
        builder = PhoneBuilder(app, Config(execution_output_path=str(tmp_path)))
        builder._driver = InstanceFallback(drivers)
        builder._source = InstanceFallback([PhoneSource(phone, driver) for phone, driver in zip((app, web), drivers)])

        action = ActionKeyword(builder)
        with pytest.raises(OpticsError) as failed:
            action.drag_element("Milk", "Bread")
        assert (failed.value.code, app.drags, web.drags) == (Code.X0201, [], [])


class TestLongPressElement:
    def test_a_long_press_held_for_a_second_by_default(self, keywords):
        phone, action = keywords(Node("Menu", (30, 40)))
        action.long_press_element("Menu")
        assert phone.long_presses == [((30, 40), 1000)]

    def test_a_long_press_with_a_duration_and_an_event_name(self, keywords):
        phone, action = keywords(Node("Menu", (30, 40)))
        action.long_press_element("Menu", duration="2500", event_name="menu opened")
        assert (phone.long_presses, phone.named) == ([((30, 40), 2500)], ["menu opened"])

    @pytest.mark.parametrize("duration", ["abc", "0", "10001"])
    def test_a_long_press_with_a_bad_duration_is_refused_before_it_touches_the_screen(self, keywords, duration):
        phone, action = keywords(Node("Menu", (30, 40)))
        with pytest.raises(OpticsError) as failure:
            action.long_press_element("Menu", duration=duration)
        assert failure.value.code == Code.E0403
        assert phone.long_presses == []


class TestPinchElement:
    def test_a_pinch_out_reaches_the_driver_with_its_event_name(self, keywords):
        phone, action = keywords(Node("Map", (60, 80)))
        action.pinch_element("Map", event_name="zoomed")
        assert (phone.pinches, phone.named) == ([((60, 80), "out", 50)], ["zoomed"])

    def test_a_pinch_in_by_a_named_percent(self, keywords):
        phone, action = keywords(Node("Photo", (50, 50)))
        action.pinch_element("Photo", direction="in", percent="75")
        assert phone.pinches == [((50, 50), "in", 75)]

    def test_a_point_on_a_web_page_is_pinched_by_coordinates(self, keywords):
        phone, action = keywords(Node("Map", (60, 80), web=True))
        action.pinch_element("Map")
        assert phone.pinches == [((60, 80), "out", 50)]

    def test_a_direction_that_is_neither_in_nor_out(self, keywords):
        phone, action = keywords(Node("Map", (60, 80)))
        with pytest.raises(OpticsError) as caught:
            action.pinch_element("Map", direction="sideways")
        assert caught.value.code == Code.E0403
        assert phone.pinches == []

    @pytest.mark.parametrize("percent", ["101", "-1", "lots"])
    def test_a_percent_outside_the_screen(self, keywords, percent):
        phone, action = keywords(Node("Map", (60, 80)))
        with pytest.raises(OpticsError) as caught:
            action.pinch_element("Map", percent=percent)
        assert caught.value.code == Code.E0403
        assert phone.pinches == []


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
