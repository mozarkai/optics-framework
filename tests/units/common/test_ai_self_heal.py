import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.config_handler import Config
from optics_framework.common.session_manager import SessionManager
from optics_framework.common.instance_fallback import InstanceFallback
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

    @pytest.mark.parametrize("llm", [
        ImportError("the gemini extra is not installed"),
        RuntimeError("provider failed at https://alice:swordfish@example.test"),
        OpticsError(Code.E0501, message="invalid credentials path"),
        InstanceFallback([]),
    ], ids=["missing-extra", "provider-failure", "bad-config", "empty-engine"])
    def test_an_unavailable_self_heal_engine_refuses_to_build_the_keywords(self, tmp_path, llm):
        phone = below_the_fold()
        with pytest.raises(OpticsError) as caught:
            phone_keywords(phone, tmp_path, llm=llm)
        assert caught.value.code == Code.E0603
        assert "provider and model settings" in caught.value.hint
        assert phone.taps == []
        assert "swordfish" not in caught.value.message


class TestLongPressElement:
    def test_a_heal_that_scrolls_to_the_element_and_holds_it(self, tmp_path):
        phone = below_the_fold()
        action = phone_keywords(phone, tmp_path, llm=ScriptedModel(SCROLL_DOWN, HOLD_LOGIN)).action_keyword
        action.long_press_element("Sign in", duration="2")
        assert (phone.swipes, phone.holds) == (["down"], [(LOGIN, 2.0)])


def test_a_driverless_dry_run_refuses_enabled_self_heal_without_a_model():
    manager = SessionManager()
    before = set(manager.sessions)
    config = Config(ai_self_heal=True)
    with pytest.raises(OpticsError) as caught:
        manager.create_session(config, None, None, None, None, open_devices=False)
    assert caught.value.code == Code.E0603
    assert set(manager.sessions) == before
