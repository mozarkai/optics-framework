import pytest

from optics_framework.common import ai_self_heal
from optics_framework.common.ai_self_heal import (
    AISelfHealHandler,
    HealContext,
    HealKeywordSpec,
    KeywordExecResult,
)
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.llm_interface import LLMInterface
from tests.units.fakes import Node, Phone, ScriptedModel, phone_keywords

LOGIN = (50, 90)
SCROLL_DOWN = {"action": "keyword", "keyword": "scroll", "params": ["down"], "completed": False, "reason": "reveal"}
PRESS_LOGIN = {"action": "keyword", "keyword": "press_element", "params": ["Login"], "completed": True, "reason": "press it"}
HOLD_LOGIN = {"action": "keyword", "keyword": "long_press_element", "params": ["Login", "2"], "completed": True, "reason": "hold it"}
GIVE_UP = {"action": "give_up", "reason": "no such control on this screen"}
MALFORMED = {"action": "tapp", "target": "e7", "reason": "pressed the wrong thing"}

PNG = b"\x89PNG\r\n\x1a\n"
HEAL_CATALOG = [HealKeywordSpec("press_element", "press_element <element> [repeat]")]


def below_the_fold():
    return Phone([Node("Welcome", (50, 10))], below=[Node("Login", LOGIN)])


def heal_with(replies, *, max_steps=5):
    """A heal over one screenshot with ``replies`` as the model's answers; the result, the model and the lines it ran."""
    ran = []
    llm = ScriptedModel(*replies)
    handler = AISelfHealHandler(
        llm,
        lambda line: ran.append(line) or KeywordExecResult(True),
        lambda: list(HEAL_CATALOG),
        max_steps=max_steps,
    )
    ctx = HealContext("press_element", ["Login"], element="text=Login")
    return handler.heal(ctx, lambda: PNG, lambda: None), llm, ran


class _TextModel(LLMInterface):
    """A model that answers with prose, which the client refuses as non-JSON output."""

    def __init__(self, text):
        self.text, self.asks = text, 0

    def generate(self, prompt, images=None, system=None, response_schema=None, *, temperature=None):
        self.asks += 1
        return self.text


class TestUnusableReplies:
    """A reply naming none of the three actions is asked again, inside the same step budget."""

    def test_a_malformed_reply_is_asked_again_and_the_heal_still_recovers(self):
        result, llm, ran = heal_with([MALFORMED, PRESS_LOGIN])

        assert result.ok
        assert ran == ["press_element Login"]
        assert len(llm.prompts) == 2

    def test_repeated_malformed_replies_exhaust_the_budget_without_running_a_keyword(self):
        result, llm, ran = heal_with([MALFORMED] * 3, max_steps=3)

        assert not result.ok
        assert ran == []
        assert result.action is None
        assert len(llm.prompts) == 3
        assert "unusable" in result.message.lower()

    def test_an_explicit_give_up_ends_the_heal_at_once(self):
        result, llm, ran = heal_with([GIVE_UP])

        assert (result.ok, result.action.action, result.message) == (False, "give_up", GIVE_UP["reason"])
        assert ran == []
        assert len(llm.prompts) == 1

    def test_a_reply_that_is_not_a_json_object_is_asked_again(self):
        result, llm, ran = heal_with([["done"], PRESS_LOGIN])

        assert result.ok
        assert ran == ["press_element Login"]
        assert len(llm.prompts) == 2

    def test_a_valid_keyword_reply_runs_once_and_is_unchanged(self):
        result, llm, ran = heal_with([PRESS_LOGIN])

        assert (result.ok, result.action.keyword, result.action.params) == (True, "press_element", ["Login"])
        assert ran == ["press_element Login"]
        assert len(llm.prompts) == 1

    def test_an_llm_error_still_ends_the_heal_without_asking_again(self):
        error = OpticsError(Code.E0801, message="LLM returned non-JSON output: ...")
        result, llm, ran = heal_with([error])

        assert not result.ok
        assert result.message.startswith("LLM error:")
        assert ran == []
        assert len(llm.prompts) == 1

    def test_prose_from_the_client_is_not_retried_as_a_malformed_reply(self):
        model = _TextModel("I could not find the login button.")
        handler = AISelfHealHandler(
            model, lambda line: KeywordExecResult(True), lambda: list(HEAL_CATALOG), max_steps=3,
        )
        result = handler.heal(HealContext("press_element", ["Login"], element="text=Login"), lambda: PNG, lambda: None)

        assert not result.ok
        assert result.message.startswith("LLM error:")
        assert model.asks == 1

    def test_the_allowlist_still_refuses_a_keyword_outside_it(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ai_self_heal, "_SETTLE_SECONDS", 0)
        phone = below_the_fold()
        llm = ScriptedModel(
            MALFORMED,
            {"action": "keyword", "keyword": "delete_app", "params": [], "completed": True, "reason": "remove it"},
            GIVE_UP,
        )

        keywords = phone_keywords(phone, tmp_path, llm=llm)
        with pytest.raises(OpticsError) as caught:
            keywords.action_keyword.press_element("Sign in")

        assert caught.value.code == Code.E0201
        assert phone.taps == []
        assert len(llm.prompts) == 3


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
