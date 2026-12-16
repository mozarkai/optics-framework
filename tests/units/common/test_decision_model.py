from pathlib import Path

import pytest
import yaml

import optics_framework

from optics_framework.common.ai_self_heal import HealRecord
from optics_framework.common.config_handler import Config, DependencyConfig, config_from
from optics_framework.common.decision_model import (
    NONE,
    Decider,
    Decision,
    LLMDecisionModel,
    Option,
    Situation,
    decider_from_config,
)
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.error_detection import describe_detected_error
from optics_framework.common.llm_interface import LLMInterface
from optics_framework.common.logging_config import internal_logger, use_secrets
from optics_framework.common.nl_agent import NaturalLanguageAgent
from optics_framework.common.optics_builder import session_decider
from optics_framework.common.screen_errors import detect_screen_errors
from tests.units.fakes import Node, Phone, ScriptedDecisionModel, ScriptedModel, phone_keywords

CLEANUP = "recording_cleanup"
STEPS = (Option("1", "scroll down"), Option("2", "press Login"))
PASSWORD = "hunter2-sesame"


def situation(pick="one", context="Welcome / Login", feature=CLEANUP):
    return Situation(feature, "Which steps reproduce the goal?", context, pick)


def chose(*ids, reason="the scroll only revealed Login"):
    return Decision(ids, reason, "fake")


@pytest.fixture
def password():
    use_secrets({PASSWORD})
    yield PASSWORD
    use_secrets(set())


@pytest.fixture
def decision_log(internal_log, caplog):
    """Each line logged on optics.internal, from INFO up, whatever level an earlier test left it at."""
    with caplog.at_level("INFO", logger="optics.internal"):
        yield internal_log


def warnings(log):
    return [text for level, text in log if level == "WARNING" and text.startswith("Decision ")]


def infos(log):
    return [text for level, text in log if level == "INFO" and text.startswith("Decision ")]


class TestDecider:
    def test_a_feature_without_a_model_gets_none_and_no_model_is_asked(self):
        model = ScriptedDecisionModel(chose("1"))
        decider = Decider({CLEANUP: model})

        assert decider.decide(situation(feature="error_detection"), STEPS) is None
        assert model.shown == []
        assert (decider.configured(CLEANUP), decider.configured("error_detection")) == (True, False)

    def test_a_choice_comes_back_with_its_reason_and_model(self, decision_log):
        decider = Decider({CLEANUP: ScriptedDecisionModel(chose("2"))})

        decision = decider.decide(situation(), STEPS)

        assert decision == Decision(("2",), "the scroll only revealed Login", "fake")
        assert decision.choice == "2"
        [line] = infos(decision_log)
        assert line.startswith("Decision recording_cleanup by fake: chose 2 in ")
        assert line.endswith(": the scroll only revealed Login")

    @pytest.mark.parametrize("ids", [("2", "1"), (NONE,)], ids=["several ids", "none of them"])
    def test_pick_some_returns_the_ids_the_model_chose(self, ids):
        decider = Decider({CLEANUP: ScriptedDecisionModel(chose(*ids))})

        assert decider.decide(situation(pick="some"), STEPS).chosen == ids

    @pytest.mark.parametrize(("reply", "pick", "why"), [
        (chose("3"), "some", "it chose '3', which was not offered"),
        (chose("1", "2"), "one", "it chose 2 options where one was asked for"),
        (chose(NONE, "1"), "some", "it chose 'none' together with other options"),
        (chose(), "some", "it chose nothing"),
        (Decision("12", "a string, not ids", "fake"), "one", "its chosen ids are not a list of ids"),
        ({"choice": "1"}, "one", "the model returned dict, not a Decision"),
        (OpticsError(Code.E0801, message="LLM returned non-JSON output: Sure!"), "one", "non-JSON output: Sure!"),
    ], ids=["not offered", "two for pick one", "none with another", "nothing", "a string", "not a decision", "an error"])
    def test_a_reply_that_is_not_a_choice_among_the_options_gives_none_and_says_why(self, decision_log, reply, pick, why):
        decider = Decider({CLEANUP: ScriptedDecisionModel(reply)})

        assert decider.decide(situation(pick=pick), STEPS) is None
        [line] = warnings(decision_log)
        assert line.startswith("Decision recording_cleanup by fake: none, ")
        assert why in line

    def test_the_model_sees_no_secret_and_the_ids_stay_as_offered(self, password):
        model = ScriptedDecisionModel(chose("pin"))
        decider = Decider({CLEANUP: model})
        options = (Option("pin", f"type {password} into PIN"), Option("skip", "press Skip"))

        decider.decide(Situation(CLEANUP, f"Keep typing {password}?", f"the field shows {password}"), options)

        [(shown, offered)] = model.shown
        assert password not in repr((shown, offered))
        assert (shown.question, shown.context) == ("Keep typing ****?", "the field shows ****")
        assert offered == (Option("pin", "type **** into PIN"), Option("skip", "press Skip"))

    def test_a_long_context_is_masked_then_cut_and_the_log_says_so(self, password, decision_log):
        model = ScriptedDecisionModel(chose("1"))
        decider = Decider({CLEANUP: model}, max_context_chars=40)
        long_option = Option("1", "x" * 100)

        decider.decide(situation(context="a" * 36 + password + " and more after the cut"), (long_option, STEPS[1]))

        [(shown, offered)] = model.shown
        assert shown.context == "a" * 36 + "****"
        assert offered[0] == long_option
        assert "context truncated from 63 to 40 chars" in infos(decision_log)[0]

    @pytest.mark.parametrize(("reply", "logged", "masked"), [
        (chose("1", reason=f"it typed {PASSWORD}"), infos, ": it typed ****"),
        (OpticsError(Code.E0801, message=f"LLM returned non-JSON output: {PASSWORD}"), warnings, "non-JSON output: ****;"),
    ], ids=["a reason", "an error"])
    def test_a_secret_in_a_models_reason_or_error_is_masked_in_the_log(self, password, decision_log, reply, logged, masked):
        Decider({CLEANUP: ScriptedDecisionModel(reply)}).decide(situation(), STEPS)

        [line] = logged(decision_log)
        assert password not in line
        assert masked in line

    def test_what_a_model_logs_while_it_decides_is_masked_with_the_sessions_secrets(self, password, decision_log):
        class LogsItsReply(ScriptedDecisionModel):
            def decide(self, situation, options):
                internal_logger.info("provider replied: the field holds %s", password)
                return super().decide(situation, options)

        Decider({CLEANUP: LogsItsReply(chose("1"))}).decide(situation(), STEPS)

        assert "provider replied: the field holds ****" in [text for _, text in decision_log]

    def test_a_secret_past_the_cut_never_reaches_the_model(self, password):
        model = ScriptedDecisionModel(chose("1"))

        Decider({CLEANUP: model}, max_context_chars=10).decide(situation(context="0123456789" + password), STEPS)

        [(shown, _)] = model.shown
        assert shown.context == "0123456789"

    def test_a_reply_later_than_the_timeout_is_dropped(self, decision_log):
        model = ScriptedDecisionModel(chose("1"), chose("1"), delay_s=30)
        decider = Decider({CLEANUP: model}, timeout_s=0.05)

        assert decider.decide(situation(), STEPS) is None
        model.release()
        again = decider.decide(situation(), STEPS)

        assert (again.chosen, again.cached, len(model.shown)) == (("1",), False, 2)
        assert "none, no reply within 0.05 s" in warnings(decision_log)[0]

    def test_an_identical_situation_reuses_the_answer_without_spending_the_budget(self, decision_log):
        model = ScriptedDecisionModel(chose("1"), chose("2"))
        decider = Decider({CLEANUP: model}, max_decisions=1)

        first, second = decider.decide(situation(), STEPS), decider.decide(situation(), STEPS)

        assert (first.cached, second.cached, second.chosen, len(model.shown)) == (False, True, ("1",), 1)
        assert "(cached)" in infos(decision_log)[1]

    def test_a_feature_stops_asking_once_its_decisions_are_spent_and_leaves_another_its_own(self, decision_log):
        model, other = ScriptedDecisionModel(chose("1"), chose("2"), chose("1")), ScriptedDecisionModel(chose("2"))
        decider = Decider({CLEANUP: model, "another": other}, max_decisions=2)

        made = [decider.decide(situation(context=f"screen {n}"), STEPS) for n in range(3)]

        assert [d.chosen if d else None for d in made] == [("1",), ("2",), None]
        assert len(model.shown) == 2
        assert "none, its 2 decisions are spent" in warnings(decision_log)[0]
        assert decider.decide(situation(feature="another"), STEPS).chosen == ("2",)

    def test_a_failed_decision_is_asked_again_next_time(self):
        model = ScriptedDecisionModel(RuntimeError("503 from the provider"), chose("2"))
        decider = Decider({CLEANUP: model})

        assert decider.decide(situation(), STEPS) is None
        assert decider.decide(situation(), STEPS).chosen == ("2",)

    @pytest.mark.parametrize(("options", "pick", "message"), [
        ((Option(NONE, "nothing"),), "one", "no option may use it as its id"),
        ((Option("1", "a"), Option("1", "b")), "one", "each option needs its own id"),
        (STEPS, "all", "pick must be one of"),
    ], ids=["an id named none", "a repeated id", "an unknown pick"])
    def test_a_situation_no_model_can_answer_is_the_callers_mistake(self, options, pick, message):
        model = ScriptedDecisionModel(chose("1"))
        decider, asked = Decider({CLEANUP: model}), situation(pick=pick)

        with pytest.raises(ValueError, match=message):
            decider.decide(asked, options)
        assert model.shown == []


class TestProviders:
    def test_an_llm_model_offers_the_ids_as_an_enum_and_reads_its_choice(self):
        llm = ScriptedModel({"choice": "2", "reason": "Login is what was pressed"})

        decision = Decider({CLEANUP: LLMDecisionModel(llm, "gemini:gemini-2.5-flash")}).decide(situation(), STEPS)

        assert decision == Decision(("2",), "Login is what was pressed", "gemini:gemini-2.5-flash")
        [schema] = llm.schemas
        assert schema["properties"]["choice"]["enum"] == ["1", "2", NONE]
        assert schema["required"] == ["choice", "reason"]
        assert "- 1: scroll down\n- 2: press Login\n- none: none of these" in llm.prompts[0]

    @pytest.mark.parametrize(("chosen", "expected"), [(["2", "1"], ("2", "1")), ([], (NONE,))],
                             ids=["several", "an empty list is none"])
    def test_an_llm_model_picks_some_from_an_array_of_the_ids(self, chosen, expected):
        llm = ScriptedModel({"chosen": chosen, "reason": "both are needed"})

        decision = Decider({CLEANUP: LLMDecisionModel(llm)}).decide(situation(pick="some"), STEPS)

        assert decision.chosen == expected
        assert llm.schemas[0]["properties"]["chosen"]["items"]["enum"] == ["1", "2", NONE]

    def test_an_llm_reply_that_is_not_json_gives_none(self, decision_log):
        class Chatty(LLMInterface):
            def generate(self, prompt, images=None, system=None, response_schema=None, *, temperature=None):
                return "Sure! I would keep step 2."

        assert Decider({CLEANUP: LLMDecisionModel(Chatty(), "chatty")}).decide(situation(), STEPS) is None
        assert "LLM returned non-JSON output: Sure!" in warnings(decision_log)[0]

    def test_an_llm_reply_without_a_choice_gives_none(self, decision_log):
        llm = ScriptedModel({"reason": "I could not decide"})

        assert Decider({CLEANUP: LLMDecisionModel(llm, "m")}).decide(situation(), STEPS) is None
        assert 'the reply has no "choice"' in warnings(decision_log)[0]


def llm_config(**decision_models):
    return {"llm_models": [{"openai": DependencyConfig(enabled=True)}, {"gemini": DependencyConfig(enabled=False)}],
            "decision_models": decision_models}


class TestConfig:
    def test_a_feature_names_its_engine_and_the_bounds_have_defaults(self):
        settings = Config(**llm_config(features={CLEANUP: {"engine": "openai", "model": "gpt-5-nano"}})).decision_models

        assert (settings.timeout_s, settings.max_decisions, settings.max_context_chars) == (10.0, 50, 20000)
        assert (settings.features[CLEANUP].engine, settings.features[CLEANUP].model) == ("openai", "gpt-5-nano")

    @pytest.mark.parametrize(("settings", "message"), [
        ({"features": {CLEANUP: {"engine": "gemini"}}},
         "decision_models.features.recording_cleanup.engine: 'gemini' is not an enabled entry in the llm_models"),
        ({"timeout_s": 0}, "decision_models.timeout_s: Input should be greater than 0"),
        ({"max_decisions": 0}, "decision_models.max_decisions: Input should be greater than or equal to 1"),
        ({"max_context_chars": 0}, "decision_models.max_context_chars: Input should be greater than or equal to 1"),
        ({"features": {CLEANUP: {"engine": "openai", "temperature": 0}}},
         "decision_models.features.recording_cleanup.temperature: Extra inputs are not permitted"),
    ], ids=["a disabled engine", "no time", "no decisions", "no context", "an unknown key"])
    def test_a_config_that_cannot_decide_is_refused_naming_the_field(self, settings, message):
        data = llm_config(**settings)

        with pytest.raises(OpticsError) as refused:
            config_from(data)

        assert refused.value.code == Code.E0501
        assert message in refused.value.message

    def test_a_device_with_its_own_llm_models_needs_the_engine_there(self):
        device = {"driver_sources": [{"playwright": {"enabled": True}}],
                  "llm_models": [{"gemini": {"enabled": True}}]}

        data = {**llm_config(features={CLEANUP: {"engine": "openai"}}), "devices": {"PH1": device}}

        with pytest.raises(OpticsError) as refused:
            config_from(data)

        assert "'openai' is not an enabled entry in the llm_models of device PH1" in refused.value.message

    def test_the_sample_block_is_a_valid_config_once_it_is_uncommented_and_its_engine_enabled(self):
        sample = (Path(optics_framework.__file__).parent / "samples" / "android" / "config.yaml").read_text(encoding="utf-8")
        start = sample.index("# decision_models:")
        block = yaml.safe_load("\n".join(line.removeprefix("# ") for line in sample[start:].splitlines()))

        config = Config(llm_models=[{"gemini": DependencyConfig(enabled=True)}], **block)

        assert config.decision_models.features[CLEANUP].model == "gemini-2.5-flash"

    def test_without_decision_models_no_feature_has_a_model(self):
        assert session_decider(Config()).configured(CLEANUP) is False

    def test_a_configured_engine_starts_at_its_first_decision_with_the_feature_model(self, decision_log):
        started = []

        def start(engine, model):
            started.append((engine, model))
            return ScriptedModel({"chosen": ["2"], "reason": "press only"})

        settings = Config(**llm_config(features={CLEANUP: {"engine": "openai", "model": "gpt-5-nano"},
                                                 "error_detection": {"engine": "openai"},
                                                 "error_detecton": {"engine": "openai"}})).decision_models
        decider = decider_from_config(settings, start)
        assert started == []

        decision = decider.decide(situation(pick="some"), STEPS)

        assert (decision.chosen, decision.model, started) == (("2",), "openai:gpt-5-nano", [("openai", "gpt-5-nano")])
        assert any("decision_models.features.error_detecton: no feature asks for decisions" in text
                   for _, text in decision_log)
        assert not any("decision_models.features.error_detection:" in text for _, text in decision_log)

    def test_an_engine_that_cannot_start_fails_only_its_decisions(self, decision_log):
        def start(engine, model):
            raise OpticsError(Code.E0601, message="The 'openai' LLM engine requires the optional dependency 'openai'.")

        settings = Config(**llm_config(features={CLEANUP: {"engine": "openai"}})).decision_models

        assert decider_from_config(settings, start).decide(situation(), STEPS) is None
        assert "requires the optional dependency 'openai'" in warnings(decision_log)[0]


SCROLL_DOWN = {"action": "keyword", "keyword": "scroll", "params": ["down"], "completed": False, "reason": "reveal"}
PRESS_LOGIN = {"action": "keyword", "keyword": "press_element", "params": ["Login"], "completed": True, "reason": "press"}


class TestRecordingCleanup:
    """Self-heal's recovery steps, kept or dropped by the session's recording_cleanup model."""

    def heal(self, tmp_path, model):
        llm, heals = ScriptedModel(SCROLL_DOWN, PRESS_LOGIN), HealRecord()
        phone = Phone([Node("Welcome", (50, 10))], below=[Node("Login", (50, 90))])
        action = phone_keywords(phone, tmp_path, llm=llm, decisions={CLEANUP: model}, heals=heals).action_keyword
        action.press_element("Sign in")
        kept = [step["keyword"] for step in heals.pop()["suggested_steps"]]
        return kept, phone, llm

    def test_the_model_keeps_the_steps_it_chooses_and_the_session_llm_only_heals(self, tmp_path):
        model = ScriptedDecisionModel(chose("2"))

        kept, phone, llm = self.heal(tmp_path, model)

        assert (kept, phone.taps, len(llm.prompts)) == (["press_element"], [(50, 90)], 2)
        [(shown, options)] = model.shown
        assert (shown.feature, shown.pick) == (CLEANUP, "some")
        assert [(o.id, o.text.split()[0]) for o in options] == [("1", "scroll"), ("2", "press_element")]

    @pytest.mark.parametrize("reply", [chose(NONE), RuntimeError("the model is down")], ids=["none", "an error"])
    def test_a_decision_to_keep_nothing_or_no_decision_keeps_every_step(self, tmp_path, reply):
        kept, _, llm = self.heal(tmp_path, ScriptedDecisionModel(reply))

        assert (kept, len(llm.prompts)) == (["scroll", "press_element"], 2)



def _row(text, act=("tap",)):
    return {"text": text, "act": list(act), "bounds": [0, 0, 10, 10], "loc": f'//button[@name="{text}"]', "extra": {"class": "button"}}


def test_an_instruction_keeps_only_the_steps_its_cleanup_model_chooses():
    screen = [_row("Menu"), _row("Login")]

    def run(keyword, params):
        if "Login" in str(params):
            screen.append(_row("Welcome", act=()))
        return None, None
    llm = ScriptedModel(
        {"last_step": "none", "thought": "the menu may hold Login", "action": "tap", "target": "e1"},
        {"last_step": "unknown", "thought": "Login signs in", "action": "tap", "target": "e2", "expect_present": ["Welcome"]},
        {"last_step": "pass", "thought": "signed in", "action": "done", "expect_present": ["Welcome"]},
    )
    model = ScriptedDecisionModel(chose("2", reason="the menu was a detour"))
    agent = NaturalLanguageAgent(
        llm, lambda: b"", lambda _png: [dict(row) for row in screen], run, {"press_element": lambda element: None},
        curate_on_done=True, decider=Decider({CLEANUP: model}),
    )

    result = agent.run("sign in")

    assert (result.status, result.message) == ("done", "signed in (kept 1 of 2 steps)")
    assert result.successful_steps == [("press_element", ["${login_button}"])]
    assert len(llm.prompts) == 3
    [(shown, options)] = model.shown
    assert [option.id for option in options] == ["1", "2"]


ERRORS = {
    "ERR_PAYMENT": {"match_string": "Payment failed", "description": "The card was declined", "severity": "critical"},
    "ERR_SESSION": {"match_string": "Session expired", "description": "Sign in again", "severity": "major"},
}
REWORDED = "Checkout | Payment couldn't be processed. Try another card."


class TestErrorDetection:
    """On-screen errors: the definitions' exact matches first, the error_detection model only for other wording."""

    def detect(self, screen, model=None, definitions=ERRORS):
        decider = Decider({"error_detection": model}) if model else None
        return detect_screen_errors(screen, definitions, decider, context_label="end_of_run")

    def test_the_model_finds_an_error_in_other_words_and_the_report_says_who_matched_it(self):
        model = ScriptedDecisionModel(chose("1", reason="the card payment did not go through"))

        [found] = self.detect(REWORDED, model)

        assert (found["error_code"], found["matched_on"], found["detected_at"]) == ("ERR_PAYMENT", "model", "end_of_run")
        assert describe_detected_error(found) == (
            "ERR_PAYMENT | critical | Payment failed | The card was declined"
            " (matched by fake: the card payment did not go through)"
        )
        [(shown, options)] = model.shown
        assert (shown.feature, shown.pick, shown.context) == ("error_detection", "some", REWORDED)
        assert [(o.id, o.text) for o in options] == [
            ("1", "ERR_PAYMENT - Payment failed - The card was declined"), ("2", "ERR_SESSION - Session expired - Sign in again"),
        ]

    def test_a_screen_can_show_several_errors(self):
        assert [e["error_code"] for e in self.detect(REWORDED, ScriptedDecisionModel(chose("2", "1")))] == [
            "ERR_SESSION", "ERR_PAYMENT",
        ]

    def test_an_exact_match_wins_and_the_model_is_not_asked(self):
        model = ScriptedDecisionModel(chose("2"))

        [found] = self.detect("Your session expired", model)

        assert (found["error_code"], found["matched_on"], model.shown) == ("ERR_SESSION", "match_string", [])

    @pytest.mark.parametrize("model", [
        ScriptedDecisionModel(chose(NONE)), ScriptedDecisionModel(RuntimeError("the model is down")), None,
    ], ids=["the model sees no error", "the model fails", "no error_detection model"])
    def test_without_a_model_match_the_screen_shows_no_error(self, model):
        assert self.detect(REWORDED, model) == []

    def test_the_model_picks_among_the_definitions_of_one_code(self):
        definitions = {"ERR_PAYMENT": [ERRORS["ERR_PAYMENT"], {"match_string": "Card expired", "description": "Use another card"}]}

        [found] = self.detect(REWORDED, ScriptedDecisionModel(chose("2")), definitions)

        assert (found["error_code"], found["match_string"]) == ("ERR_PAYMENT", "Card expired")
