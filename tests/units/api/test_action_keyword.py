"""ActionKeyword on a fake phone: the real strategies over a fake driver and element source."""
import threading
from types import SimpleNamespace
import pytest

from optics_framework.api.keywords import build_keywords
from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.expose_api import SessionConfig
from optics_framework.common.models import ElementData, ModuleData
from tests.units.fakes import Layer, Node, Phone, PhoneBuilder, PhoneDriver, PhoneOCR, PhoneSource, phone_keywords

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


def _concurrent_keywords(phone, tmp_path, *, source=None, ocr=None, rules=()):
    config = Config(concurrent_locate=True, popup_rules=list(rules), execution_output_path=str(tmp_path))
    builder = PhoneBuilder(phone, config, ocr=True)
    if source is not None:
        builder._source.instances = [source]
        builder._source.current_instance = source
    if ocr is not None:
        builder._ocr.instances = [ocr]
        builder._ocr.current_instance = ocr
    session = SimpleNamespace(
        optics=builder,
        modules=ModuleData(modules={}),
        elements=ElementData(),
        config_handler=ConfigHandler(config),
    )
    return build_keywords(session).action_keyword


class TestConcurrentActionKeyword:
    def test_concurrent_locate_defaults_to_false(self):
        assert Config().concurrent_locate is False
        assert SessionConfig().concurrent_locate is False

    def test_faster_ocr_failure_falls_back_to_slower_native_with_single_attempt_each(self, tmp_path):
        phone = Phone([Node("Submit", (50, 50))])
        allow_tree = threading.Event()
        attempts = []
        primary_driver = PhoneDriver(phone)
        secondary_driver = PhoneDriver(phone)

        class SlowNative(PhoneSource):
            def capture(self):
                raise NotImplementedError

            def locate(self, element, index=None):
                assert allow_tree.wait(timeout=5)
                return super().locate(element, index)

        class OffsetOCR(PhoneOCR):
            def detect_text(self, input_data):
                lines = [([(5, 5), (15, 5), (15, 15), (5, 15)], "Submit", 0.9)]
                return "Submit", lines

        config = Config(concurrent_locate=True, execution_output_path=str(tmp_path))
        builder = PhoneBuilder(phone, config, ocr=True)
        primary_source = PhoneSource(phone, primary_driver)
        primary_source.locate = lambda *_args, **_kwargs: None
        secondary_source = SlowNative(phone, secondary_driver)
        builder._driver.instances = [primary_driver, secondary_driver]
        builder._driver.current_instance = primary_driver
        builder._source.instances = [primary_source, secondary_source]
        builder._source.current_instance = primary_source
        builder._ocr.instances = [OffsetOCR(phone)]
        builder._ocr.current_instance = builder._ocr.instances[0]
        session = SimpleNamespace(
            optics=builder,
            modules=ModuleData(modules={}),
            elements=ElementData(),
            config_handler=ConfigHandler(config),
        )
        action = build_keywords(session).action_keyword

        def failing_coords(x, y, event_name=None):
            attempts.append(("coords", (x, y)))
            allow_tree.set()
            raise RuntimeError("missed coordinate tap")

        orig_elem = secondary_driver.press_element

        def tracked_elem(element, repeat, event_name=None):
            attempts.append(("element", element.at))
            return orig_elem(element, repeat, event_name=event_name)

        primary_driver.press_coordinates = failing_coords
        secondary_driver.press_element = tracked_elem

        try:
            action.press_element("Submit")
        finally:
            allow_tree.set()

        assert attempts == [("coords", (10, 10)), ("element", (50, 50))]
        assert phone.taps == [(50, 50)]

    def test_losing_background_task_never_executes_action(self, tmp_path):
        phone = Phone([Node("Submit", (50, 50))])
        release_losing = threading.Event()
        losing_finished = threading.Event()

        class SlowLosingOCR(PhoneOCR):
            def detect_text(self, input_data):
                release_losing.wait(timeout=5)
                losing_finished.set()
                return super().detect_text(input_data)

        action = _concurrent_keywords(phone, tmp_path, ocr=SlowLosingOCR(phone))

        try:
            action.press_element("Submit")
            assert phone.taps == [(50, 50)]
            assert not losing_finished.is_set()
        finally:
            release_losing.set()
        assert losing_finished.wait(timeout=5)
        assert phone.taps == [(50, 50)]

    def test_popup_tap_and_native_dropdown_stay_sequential_when_concurrent_enabled(self, tmp_path):
        phone = Phone([Node("Country", (50, 50)), Node("Dismiss", (10, 20), closes=True)])
        ocr_calls = []

        class CountingOCR(PhoneOCR):
            def detect_text(self, input_data):
                ocr_calls.append(input_data)
                return super().detect_text(input_data)

        action = _concurrent_keywords(phone, tmp_path, ocr=CountingOCR(phone))
        driver = action.driver.active_instance
        selected = []
        driver.select_option = lambda located, option, event_name=None: selected.append((located.text, option)) or True

        assert action._popup_tap("Dismiss") is True
        assert action._select_native_option("Country", "India", None) is True
        assert selected == [("Country", "India")]
        assert ocr_calls == []
