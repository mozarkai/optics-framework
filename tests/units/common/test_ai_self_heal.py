import pytest

from optics_framework.common.error import Code, OpticsError
from tests.units.fakes import Node, Phone, ScriptedModel, phone_keywords

LOGIN = (50, 90)
SCROLL_DOWN = {"action": "keyword", "keyword": "scroll", "params": ["down"], "completed": False, "reason": "reveal"}
PRESS_LOGIN = {"action": "keyword", "keyword": "press_element", "params": ["Login"], "completed": True, "reason": "press it"}
HOLD_LOGIN = {"action": "keyword", "keyword": "long_press_element", "params": ["Login", "2"], "completed": True, "reason": "hold it"}


def below_the_fold():
    return Phone([Node("Welcome", (50, 10)), Node("Login", LOGIN)])


class TestPressElement:
    def test_malformed_model_action_uses_remaining_budget_for_a_valid_action(self, tmp_path):
        phone = below_the_fold()
        model = ScriptedModel(
            {"action": "tapp", "target": "e7"},
            PRESS_LOGIN,
        )
        phone_keywords(phone, tmp_path, llm=model).action_keyword.press_element("Sign in")
        assert phone.taps == [LOGIN]
        assert len(model.prompts) == 2

    def test_undecodable_model_response_uses_remaining_budget(self, tmp_path):
        class UndecodableThenValidModel(ScriptedModel):
            def generate_json(self, prompt, response_schema, images=None, system=None, *, temperature=None):
                if not self.prompts:
                    self.prompts.append(prompt)
                    raise OpticsError(Code.E0801, message="LLM returned non-JSON output")
                return super().generate_json(prompt, response_schema, images, system, temperature=temperature)

        phone = below_the_fold()
        model = UndecodableThenValidModel(PRESS_LOGIN)
        phone_keywords(phone, tmp_path, llm=model).action_keyword.press_element("Sign in")
        assert phone.taps == [LOGIN]
        assert len(model.prompts) == 2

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
