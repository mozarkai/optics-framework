"""ActionKeyword on a fake phone: the real strategies over a fake driver and element source."""
import pytest

from optics_framework.common import test_context
from optics_framework.common.error import Code, OpticsError, explain
from optics_framework.common.popup_guard import PopupRun
from tests.units.fakes import Layer, Node, Phone, ScriptedModel, phone_keywords
from tests.units.popup_helpers import rule
GROCERIES, DONE = (50, 20), (50, 80)


@pytest.fixture
def keywords(tmp_path, fake_time):
    def build(*nodes, drawing=0, below=(), far=0, loading=(), scrolls=False, **options):
        phone = Phone(nodes, below=below, drawing=drawing, far=far, loading=loading, scrolls=scrolls)
        return phone, phone_keywords(phone, tmp_path, **options).action_keyword
    return build


class TestPressElement:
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


class TestLongPressElement:
    @pytest.mark.parametrize("node", [
        pytest.param(Node("Groceries", GROCERIES), id="an element"),
        pytest.param(Node("Groceries", GROCERIES, web=True), id="a point on a web page"),
    ])
    def test_the_element_is_held_for_the_duration_in_seconds(self, keywords, node):
        phone, action = keywords(node)
        action.long_press_element("Groceries", duration="2.5", event_name="held")
        assert (phone.holds, phone.named) == ([(GROCERIES, 2.5)], ["held"])

    @pytest.mark.parametrize("duration", ["soon", "-1", "61", "nan"])
    def test_a_duration_that_is_not_0_to_60_seconds_is_refused_before_the_lookup(self, keywords, duration):
        phone, action = keywords(Node("Groceries", GROCERIES))
        with pytest.raises(OpticsError) as refused:
            action.long_press_element("Groceries", duration=duration)
        assert (refused.value.code, phone.lookups, phone.holds) == (Code.E0403, [], [])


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


class TestGetText:
    @pytest.mark.parametrize(("node", "element", "options"), [
        pytest.param(Node("Total", (50, 50), ocr=True), "Total", {"ocr": True}, id="a text only OCR reads"),
        pytest.param(Node("Total", (50, 50)), "Total", {"ocr": True, "camera": True}, id="a camera project"),
        pytest.param(Node("Total", (50, 50), image="total.png"), "total.png", {"images": True}, id="an image template"),
    ])
    def test_a_match_that_carries_no_text_fails_instead_of_reading_nothing(self, keywords, node, element, options):
        _, action = keywords(node, **options)
        with pytest.raises(OpticsError) as refused:
            action.get_text(element)
        assert (refused.value.code, explain(refused.value).hint) == (
            Code.X0201, "Give the element a locator that a page source finds, such as an XPath, an id or a CSS selector.")

    DONE = {"action": "done", "reason": "Total is on the screen."}

    @pytest.mark.parametrize("reply", [
        pytest.param(DONE, id="a heal that says the goal is met"),
        pytest.param({"action": "keyword", "keyword": "press_element", "params": ["Total"], "completed": True,
                      "reason": "press it"}, id="a heal that presses the element"),
    ])
    def test_a_heal_that_reads_no_text_does_not_pass_the_read(self, keywords, reply):
        _, action = keywords(Node("Total", (50, 50), ocr=True), ocr=True, llm=ScriptedModel(reply))
        with pytest.raises(OpticsError) as refused:
            action.get_text("Total")
        assert refused.value.code == Code.X0201

    def test_the_text_of_an_element_that_a_heal_brings_onto_the_screen(self, keywords):
        scroll = {"action": "keyword", "keyword": "scroll", "params": ["down"], "completed": True, "reason": "reveal"}
        _, action = keywords(Node("Feed", (50, 50)), below=[Node("Amount", (50, 70), value="$12")], llm=ScriptedModel(scroll, self.DONE))
        assert action.get_text("Amount") == "$12"

    def test_a_popup_that_comes_back_during_the_heal_counts_toward_the_same_step(self, keywords):
        def rate_us():
            return Layer([Node("Rate Us", (50, 10)), Node("Maybe Later", (10, 20), closes=True)], hides=False)

        class PopupDuringHeal(ScriptedModel):
            def generate(self, *args, **kwargs):
                phone.layers[:] = [rate_us()]
                return super().generate(*args, **kwargs)

        token = test_context.popup_run.set(PopupRun(id="run1"))
        try:
            phone, action = keywords(Node("Total", (50, 50), ocr=True), ocr=True, llm=PopupDuringHeal(self.DONE),
                                     rules=(rule(max_per_step=1, max_per_run=2),))
            phone.layers.append(rate_us())
            with pytest.raises(OpticsError) as stopped:
                action.get_text("Total")
        finally:
            test_context.popup_run.reset(token)
        assert (stopped.value.code, stopped.value.message) == (
            Code.E0407, "Popup 'Rate Us' came back too often (step 1/1, run 1/2)")


class TestDragElement:
    @pytest.mark.parametrize(("nodes", "options"), [
        pytest.param((Node("Groceries", GROCERIES), Node("Done", DONE, web=True)), {}, id="an element onto a web page's point"),
        pytest.param((Node("Groceries", GROCERIES, ocr=True), Node("Done", DONE)), {"ocr": True}, id="a text OCR reads onto an element"),
    ])
    def test_the_element_is_dropped_on_the_target(self, keywords, nodes, options):
        phone, action = keywords(*nodes, **options)
        action.drag_element("Groceries", "Done", event_name="moved")
        assert (phone.drags, phone.named) == ([(GROCERIES, DONE)], ["moved"])

    @pytest.mark.parametrize(("element", "target", "missing"), [
        pytest.param("Groceries", "Archive", "Archive", id="the target"),
        pytest.param("Milk", "Done", "Milk", id="the element"),
    ])
    def test_a_missing_element_fails_the_drag_by_its_name_and_self_heal_does_not_pass_it(self, keywords, element, target, missing):
        model = ScriptedModel({"action": "done", "reason": "Groceries is in the list already."})
        phone, action = keywords(Node("Groceries", GROCERIES), Node("Done", DONE), llm=model)
        with pytest.raises(OpticsError) as missed:
            action.drag_element(element, target)
        assert (missed.value.code, missed.value.message) == (Code.E0201, f"'{missing}' is not on the screen.")
        assert (phone.drags, model.prompts) == ([], [])

    @pytest.mark.parametrize("done", [
        pytest.param(Node("Done", DONE), id="an element handle"),
        pytest.param(Node("Done", DONE, web=True), id="a point on its screen"),
    ])
    def test_a_target_that_another_driver_found_is_never_handed_to_the_driver_that_drags(self, keywords, done):
        web = Phone([done])
        phone, action = keywords(Node("Groceries", GROCERIES), second=web)
        with pytest.raises(OpticsError) as refused:
            action.drag_element("Groceries", "Done")
        assert (refused.value.code, refused.value.__cause__.code) == (Code.X0201, Code.E0401)
        assert (phone.drags, web.drags) == ([], [])

    # While the list loads, Done shows higher up and Groceries not at all; the camera sees Groceries on a later frame.
    LOADING = {"drawing": 1, "loading": (Node("Done", (50, 40)),), "camera": True, "ocr": True}
    # A phone's browser brings each element it finds to the middle of the screen, y 50: finding Groceries moves Done.
    SCROLLS = {"scrolls": True}

    @pytest.mark.parametrize(("nodes", "options", "drag"), [
        pytest.param((Node("Groceries", GROCERIES), Node("Done", DONE)), LOADING, (GROCERIES, DONE),
                     id="the camera looks again"),
        pytest.param((Node("Groceries", (50, 300), web=True), Node("Done", (50, 330), web=True)), SCROLLS,
                     ((50, 50), (50, 80)), id="finding the element scrolls the page"),
    ])
    def test_the_drop_is_where_the_screen_that_shows_the_element_shows_the_target(self, keywords, nodes, options, drag):
        phone, action = keywords(*nodes, **options)
        action.drag_element("Groceries", "Done")
        assert phone.drags == [drag]

    @pytest.mark.parametrize(("nodes", "options"), [
        pytest.param((Node("Groceries", GROCERIES),), LOADING, id="the camera looks again"),
        pytest.param((Node("Groceries", (50, 300), web=True), Node("Done", (50, 400), web=True)), SCROLLS,
                     id="finding the element scrolls the target away"),
    ])
    def test_a_target_gone_from_the_screen_that_shows_the_element_fails_the_drag(self, keywords, nodes, options):
        phone, action = keywords(*nodes, **options)
        with pytest.raises(OpticsError) as missed:
            action.drag_element("Groceries", "Done")
        assert (missed.value.code, missed.value.message, phone.drags) == (Code.E0201, "'Done' is not on the screen.", [])
