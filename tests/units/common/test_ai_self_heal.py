import pytest

from optics_framework.common.error import Code, OpticsError
from tests.units.fakes import Node, Phone, ScriptedModel, phone_keywords

LOGIN = (50, 90)
SCROLL_DOWN = {"action": "keyword", "keyword": "scroll", "params": ["down"], "completed": False, "reason": "reveal"}
PRESS_LOGIN = {"action": "keyword", "keyword": "press_element", "params": ["Login"], "completed": True, "reason": "press it"}
HOLD_LOGIN = {"action": "keyword", "keyword": "long_press_element", "params": ["Login", "2"], "completed": True, "reason": "hold it"}


def below_the_fold():
    return Phone([Node("Welcome", (50, 10))], below=[Node("Login", LOGIN)])


class TestPressElement:
    def test_a_heal_that_scrolls_to_the_element_and_presses_it(self, tmp_path):
        phone = below_the_fold()
        phone_keywords(phone, tmp_path, llm=ScriptedModel(SCROLL_DOWN, PRESS_LOGIN)).action_keyword.press_element("Sign in")
        assert (phone.swipes, phone.taps) == (["down"], [LOGIN])

    def test_an_llm_that_cannot_be_built_leaves_the_step_to_fail_unhealed(self, tmp_path):
        keywords = phone_keywords(below_the_fold(), tmp_path, llm=ImportError("the gemini extra is not installed"))
        with pytest.raises(OpticsError) as caught:
            keywords.action_keyword.press_element("Sign in")
        assert caught.value.code == Code.E0201


class TestLongPressElement:
    def test_a_heal_that_scrolls_to_the_element_and_holds_it(self, tmp_path):
        phone = below_the_fold()
        action = phone_keywords(phone, tmp_path, llm=ScriptedModel(SCROLL_DOWN, HOLD_LOGIN)).action_keyword
        action.long_press_element("Sign in", duration="2")
        assert (phone.swipes, phone.holds) == (["down"], [(LOGIN, 2.0)])


class TestUnverifiedDone:
    def test_press_element_cannot_pass_when_the_model_did_nothing(self, tmp_path):
        phone = Phone([Node("Welcome", (50, 10))])
        action = phone_keywords(
            phone, tmp_path, llm=ScriptedModel({"action": "done", "reason": "already done"})
        ).action_keyword

        with pytest.raises(OpticsError) as caught:
            action.press_element("Sign in")

        assert caught.value.code == Code.E0201
        assert phone.taps == []

    def test_enter_text_cannot_pass_when_the_model_did_nothing(self, tmp_path):
        phone = Phone([Node("Welcome", (50, 10))])
        action = phone_keywords(
            phone, tmp_path, llm=ScriptedModel({"action": "done", "reason": "already done"})
        ).action_keyword

        with pytest.raises(OpticsError) as caught:
            action.enter_text("Password field", "s3cret")

        assert caught.value.code == Code.E0201
        assert phone.typed == []
