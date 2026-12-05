"""Keywords with popup rules on a fake phone: the real keywords, strategies and guard, a fake driver and element source."""
import os

import pytest

from optics_framework.common import test_context
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.popup_guard import PopupRun
from tests.units.fakes import ScriptedModel, Layer, Node, Phone, phone_keywords
from tests.units.popup_helpers import rule

CARD, MAYBE_LATER = (1, 2), (10, 20)
NOT_COVERED = rule("Other", detect={"text_contains": ["something else"]})


def app():
    return [Node("Balance card", CARD)]


def rate_us(hides=True):
    return Layer([Node("Rate Us", (50, 50), "android:id/alertTitle"), Node("Maybe Later", MAYBE_LATER, closes=True)], hides)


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
    def build(phone, *rules, modules=None):
        return phone_keywords(phone, tmp_path, rules, modules, model)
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

    def test_a_rule_that_stops_the_run(self, keywords, run):
        phone = Phone(app(), rate_us())
        action = keywords(phone, rule(then="stop_run")).action_keyword
        with pytest.raises(OpticsError) as caught:
            action.press_element("Balance card")
        assert (caught.value.code, caught.value.details) == (Code.E0408, {"stop_run": True})
        assert run.stop == "Popup 'Rate Us' was dismissed and then ended the run"


ASSERTIONS = [
    pytest.param("assert_presence", lambda v: v.assert_presence("Balance card", "0"), id="assert_presence"),
    pytest.param("assert_visibility", lambda v: v.assert_visibility("Balance card", "0"), id="assert_visibility"),
    pytest.param("assert_text", lambda v: v.assert_text("Balance card", "Balance card", "0"), id="assert_text"),
    pytest.param("is_element", lambda v: v.is_element("Balance card", "visible", 0), id="is_element visible"),
    pytest.param("validate_screen", lambda v: v.validate_screen("Balance card", "0"), id="validate_screen"),
]
SOFT_CHECKS = [
    pytest.param(lambda v: v.assert_presence("Balance card", "0"), id="assert_presence"),
    pytest.param(lambda v: v.assert_presence("Balance card", "0", fail="false"), id="assert_presence fail off"),
    pytest.param(lambda v: v.validate_screen("Balance card", "0"), id="validate_screen"),
    pytest.param(lambda v: v.is_element("Balance card", "visible", 0), id="is_element visible"),
    pytest.param(lambda v: v.is_element("Balance card", "invisible", 0), id="is_element invisible"),
]


class TestAssertions:
    @pytest.mark.parametrize(("name", "check"), ASSERTIONS)
    def test_a_popup_that_hides_the_element(self, keywords, run, name, check):
        phone = Phone(app(), rate_us())
        assert check(keywords(phone, rule()).verifier) in (None, True)
        assert phone.taps == [MAYBE_LATER]
        assert seen(run.drain(), "check", "verdict", "keyword", "element") == [
            ("on_failure", "handled", name, "Balance card")]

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

    def test_an_invisible_check_on_an_element_a_popup_hides(self, keywords, run):
        phone = Phone(app(), rate_us())
        verifier = keywords(phone, rule()).verifier
        with pytest.raises(OpticsError) as caught:
            verifier.is_element("Balance card", "invisible", 0)
        assert caught.value.code == Code.E0401
        assert phone.taps == [MAYBE_LATER]
        assert seen(run.drain(), "verdict") == [("handled",)]
