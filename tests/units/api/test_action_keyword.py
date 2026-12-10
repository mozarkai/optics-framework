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


class TestDetectAndPress:
    PAY, CANCEL = Node("Pay", (60, 80)), Node("Cancel", (20, 80))
    LOGO = Node("", (40, 40), image="logo.png")
    CANCEL_DRAWN = Node("Cancel", (20, 80), ocr=True)

    @pytest.mark.parametrize(("shown", "element", "taps"), [
        pytest.param([PAY], "Pay", [(60, 80)], id="one locator, shown"),
        pytest.param([PAY], "Pay|Cancel", [(60, 80)], id="the first of a list shown"),
        pytest.param([PAY], "Cancel|Pay", [(60, 80)], id="a later one of a list shown"),
        pytest.param([PAY], "Cancel|Back", [], id="none of a list shown"),
        pytest.param([PAY, CANCEL], "Pay|Cancel", [(60, 80)], id="both shown, the first listed pressed"),
        pytest.param([PAY, CANCEL], "Cancel|Pay", [(20, 80)], id="both shown, the other order"),
        pytest.param([PAY, LOGO], "logo.png|Pay", [(40, 40)], id="both shown, an image listed before a text"),
        pytest.param([PAY, LOGO], "Pay|logo.png", [(60, 80)], id="both shown, a text listed before an image"),
        pytest.param([PAY], "logo.png|Pay", [(60, 80)], id="an image listed first, only the text shown"),
        pytest.param([PAY, CANCEL_DRAWN], "Cancel|Pay", [(20, 80)], id="the first listed read only by OCR"),
    ])
    def test_it_presses_the_locator_on_the_screen_or_nothing(self, keywords, shown, element, taps):
        phone, action = keywords(*shown, images=True, ocr=True)
        action.detect_and_press(element, "0")
        assert phone.taps == taps

    def test_a_target_gone_before_the_press_is_not_pressed(self, keywords, monkeypatch):
        phone, action = keywords(self.PAY)
        find = phone.find

        def gone_once_seen(text, index=0):
            node = find(text, index)
            if node is not None:
                phone.app.clear()
            return node

        monkeypatch.setattr(phone, "find", gone_once_seen)
        action.detect_and_press("Pay|Cancel", "0")
        assert (phone.taps, phone.lookups.count("Pay")) == ([], 2)

    @pytest.mark.parametrize("values", [
        pytest.param(["Cancel|Pay", "Back"], id="a later locator of the first value shown"),
        pytest.param(["Cancel|Back", "Pay"], id="only the next value shown"),
    ])
    def test_a_list_among_a_names_values(self, tmp_path, fake_time, values):
        phone = Phone([self.PAY])
        keywords = phone_keywords(phone, tmp_path, modules={"pay": [("Detect And Press", ["${pay}", "0"])]})
        for value in values:
            keywords.flow_control.session.elements.add_element("pay", value)
        keywords.flow_control.execute_module("pay")
        assert phone.taps == [(60, 80)]

    def test_a_list_takes_no_more_camera_frames_than_the_one_locator_it_presses(self, keywords):
        runs = {}
        for element in ("Pay", "Cancel|Pay"):
            phone, action = keywords(self.PAY, camera=True, ocr=True)
            action.detect_and_press(element, "0")
            runs[element] = (phone.taps, phone.captures)
        assert (runs["Cancel|Pay"], runs["Pay"][0]) == (runs["Pay"], [(60, 80)])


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
