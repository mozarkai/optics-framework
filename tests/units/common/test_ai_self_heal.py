import pytest

from optics_framework.common import test_context, trajectory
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

    def test_a_heal_hands_each_turn_to_the_surface_collecting_trajectories(self, tmp_path):
        keywords = phone_keywords(below_the_fold(), tmp_path, llm=ScriptedModel(SCROLL_DOWN, PRESS_LOGIN))
        named = test_context.element_names.set({"Sign in": "login_button"})
        try:
            with trajectory.collecting_heals() as heals:
                keywords.action_keyword.press_element("Sign in")
        finally:
            test_context.element_names.reset(named)
        heal, = heals
        turns = [step for step in heal["steps"] if step.get("tool_calls")]

        assert heal["extra"] == {"intent": "press_element Sign in (login_button)", "healed": True}
        assert [t["tool_calls"][0]["function_name"] for t in turns] == ["scroll", "press_element"]
        assert [t["reasoning_content"] for t in turns] == ["reveal", "press it"]

    def test_a_heal_that_gives_up_is_kept_for_the_trajectory_too(self, tmp_path):
        stale = {"action": "keyword", "keyword": "press_element", "target": "e999", "params": [], "reason": "try e999"}
        model = ScriptedModel(stale, {"action": "give_up", "reason": "no login on this screen"})
        keywords = phone_keywords(Phone([Node("Welcome", (50, 10))]), tmp_path, llm=model)
        with trajectory.collecting_heals() as heals, pytest.raises(OpticsError):
            keywords.action_keyword.press_element("Sign in")
        heal, = heals
        unbound, gave_up = heal["steps"][1:3]

        assert heal["extra"]["healed"] is False
        assert "tool_calls" not in unbound
        assert "e999" in unbound["message"]
        assert unbound["observation"]["results"][0]["content"].startswith("FAIL")
        assert gave_up["reasoning_content"] == "no login on this screen"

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
