from dataclasses import dataclass

import pytest

from optics_framework.common import ai_self_heal as ash
from optics_framework.common import test_context, trajectory
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.ai_self_heal import (
    AISelfHealHandler,
    HealContext,
    HealKeywordSpec,
    HEAL_ACTION_SCHEMA,
)
from optics_framework.common.runner.test_runnner import pop_heal
from tests.units.fakes import Node, Phone, ScriptedModel, phone_keywords

LOGIN = (50, 90)


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(ash.time, "sleep", lambda *_a, **_k: None)


class FakeLLM:
    """Returns scripted JSON dicts from generate_json, ignoring prompt/images."""

    def __init__(self, scripted):
        self.scripted = list(scripted)
        self.calls = 0
        self.last_prompt = None
        self.last_system = None

    def generate(self, *a, **k):  # pragma: no cover - handler uses generate_json
        raise RuntimeError("unexpected generate() call")

    def generate_json(self, prompt, response_schema, images=None, system=None, temperature=None):
        self.calls += 1
        self.last_prompt = prompt
        self.last_system = system
        assert response_schema is HEAL_ACTION_SCHEMA
        assert images
        assert isinstance(images[0], (bytes, bytearray))
        return self.scripted.pop(0)


@dataclass
class ExecResult:
    ok: bool
    message: str = ""


class FakeExecutor:
    """Records keyword lines dispatched by the handler."""

    def __init__(self, *, fail_keywords=None):
        self.calls = []
        self._fail_keywords = fail_keywords or set()

    def __call__(self, line: str) -> ExecResult:
        self.calls.append(line)
        keyword = line.split()[0] if line else ""
        if keyword in self._fail_keywords:
            return ExecResult(ok=False, message=f"Element not found for '{keyword}'")
        return ExecResult(ok=True)


def _catalog():
    return [
        HealKeywordSpec(name="press_element", signature="press_element <element> [repeat]"),
        HealKeywordSpec(name="enter_text", signature="enter_text <element> <text>"),
        HealKeywordSpec(name="scroll", signature="scroll <direction>"),
        HealKeywordSpec(name="swipe_by_percentage", signature="swipe_by_percentage <percent_x> <percent_y> <direction> [swipe_length]"),
        HealKeywordSpec(name="press_keycode", signature="press_keycode <keycode>"),
        HealKeywordSpec(name="press_by_percentage", signature="press_by_percentage <percent_x> <percent_y>"),
    ]


def _shots():
    return b"PNGBYTES"


def _no_ps():
    return None


def _ctx():
    return HealContext(intent_keyword="press_element", intent_params=["Login"], element="Login")


class TestHandlerActions:
    def test_pressing_the_row_the_locator_names_completes_the_heal(self):
        rows = [
            {"label": "Timers", "cls": "FrameLayout", "act": ["tap"], "rid": "app:id/tab_menu_timer", "bounds": [0, 0, 100, 20]},
            {"label": "Stopwatch", "cls": "FrameLayout", "act": ["tap"], "rid": "app:id/tab_menu_stopwatch", "bounds": [0, 30, 100, 50]},
        ]
        llm = FakeLLM([
            {"action": "keyword", "keyword": "press_element", "target": "e2", "completed": False, "reason": "tab first"},
            {"action": "keyword", "keyword": "press_element", "target": "e1", "completed": True, "reason": "drift"},
        ])
        ctx = HealContext(intent_keyword="press_element", element="//*[@content-desc='Stop watch']")
        res = AISelfHealHandler(llm, FakeExecutor(), _catalog).heal(ctx, _shots, _no_ps, lambda: rows)
        assert res.ok is True
        assert llm.calls == 1


class TestTurnScreens:
    @pytest.mark.parametrize("kept", [True, False])
    def test_each_turn_shows_the_screen_its_keyword_left_and_reads_one_more_only_when_kept(self, kept):
        def screen(*labels):
            return [{"label": label, "cls": "Button", "act": ["tap"], "bounds": [0, 30 * i, 100, 30 * i + 20]}
                    for i, label in enumerate(labels)]
        screens = [screen("Welcome", "More"), screen("Welcome", "Login"), screen("Signed in")]
        reads = []

        def read():
            reads.append(len(reads))
            return screens[min(len(reads) - 1, 2)]
        llm = FakeLLM([
            {"action": "keyword", "keyword": "scroll", "params": ["down"], "completed": False, "reason": "reveal it"},
            {"action": "keyword", "keyword": "press_element", "target": "e3", "completed": True, "reason": "there"},
        ])
        if kept:
            with trajectory.collecting_heals():
                res = AISelfHealHandler(llm, FakeExecutor(), _catalog).heal(_ctx(), _shots, _no_ps, read)
        else:
            res = AISelfHealHandler(llm, FakeExecutor(), _catalog).heal(_ctx(), _shots, _no_ps, read)
        intent, scroll, press, _end = trajectory.heal_document("press_element Login", res.ok, res.message, res.turns, 0.0)["steps"]

        assert (res.ok, len(reads)) == (True, 3 if kept else 2)
        assert '"More"' in intent["message"]
        assert '"Login"' in scroll["observation"]["results"][0]["content"]
        assert ('"Signed in"' in press["observation"]["results"][0]["content"]) is kept


class TestSuggestedSteps:
    def test_budget_exhausted_reports_passed_steps_uncurated(self):
        llm = FakeLLM([
            {"action": "keyword", "keyword": "scroll", "params": ["down"], "reason": "x"}
        ] * 2)
        res = AISelfHealHandler(
            llm, FakeExecutor(), lambda: _catalog(), max_steps=2, curate=True
        ).heal(_ctx(), _shots, _no_ps)
        assert res.ok is False
        assert res.suggested_steps == [("scroll", ["down"]), ("scroll", ["down"])]


class TestPromptContext:

    def _prompt_with_rows(self, element, rows, element_name=""):
        llm = FakeLLM([{"action": "give_up", "reason": "x"}])
        ctx = HealContext(intent_keyword="press_element", intent_params=[element], element=element, element_name=element_name)
        AISelfHealHandler(llm, FakeExecutor(), lambda: _catalog()).heal(ctx, _shots, _no_ps, lambda: rows)
        return llm.last_prompt

    def _closest(self, *args, **kwargs):
        return self._prompt_with_rows(*args, **kwargs).split(ash.CLOSEST_ROWS_HEADER, 1)[1].strip().splitlines()

    def test_no_element_name_line_without_a_name(self):
        assert "TARGET ELEMENT NAME" not in self._prompt_with_rows("Login", [])

    def test_system_prompt_keeps_the_visible_target_rule_without_rows(self):
        llm = FakeLLM([{"action": "give_up", "reason": "x"}])
        AISelfHealHandler(llm, FakeExecutor(), lambda: _catalog()).heal(_ctx(), _shots, lambda: 'Button "Login"')
        assert "If the target is visible, act on it" in llm.last_system
        assert "CURRENT SCREEN row matches" not in llm.last_system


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

    def test_a_curation_that_fails_keeps_every_step_of_the_heal(self, tmp_path):
        model = ScriptedModel(SCROLL_DOWN, PRESS_LOGIN, ConnectionResetError("the curation call dropped"))
        keywords = phone_keywords(below_the_fold(), tmp_path, llm=model)
        keywords.action_keyword.press_element("Sign in")
        assert [step["keyword"] for step in pop_heal(keywords.keyword_map)["suggested_steps"]] == ["scroll", "press_element"]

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

    def test_an_llm_config_error_stops_the_session(self, tmp_path):
        phone, llm = Phone([]), OpticsError(Code.E0501, "credentials_path does not exist")
        with pytest.raises(OpticsError) as caught:
            phone_keywords(phone, tmp_path, llm=llm)
        assert caught.value.code == Code.E0501

    def test_the_heal_prompt_names_the_suite_element(self, tmp_path):
        model = ScriptedModel()
        action = phone_keywords(Phone([]), tmp_path, llm=model).action_keyword
        named = test_context.element_names.set({"//*[@content-desc='Chronometer']": "stopwatch_tab"})
        try:
            with pytest.raises(OpticsError):
                action.press_element("//*[@content-desc='Chronometer']")
        finally:
            test_context.element_names.reset(named)
        assert "TARGET ELEMENT NAME (from the test suite): stopwatch_tab" in model.prompts[0]


class TestLongPressElement:
    def test_a_heal_that_scrolls_to_the_element_and_holds_it(self, tmp_path):
        phone = below_the_fold()
        action = phone_keywords(phone, tmp_path, llm=ScriptedModel(SCROLL_DOWN, HOLD_LOGIN)).action_keyword
        action.long_press_element("Sign in", duration="2")
        assert (phone.swipes, phone.holds) == (["down"], [(LOGIN, 2.0)])
