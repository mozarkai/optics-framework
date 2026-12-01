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


class TestLongPressElement:
    @pytest.mark.parametrize("kwargs,camera,expected", [
        ({"duration_ms": "1500"}, False, (30, 70, 1500)),
        ({"duration_ms": "900"}, True, (30, 70, 900)),
        ({"duration_ms": "500", "offset_x": "5", "offset_y": "-3"}, False, (35, 67, 500)),
    ], ids=["handle", "vision tuple", "with offset"])
    def test_long_press_reaches_the_driver(self, keywords, kwargs, camera, expected):
        phone, action = keywords(Node("Hold Me", (30, 70)), camera=camera, ocr=camera)
        action.long_press_element("Hold Me", event_name="held", **kwargs)
        assert (phone.long_presses, phone.named) == ([expected], ["held"])

    @pytest.mark.parametrize("element,duration_ms,expected_code", [
        ("Missing", "1000", Code.E0201),
        ("Hold Me", "0", Code.E0403),
        ("Hold Me", "-50", Code.E0403),
    ], ids=["element missing", "zero duration", "negative duration"])
    def test_invalid_target_or_duration_fails_without_acting(self, keywords, element, duration_ms, expected_code):
        phone, action = keywords(Node("Hold Me", (30, 70)))
        with pytest.raises(OpticsError) as exc:
            action.long_press_element(element, duration_ms=duration_ms)
        assert exc.value.code == expected_code
        assert phone.long_presses == []

    def test_unsupported_driver_raises_e0105(self, keywords, monkeypatch):
        _, action = keywords(Node("Hold Me", (30, 70)))
        driver = action.driver.instances[0]
        monkeypatch.setattr(
            driver,
            "long_press_coordinates",
            lambda *a, **kw: (_ for _ in ()).throw(OpticsError(Code.E0105, message="unsupported")),
        )
        with pytest.raises(OpticsError) as exc:
            action.long_press_element("Hold Me")
        assert exc.value.code == Code.E0105

    def test_scrolled_selenium_element_uses_viewport_center(self, keywords, monkeypatch):
        from types import SimpleNamespace

        phone, action = keywords(Node("Hold Me", (30, 70)))
        source = action.element_source.instances[0]
        web_parent = SimpleNamespace(execute_script=lambda _script, _el: {"x": 120.4, "y": 210.6})
        scrolled = SimpleNamespace(location={"x": 100, "y": 1500}, size={"width": 40, "height": 20}, parent=web_parent)
        monkeypatch.setattr(source, "locate", lambda _el, index=0: scrolled)

        action.long_press_element("Hold Me", duration_ms="500")
        assert phone.long_presses == [(120, 211, 500)]

    def test_offscreen_playwright_locator_scrolls_into_view_before_bounding_box(self, keywords, monkeypatch):
        phone, action = keywords(Node("Hold Me", (30, 70)))
        source = action.element_source.instances[0]
        driver = action.driver.instances[0]
        calls: list[str] = []

        class _PlaywrightLocator:
            def __init__(self) -> None:
                self.scrolled = False

            def scroll_into_view_if_needed(self):
                calls.append("scroll")
                self.scrolled = True
                return "scrolled"

            def bounding_box(self):
                calls.append("box")
                return {"x": 100, "y": 200 if self.scrolled else 1500, "width": 40, "height": 20}

        monkeypatch.setattr(driver, "run", lambda value: value, raising=False)
        monkeypatch.setattr(source, "locate", lambda _el, index=0: _PlaywrightLocator())

        action.long_press_element("Hold Me", duration_ms="500")
        assert calls == ["scroll", "box"]
        assert phone.long_presses == [(120, 210, 500)]


class TestDragFromElement:
    def test_drag_records_start_end_and_event(self, keywords):
        phone, action = keywords(Node("From", (10, 20)), Node("To", (80, 90)))
        action.drag_from_element("From", "To", duration_ms="600", event_name="dragged")
        assert (phone.drags, phone.named) == ([(10, 20, 80, 90, 600)], ["dragged"])

    def test_drag_reorders_duplicate_labels_using_index_and_to_index(self, keywords):
        phone, action = keywords(Node("Item", (20, 30)), Node("Item", (20, 90)))
        action.drag_from_element("Item", "Item", duration_ms="500", index="0", to_index="1")
        assert phone.drags == [(20, 30, 20, 90, 500)]

    def test_drag_refuses_destination_located_on_a_different_driver(self, tmp_path, fake_time):
        from optics_framework.common.instance_fallback import InstanceFallback
        from optics_framework.common.strategies import StrategyManager
        from tests.units.fakes import PhoneDriver, PhoneSource

        phone_a = Phone([Node("From", (10, 20))])
        phone_b = Phone([Node("To", (80, 90))])
        action = phone_keywords(phone_a, tmp_path).action_keyword
        driver_a, driver_b = PhoneDriver(phone_a), PhoneDriver(phone_b)
        sources = InstanceFallback([PhoneSource(phone_a, driver_a), PhoneSource(phone_b, driver_b)])
        action.driver = InstanceFallback([driver_a, driver_b])
        action.element_source = sources
        action.strategy_manager = StrategyManager(sources, None, None)

        with pytest.raises(OpticsError) as exc:
            action.drag_from_element("From", "To", duration_ms="500")
        assert exc.value.code == Code.X0201
        assert (phone_a.drags, phone_b.drags) == ([], [])

    def test_drag_refreshes_start_coordinates_after_popup_recovery(self, tmp_path, fake_time):
        from tests.units.popup_helpers import rule

        promo = Layer(
            [Node("From", (10, 20)), Node("Promo", (50, 50)), Node("Dismiss", (30, 30), closes=True)],
            hides=True,
        )
        phone = Phone([Node("From", (10, 60)), Node("To", (80, 90))])
        phone.layers.append(promo)
        popup_rule = rule("Promo", detect={"text_contains": ["promo"]}, action={"type": "tap", "target": "Dismiss"})
        action = phone_keywords(phone, tmp_path, rules=(popup_rule,)).action_keyword

        action.drag_from_element("From", "To", duration_ms="600")
        assert phone.drags == [(10, 60, 80, 90, 600)]

    def test_drag_rereads_selenium_source_after_destination_scrolls_viewport(self, keywords, monkeypatch):
        from types import SimpleNamespace

        phone, action = keywords(Node("From", (100, 400)), Node("To", (100, 710)))
        source = action.element_source.instances[0]
        state = {"scroll_y": 0}
        scripts: list[str] = []

        def execute_script(script, el):
            scripts.append(script)
            if "scrollIntoView" in script and el.doc_y + 10 > state["scroll_y"] + 600:
                state["scroll_y"] = el.doc_y + 10 - 600
            return {"x": el.doc_x, "y": el.doc_y - state["scroll_y"]}

        parent = SimpleNamespace(execute_script=execute_script)
        els = {
            "From": SimpleNamespace(doc_x=100, doc_y=400, location={"x": 90, "y": 390}, size={"width": 20, "height": 20}, parent=parent),
            "To": SimpleNamespace(doc_x=100, doc_y=710, location={"x": 90, "y": 700}, size={"width": 20, "height": 20}, parent=parent),
        }
        monkeypatch.setattr(source, "locate", lambda name, index=0: els[name])

        action.drag_from_element("From", "To", duration_ms="600")
        assert phone.drags == [(100, 280, 100, 590, 600)]
        assert "scrollIntoView" not in scripts[-1]

    @pytest.mark.parametrize("start,end,duration_ms,expected_code", [
        ("MissingStart", "To", "600", Code.E0201),
        ("From", "MissingDest", "600", Code.E0201),
        ("From", "To", "0", Code.E0403),
    ], ids=["missing start", "missing destination", "zero duration"])
    def test_missing_endpoint_or_invalid_duration_fails_without_dragging(
        self, keywords, start, end, duration_ms, expected_code
    ):
        phone, action = keywords(Node("From", (10, 20)), Node("To", (80, 90)))
        with pytest.raises(OpticsError) as exc:
            action.drag_from_element(start, end, duration_ms=duration_ms)
        assert exc.value.code == expected_code
        assert phone.drags == []

    def test_unsupported_driver_raises_e0105(self, keywords, monkeypatch):
        _, action = keywords(Node("From", (10, 20)), Node("To", (80, 90)))
        driver = action.driver.instances[0]
        monkeypatch.setattr(
            driver,
            "drag_coordinates",
            lambda *a, **kw: (_ for _ in ()).throw(OpticsError(Code.E0105, message="unsupported")),
        )
        with pytest.raises(OpticsError) as exc:
            action.drag_from_element("From", "To")
        assert exc.value.code == Code.E0105


class TestPinchElement:
    @pytest.mark.parametrize("direction,scale,expected", [
        ("in", "80", (50, 50, "in", 80)),
        ("out", "100", (50, 50, "out", 100)),
        (" IN ", "100", (50, 50, "in", 100)),
    ], ids=["in", "out", "case insensitive"])
    def test_pinch_records_center_direction_and_scale(self, keywords, direction, scale, expected):
        phone, action = keywords(Node("Map", (50, 50)))
        action.pinch_element("Map", direction, scale=scale)
        assert phone.pinches == [expected]

    @pytest.mark.parametrize("element,direction,scale,expected_code", [
        ("Missing", "in", "100", Code.E0201),
        ("Map", "sideways", "100", Code.E0403),
        ("Map", "in", "0", Code.E0403),
    ], ids=["missing element", "invalid direction", "zero scale"])
    def test_invalid_pinch_fails_without_acting(self, keywords, element, direction, scale, expected_code):
        phone, action = keywords(Node("Map", (50, 50)))
        with pytest.raises(OpticsError) as exc:
            action.pinch_element(element, direction, scale=scale)
        assert exc.value.code == expected_code
        assert phone.pinches == []

    def test_unsupported_driver_raises_e0105(self, keywords, monkeypatch):
        _, action = keywords(Node("Map", (50, 50)))
        driver = action.driver.instances[0]
        monkeypatch.setattr(
            driver,
            "pinch_coordinates",
            lambda *a, **kw: (_ for _ in ()).throw(OpticsError(Code.E0105, message="unsupported")),
        )
        with pytest.raises(OpticsError) as exc:
            action.pinch_element("Map", "in")
        assert exc.value.code == Code.E0105


def test_optics_gesture_wrappers_support_fallback_lists(keywords):
    from optics_framework.optics import Optics

    phone, action = keywords(Node("From", (10, 20)), Node("To", (80, 90)))
    optics = Optics()
    optics.action_keyword = action

    optics.long_press_element(["Missing", "From"], duration_ms="700")
    optics.drag_from_element(["MissingStart", "From"], ["MissingEnd", "To"], duration_ms="600")
    optics.pinch_element(["Missing", "To"], "out", scale="120")

    assert phone.long_presses == [(10, 20, 700)]
    assert phone.drags == [(10, 20, 80, 90, 600)]
    assert phone.pinches == [(80, 90, "out", 120)]


@pytest.mark.parametrize(
    "call,reply,check",
    [
        (
            lambda action: action.long_press_element("Old Hold", duration_ms="700"),
            {"action": "keyword", "keyword": "long_press_element", "params": ["From", "700"], "completed": True, "reason": "renamed"},
            lambda phone: phone.long_presses == [(10, 20, 700)],
        ),
        (
            lambda action: action.drag_from_element("Old From", "To", duration_ms="600"),
            {"action": "keyword", "keyword": "drag_from_element", "params": ["From", "To", "600"], "completed": True, "reason": "renamed"},
            lambda phone: phone.drags == [(10, 20, 80, 90, 600)],
        ),
        (
            lambda action: action.pinch_element("Old Map", "in", scale="90"),
            {"action": "keyword", "keyword": "pinch_element", "params": ["To", "in", "90"], "completed": True, "reason": "renamed"},
            lambda phone: phone.pinches == [(80, 90, "in", 90)],
        ),
    ],
    ids=["long_press_element", "drag_from_element", "pinch_element"],
)
def test_gesture_keywords_can_be_recovered_by_ai_self_heal(tmp_path, fake_time, call, reply, check):
    from tests.units.fakes import ScriptedModel

    phone = Phone([Node("From", (10, 20)), Node("To", (80, 90))])
    action = phone_keywords(phone, tmp_path, llm=ScriptedModel(reply)).action_keyword
    call(action)
    assert check(phone)


def test_drag_destination_recovery_keeps_source_as_origin_and_omits_false_breadcrumb(tmp_path, fake_time):
    from tests.units.fakes import ScriptedModel

    phone = Phone([Node("From", (10, 20)), Node("Drop here", (80, 90))])
    model = ScriptedModel(
        {"action": "keyword", "keyword": "drag_from_element", "params": ["From", "Drop here", "600"], "completed": True, "reason": "drop"},
    )
    action = phone_keywords(phone, tmp_path, llm=model).action_keyword
    action.drag_from_element("From", "Drop target", duration_ms="600")

    assert phone.drags == [(10, 20, 80, 90, 600)]
    prompt = model.prompts[0]
    assert "drag destination" in prompt
    assert "keep drag source 'From'" in prompt
    assert "RECENT SUCCESSFUL STEPS" not in prompt


def test_drag_destination_ref_binding_places_ref_in_destination_slot_and_completes():
    import shlex

    from optics_framework.common.ai_self_heal import AISelfHealHandler, HealContext, HealKeywordSpec, KeywordExecResult
    from tests.units.fakes import ScriptedModel

    executed: list[str] = []
    handler = AISelfHealHandler(
        ScriptedModel({"action": "keyword", "keyword": "drag_from_element", "target": "e2", "params": ["600"], "completed": False, "reason": "drop"}),
        lambda line: (executed.append(line), KeywordExecResult(ok=True))[1],
        lambda: [HealKeywordSpec("drag_from_element", "drag_from_element <element> <to_element> [duration_ms]")],
    )
    rows = [
        {"text": "From", "xpath": "//*[@text='From']", "extra": {"class": "Button"}, "bounds": {"x1": 0, "y1": 0, "x2": 20, "y2": 20}},
        {"text": "Drop target", "xpath": "//*[@text='Drop target']", "extra": {"class": "Button"}, "bounds": {"x1": 50, "y1": 50, "x2": 90, "y2": 90}},
    ]
    ctx = HealContext(
        intent_keyword="drag_from_element",
        intent_params=["600"],
        element="Drop target",
        origin_element="From",
    )
    result = handler.heal(ctx, lambda: b"png", lambda: "", snapshot_provider=lambda: rows)
    assert result.ok
    assert [shlex.split(line) for line in executed] == [["drag_from_element", "From", "//*[@text='Drop target']", "600"]]


def test_drag_destination_recovery_refuses_reversed_origin(tmp_path, fake_time):
    from tests.units.fakes import ScriptedModel

    phone = Phone([Node("From", (10, 20)), Node("Drop here", (80, 90))])
    model = ScriptedModel(
        {"action": "keyword", "keyword": "drag_from_element", "params": ["Drop here", "From", "600"], "completed": True, "reason": "reversed"},
        {"action": "give_up", "reason": "cannot"},
    )
    action = phone_keywords(phone, tmp_path, llm=model).action_keyword

    with pytest.raises(OpticsError) as exc:
        action.drag_from_element("From", "Drop target", duration_ms="600")
    assert exc.value.code == Code.E0201
    assert phone.drags == []


def test_drag_breadcrumb_records_only_after_drag_completes(tmp_path, fake_time):
    from tests.units.fakes import ScriptedModel

    phone = Phone([Node("From", (10, 20)), Node("To", (80, 90))])
    model = ScriptedModel({"action": "give_up", "reason": "missing"})
    action = phone_keywords(phone, tmp_path, llm=model).action_keyword

    action.drag_from_element("From", "To", duration_ms="600")
    with pytest.raises(OpticsError):
        action.press_element("Missing")

    assert model.prompts[0].count("drag_from_element ['From', 'To', '600']") == 1
