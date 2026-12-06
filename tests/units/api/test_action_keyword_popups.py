"""Keywords with popup rules on a fake phone: the real keywords, strategies and guard, a fake driver and element source."""
import os

import pytest

from optics_framework.common import test_context
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.popup_guard import PopupRun
from tests.units.fakes import ScriptedModel, Layer, Node, Phone, phone_keywords
from tests.units.popup_helpers import rule

CARD, MAYBE_LATER, MINIMISE, SAVINGS = (1, 2), (10, 20), (30, 40), (70, 80)
CHAT_RULE = rule("Chat", detect={"text_contains": ["chat with us"]}, action={"type": "tap", "target": "Minimise"},
                 check="before_every_step")
NOT_COVERED = rule("Other", detect={"text_contains": ["something else"]})


def app():
    return [Node("Balance card", CARD)]


def chat():
    """A chat bubble that takes any tap on the app until it is minimised."""
    return Layer([Node("Chat with us", (60, 60)), Node("Minimise", MINIMISE, closes=True)], hides=False)


def rate_us(hides=True, then=None):
    return Layer([Node("Rate Us", (50, 50), "android:id/alertTitle"), Node("Maybe Later", MAYBE_LATER, closes=True)],
                 hides, then)


@pytest.fixture
def run():
    popups = PopupRun(id="run1")
    bound = test_context.popup_run.set(popups)
    yield popups
    test_context.popup_run.reset(bound)


@pytest.fixture
def model():
    return ScriptedModel()


@pytest.fixture
def keywords(tmp_path, model, fake_time):
    def build(phone, *rules, modules=None, heal=True, ocr=False):
        return phone_keywords(phone, tmp_path, rules, modules, model if heal else None, ocr)
    return build


def seen(events, *keys):
    return [tuple(event[key] for key in keys) for event in events]


class TestPressElement:
    def test_a_popup_that_hides_the_element(self, keywords, run, model, tmp_path):
        phone = Phone(app(), rate_us())
        keywords(phone, rule()).action_keyword.press_element("Balance card")
        assert phone.taps == [MAYBE_LATER, CARD]
        event, = run.drain()
        assert seen([event], "check", "rule", "verdict", "popup_gone", "keyword", "element", "action") == [
            ("on_failure", "Rate Us", "handled", True, "press_element", "Balance card", "tap Maybe Later")]
        assert event["screenshots"] == ["popup_run1_1_before.png", "popup_run1_1_after.png"]
        assert all(os.path.exists(tmp_path / name) for name in event["screenshots"])
        assert model.prompts == []

    def test_a_tap_target_only_ocr_reads_is_found_through_the_locate_ladder(self, keywords, run):
        popup = Layer([Node("Rate Us", (50, 50), "android:id/alertTitle"), Node("Maybe Later", MAYBE_LATER, closes=True, ocr=True)])
        phone = Phone(app(), popup)
        keywords(phone, rule(), ocr=True).action_keyword.press_element("Balance card")
        assert phone.taps == [MAYBE_LATER, CARD]
        assert seen(run.drain(), "verdict") == [("handled",)]

    def test_a_popup_that_takes_the_tap_is_dismissed_but_the_tap_is_not_repeated(self, keywords, run, model):
        phone = Phone(app(), rate_us(hides=False))
        action = keywords(phone, rule()).action_keyword
        with pytest.raises(OpticsError) as caught:
            action.press_element("Balance card")
        assert caught.value.code == Code.X0201
        assert phone.taps == [CARD, MAYBE_LATER]
        assert seen(run.drain(), "verdict") == [("handled",)]
        assert len(model.prompts) == 1

    def test_a_rule_that_runs_a_module(self, keywords, run):
        phone = Phone(app(), rate_us())
        close = rule(action={"type": "module", "target": "Close Rate Us"})
        keywords(phone, close, modules={"Close Rate Us": [("press element", ["Maybe Later"])]}).action_keyword.press_element(
            "Balance card")
        assert phone.taps == [MAYBE_LATER, CARD]
        assert [e for e in seen(run.drain(), "verdict", "action") if e[0] != "none"] == [("handled", "module Close Rate Us")]

    def test_a_rule_whose_module_the_session_does_not_have(self, keywords, run):
        phone = Phone(app(), rate_us())
        action = keywords(phone, rule(action={"type": "module", "target": "Close Rate Us"})).action_keyword
        with pytest.raises(OpticsError) as caught:
            action.press_element("Balance card")
        assert caught.value.code == Code.E0601
        assert "Close Rate Us" in str(caught.value)
        assert phone.taps == []

    def test_no_rules(self, keywords, run):
        phone = Phone(app(), rate_us())
        action = keywords(phone, heal=False).action_keyword
        with pytest.raises(OpticsError) as caught:
            action.press_element("Balance card")
        assert caught.value.code == Code.E0201
        assert phone.source_reads == 0

    def test_a_dialog_no_rule_covers(self, keywords, run, model, tmp_path):
        phone = Phone(app(), rate_us())
        action = keywords(phone, NOT_COVERED).action_keyword
        with pytest.raises(OpticsError) as caught:
            action.press_element("Balance card")
        assert caught.value.code == Code.E0206
        assert phone.taps == []
        assert model.prompts == []
        event, = run.drain()
        assert all(os.path.exists(tmp_path / name) for name in (*event["screenshots"], event["page_source"]))

    def test_a_rule_that_checks_before_each_step(self, keywords, run):
        phone = Phone(app(), rate_us())
        keywords(phone, rule(check="before_every_step")).action_keyword.press_element("Balance card")
        assert phone.taps == [MAYBE_LATER, CARD]
        assert phone.lookups == ["Balance card"]
        assert seen(run.drain(), "check", "verdict") == [("before_every_step", "handled")]

    def test_the_retry_after_a_dismissed_popup_checks_the_before_each_step_rules_again(self, keywords, run, model):
        phone = Phone(app(), rate_us(then=chat()))
        keywords(phone, rule(), CHAT_RULE).action_keyword.press_element("Balance card")
        assert phone.taps == [MAYBE_LATER, MINIMISE, CARD]
        assert [e[1:] for e in seen(run.drain(), "verdict", "check", "rule") if e[0] == "handled"] == [
            ("on_failure", "Rate Us"), ("before_every_step", "Chat")]
        assert model.prompts == []

    def test_a_rule_that_stops_the_run(self, keywords, run):
        phone = Phone(app(), rate_us())
        action = keywords(phone, rule(then="stop_run")).action_keyword
        with pytest.raises(OpticsError) as caught:
            action.press_element("Balance card")
        assert (caught.value.code, caught.value.details) == (Code.E0408, {"stop_run": True})
        assert run.stop == "Popup 'Rate Us' was dismissed and then ended the run"

    def test_a_screen_without_a_popup_or_the_element(self, keywords, run, model):
        action = keywords(Phone([]), rule()).action_keyword
        with pytest.raises(OpticsError) as caught:
            action.press_element("Balance card")
        assert caught.value.code == Code.E0201
        assert len(model.prompts) == 1
        assert seen(run.drain(), "verdict") == [("none",)]


ASSERTIONS = [
    pytest.param("assert_presence", lambda v: v.assert_presence("Balance card", "0"), id="assert_presence"),
    pytest.param("assert_visibility", lambda v: v.assert_visibility("Balance card", "0"), id="assert_visibility"),
    pytest.param("assert_text", lambda v: v.assert_text("Balance card", "Balance card", "0"), id="assert_text"),
    pytest.param("is_element", lambda v: v.is_element("Balance card", "visible", 0), id="is_element visible"),
    pytest.param("validate_screen", lambda v: v.validate_screen("Balance card", "0"), id="validate_screen"),
]
WAITS = [
    pytest.param("assert_presence", lambda v: v.assert_presence("Balance card", "60"), id="assert_presence"),
    pytest.param("assert_visibility", lambda v: v.assert_visibility("Balance card", "60"), id="assert_visibility"),
    pytest.param("assert_text", lambda v: v.assert_text("Balance card", "Balance card", "60"), id="assert_text"),
    pytest.param("is_element", lambda v: v.is_element("Balance card", "visible", 60), id="is_element visible"),
    pytest.param("validate_element", lambda v: v.validate_element("Balance card", "60"), id="validate_element"),
    pytest.param("validate_screen", lambda v: v.validate_screen("Balance card", "60"), id="validate_screen"),
]
SOFT_CHECKS = [
    pytest.param(lambda v: v.assert_presence("Balance card", "0"), id="assert_presence"),
    pytest.param(lambda v: v.assert_presence("Balance card", "0", fail="false"), id="assert_presence fail off"),
    pytest.param(lambda v: v.validate_screen("Balance card", "0"), id="validate_screen"),
    pytest.param(lambda v: v.is_element("Balance card", "visible", 0), id="is_element visible"),
    pytest.param(lambda v: v.is_element("Balance card", "invisible", 0), id="is_element invisible"),
]
BAD_ARGUMENTS = [
    pytest.param(lambda v: v.assert_presence("Balance card", "0", rule="both"), OpticsError, id="assert_presence rule"),
    pytest.param(lambda v: v.assert_visibility("Balance card", "0", rule="both"), OpticsError, id="assert_visibility rule"),
    pytest.param(lambda v: v.validate_element("Balance card", "0", rule="both"), OpticsError, id="validate_element rule"),
    pytest.param(lambda v: v.assert_presence("Balance card", "soon"), OpticsError, id="assert_presence timeout"),
    pytest.param(lambda v: v.assert_text("Balance card", "Balance card", "soon"), ValueError, id="assert_text timeout"),
    pytest.param(lambda v: v.is_element("Balance card", "visible", "soon"), OpticsError, id="is_element timeout"),
]


class TestAssertions:
    @pytest.mark.parametrize(("name", "check"), ASSERTIONS)
    def test_a_popup_that_hides_the_element(self, keywords, run, name, check):
        phone = Phone(app(), rate_us())
        assert check(keywords(phone, rule()).verifier) in (None, True)
        assert phone.taps == [MAYBE_LATER]
        assert seen(run.drain(), "check", "verdict", "keyword", "element") == [
            ("on_failure", "handled", name, "Balance card")]

    @pytest.mark.parametrize(("name", "check"), WAITS)
    def test_a_popup_is_handled_while_the_assertion_waits(self, keywords, run, fake_time, name, check):
        """A TSO logon shows '***' pages before the menu: the rule acts within seconds, not after the 60 s timeout."""
        phone = Phone(app(), rate_us())
        assert check(keywords(phone, rule()).verifier) in (None, True)
        assert phone.taps == [MAYBE_LATER]
        assert fake_time.now < 5
        assert seen(run.drain(), "check", "verdict", "keyword") == [("on_failure", "handled", name)]

    def test_a_popup_over_a_field_that_keeps_its_old_text_is_handled_while_assert_text_waits(self, keywords, run, fake_time):
        balance = Node("Balance", CARD, value="0.00")
        phone = Phone([balance], rate_us(hides=False))
        tap = phone.tap

        def tap_and_update(x, y):
            tap(x, y)
            if not phone.layers:
                balance.value = "12.50"
        phone.tap = tap_and_update
        keywords(phone, rule()).verifier.assert_text("Balance", "12.50", "60")
        assert phone.taps == [MAYBE_LATER]
        assert fake_time.now < 5

    def test_a_rule_module_that_waits_does_not_run_the_waiting_check_again(self, keywords, run, fake_time):
        """The module's own waits are not the assertion's: the guard must not read the screen again on each of their rounds."""
        phone = Phone(app(), rate_us())
        close = rule(action={"type": "module", "target": "Close Rate Us"})
        steps = [("detect and press", ["Never shown", "10"]), ("press element", ["Maybe Later"])]
        keywords(phone, close, modules={"Close Rate Us": steps}).verifier.assert_presence("Balance card", "60")
        assert phone.taps == [MAYBE_LATER]
        assert phone.source_reads == 2  # one finds the popup, one sees it gone

    def test_a_popup_that_comes_up_after_the_step_started(self, keywords, run, fake_time):
        phone = Phone([])
        verifier = keywords(phone, rule(check="before_every_step")).verifier
        sleep = fake_time.sleep

        def popup_arrives(seconds):
            sleep(seconds)
            if not phone.taps and not phone.layers:
                phone.app, phone.layers = app(), [rate_us()]
        fake_time.sleep = popup_arrives
        verifier.assert_presence("Balance card", "60")
        assert phone.taps == [MAYBE_LATER]
        assert fake_time.now < 5
        assert [e for e in seen(run.drain(), "check", "verdict") if e[1] != "none"] == [("on_failure", "handled")]

    def test_a_wait_with_no_popup_keeps_its_timeout_and_result(self, keywords, run, fake_time):
        verifier = keywords(Phone([]), rule()).verifier
        with pytest.raises(OpticsError) as caught:
            verifier.assert_presence("Balance card", "60")
        assert caught.value.code == Code.E0201
        assert fake_time.now >= 60
        assert seen(run.drain(), "verdict") == [("none",)]

    def test_a_dialog_no_rule_covers_is_reported_after_the_wait(self, keywords, run, fake_time):
        """The dialog may be what the step waits for, so only the check after the wait calls it unknown."""
        phone = Phone(app(), rate_us())
        verifier = keywords(phone, NOT_COVERED).verifier
        with pytest.raises(OpticsError) as caught:
            verifier.assert_presence("Balance card", "10")
        assert caught.value.code == Code.E0206
        assert fake_time.now >= 10
        assert phone.taps == []

    def test_a_rule_that_checks_before_each_step(self, keywords, run):
        phone = Phone(app(), rate_us())
        keywords(phone, rule(check="before_every_step")).verifier.is_element("Balance card", "enabled", 0)
        assert phone.lookups == ["Balance card"]
        assert seen(run.drain(), "check", "verdict") == [("before_every_step", "handled")]

    @pytest.mark.parametrize("check", SOFT_CHECKS)
    def test_a_dialog_no_rule_covers(self, keywords, run, check):
        phone = Phone(app(), rate_us())
        verifier = keywords(phone, NOT_COVERED).verifier
        with pytest.raises(OpticsError) as caught:
            check(verifier)
        assert caught.value.code == Code.E0206
        assert phone.taps == []

    @pytest.mark.parametrize("check", SOFT_CHECKS)
    def test_a_sensitive_popup(self, keywords, run, check):
        phone = Phone(app(), rate_us())
        verifier = keywords(phone, rule(sensitive=True)).verifier
        with pytest.raises(OpticsError) as caught:
            check(verifier)
        assert caught.value.code == Code.E0408
        assert phone.taps == []
        assert run.stop == "Popup 'Rate Us' ended the run; nothing was pressed"

    @pytest.mark.parametrize("check", SOFT_CHECKS)
    def test_a_rule_whose_module_the_session_does_not_have(self, keywords, run, check):
        verifier = keywords(Phone(app(), rate_us()), rule(action={"type": "module", "target": "Close Rate Us"})).verifier
        with pytest.raises(OpticsError) as caught:
            check(verifier)
        assert caught.value.code == Code.E0601

    def test_an_invisible_check_on_an_element_a_popup_hides(self, keywords, run):
        phone = Phone(app(), rate_us())
        verifier = keywords(phone, rule()).verifier
        with pytest.raises(OpticsError) as caught:
            verifier.is_element("Balance card", "invisible", 0)
        assert caught.value.code == Code.E0401
        assert phone.taps == [MAYBE_LATER]
        assert seen(run.drain(), "verdict") == [("handled",)]

    def test_an_invisible_check_on_a_screen_without_a_popup(self, keywords, run):
        keywords(Phone([]), rule()).verifier.is_element("Balance card", "invisible", 0)
        assert seen(run.drain(), "verdict") == [("none",)]

    def test_waiting_for_an_element_to_go_is_one_guarded_step(self, keywords, run):
        """The wait polls, so the popup count must stay one step: a count per poll would reset max_per_step."""
        phone = Phone(app(), rate_us(hides=False))
        built = keywords(phone, rule(check="before_every_step"))
        guard = built.action_keyword._popup
        begins = []
        begin_step = guard.begin_step
        guard.begin_step = lambda keyword, element: (begins.append(keyword), begin_step(keyword, element))[1]
        with pytest.raises(OpticsError) as caught:
            built.verifier.is_element("Balance card", "invisible", 2)
        assert caught.value.code == Code.E0401
        assert begins == ["is_element"]
        assert phone.taps == [MAYBE_LATER]

    def test_invisible_on_multiple_locators_with_a_popup_stays_one_step(self, keywords, run):
        phone = Phone(app(), rate_us())
        built = keywords(phone, rule(), modules={"check": [("Is Element", ["${card}", "invisible", "0"])]})
        for locator in ("Missing", "Balance card"):
            built.flow_control.session.elements.add_element("card", locator)
        guard = built.action_keyword._popup
        begins = []
        begin_step = guard.begin_step
        guard.begin_step = lambda keyword, element: (begins.append(keyword), begin_step(keyword, element))[1]
        with pytest.raises(OpticsError) as caught:
            built.flow_control.execute_module("check")
        assert caught.value.code == Code.E0401
        assert begins == ["is_element"]
        assert phone.taps == [MAYBE_LATER]

    @pytest.mark.parametrize(("call", "error"), BAD_ARGUMENTS)
    def test_arguments_it_cannot_run(self, keywords, run, call, error):
        phone = Phone(app(), rate_us())
        verifier = keywords(phone, rule(check="before_every_step")).verifier
        with pytest.raises(error):
            call(verifier)
        assert phone.taps == []
        assert run.drain() == []

    def test_validate_screen_with_a_rule_it_does_not_know(self, keywords, run):
        phone = Phone(app(), rate_us())
        assert keywords(phone, rule(check="before_every_step")).verifier.validate_screen("Balance card", "0", rule="both") is False
        assert phone.taps == []

    @pytest.mark.parametrize("fail", [True, "false"])
    def test_a_locator_that_is_not_valid(self, keywords, run, fail):
        phone = Phone(app(), rate_us())
        verifier = keywords(phone, rule()).verifier
        with pytest.raises(OpticsError) as caught:
            verifier.assert_presence("id:", "0", fail=fail)
        assert caught.value.code == Code.E0205
        assert phone.taps == []
        assert run.drain() == []

    def test_no_rules(self, keywords, run):
        phone = Phone(app(), rate_us())
        verifier = keywords(phone).verifier
        with pytest.raises(OpticsError) as caught:
            verifier.assert_presence("Balance card", "0")
        assert caught.value.code == Code.E0201
        assert phone.source_reads == 0


class TestDragElement:
    def test_a_popup_that_hides_the_target(self, keywords, run, model):
        phone = Phone([*app(), Node("Savings", SAVINGS)], rate_us())
        keywords(phone, rule()).action_keyword.drag_element("Balance card", "Savings")
        assert (phone.taps, phone.drags, model.prompts) == ([MAYBE_LATER], [(CARD, SAVINGS)], [])
        assert seen(run.drain(), "check", "verdict", "keyword", "element") == [
            ("on_failure", "handled", "drag_element", "Balance card")]
