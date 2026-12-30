"""Keywords with popup rules on a fake phone: the real keywords, strategies and guard, a fake driver and element source."""
import os

import pytest

from optics_framework.common import keyword_outcome, test_context
from optics_framework.common.decision_model import POPUP_HANDLING, Decision
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.popup_guard import PopupRun
from tests.units.fakes import Layer, Node, Phone, ScriptedDecisionModel, ScriptedModel, phone_keywords
from tests.units.popup_helpers import rule

CARD, MAYBE_LATER, MINIMISE, SAVINGS = (1, 2), (10, 20), (30, 40), (70, 80)
NOT_COVERED = rule("Other", detect={"text_contains": ["something else"]})


def app():
    return [Node("Balance card", CARD)]


def rate_us(hides=True):
    return Layer([Node("Rate Us", (50, 50), "android:id/alertTitle"), Node("Maybe Later", MAYBE_LATER, closes=True)], hides)


@pytest.fixture
def run():
    return PopupRun(id="run1")


@pytest.fixture
def model():
    return ScriptedModel()


@pytest.fixture
def keywords(tmp_path, model, fake_time, run):
    def build(phone, *rules, modules=None):
        return phone_keywords(phone, tmp_path, rules, modules, model, popups=run)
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

    def test_a_popup_module_or_tap_does_not_leak_locators_into_the_enclosing_step(self, keywords, run, tmp_path):
        phone = Phone(app(), rate_us())
        close = rule(action={"type": "module", "target": "Close Rate Us"})
        built = keywords(phone, close, modules={"Close Rate Us": [("press element", ["${dismiss}"])]})
        built.flow_control.session.elements.elements["dismiss"] = ["Stale Dismiss", "Maybe Later"]
        with keyword_outcome.capture() as outcome:
            built.action_keyword.press_element("Balance card")
        assert phone.taps == [MAYBE_LATER, CARD]
        assert outcome.locators == []
        assert outcome.errors == []

        phone_ocr = Phone(app(), Layer([
            Node("Rate Us", (50, 50), "android:id/alertTitle"),
            Node("Maybe Later", MAYBE_LATER, closes=True, ocr=True),
        ]))
        built_ocr = phone_keywords(
            phone_ocr, tmp_path, (rule(check="before_every_step"),), ocr=True, popups=run,
        )
        with keyword_outcome.capture() as outcome_ocr:
            built_ocr.action_keyword.press_element("Balance card")
        assert outcome_ocr.strategy == "Text"
        assert "OCR" not in outcome_ocr.lookup_s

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

    def test_popup_evidence_masks_a_secret_the_popup_shows(self, keywords, run, tmp_path):
        code = Layer([Node("Rate Us", (50, 50), "android:id/alertTitle"), Node("Code tok_LEAK_4455zz", (60, 60))])
        session = keywords(Phone(app(), code), NOT_COVERED)
        session.flow_control.evaluate("${api_token}", "'tok_LEAK_4455zz'")
        with pytest.raises(OpticsError):
            session.action_keyword.press_element("Balance card")
        event, = run.drain()
        saved = (tmp_path / event["page_source"]).read_text(encoding="utf-8")
        assert "tok_LEAK_4455zz" not in saved
        assert "****" in saved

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
WAITS = [
    pytest.param("assert_presence", lambda v: v.assert_presence("Balance card", "60"), id="assert_presence"),
    pytest.param("validate_element", lambda v: v.validate_element("Balance card", "60"), id="validate_element"),
]
SOFT_CHECKS = [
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


def promotion(offer="Try Gold for a month", then=None):
    """A popup the platform does not declare as one."""
    return Layer([Node(offer, (50, 50)), Node("Start trial", (60, 60)), Node("Maybe Later", MAYBE_LATER, closes=True)], then=then)


class PopupModel(ScriptedDecisionModel):
    """Answers with the option that ``label`` names, or with an id such as ``stop`` as it is; an exception is raised."""

    def __init__(self, label, reason="it closes the offer"):
        super().__init__()
        self.label, self.reason = label, reason

    def decide(self, situation, options):
        self.shown.append((situation, tuple(options)))
        if isinstance(self.label, Exception):
            raise self.label
        chosen = next((option.id for option in options if option.text == self.label), self.label)
        return Decision((chosen,), self.reason, "fake")


class ClosesDialogs(PopupModel):
    """Closes a popup that has a Close button, and sees none on any other screen."""

    def __init__(self):
        super().__init__("")

    def decide(self, situation, options):
        self.label = "tap Close" if any(option.text == "tap Close" for option in options) else "none"
        return super().decide(situation, options)


def rate_us_dialog():
    return Layer([Node("Rate Us", (50, 50)), Node("Close", MAYBE_LATER, closes=True)], dialog=True)


class TestAPopupNoRuleCovers:
    """The session's ``popup_handling`` model decides, with no rule and no self-heal."""

    @pytest.fixture
    def decided(self, tmp_path, fake_time, run):
        def build(phone, model, *rules, llm=None):
            return phone_keywords(phone, tmp_path, rules, llm=llm, popups=run, decisions={POPUP_HANDLING: model})
        return build

    def test_the_model_closes_it_and_the_step_goes_on(self, decided, run):
        phone, model = Phone(app(), promotion()), PopupModel("tap Maybe Later")
        named = test_context.element_names.set({"Balance card": "balance_card"})
        try:
            decided(phone, model).action_keyword.press_element("Balance card")
        finally:
            test_context.element_names.reset(named)

        assert phone.taps == [MAYBE_LATER, CARD]
        assert seen(run.drain(), "rule", "verdict", "action", "popup_gone", "decided_by", "reason") == [
            (None, "handled", "tap Maybe Later", True, "fake", "it closes the offer")]
        [(situation, options)] = model.shown
        assert situation.context.splitlines()[0] == "STEP: press_element balance_card"
        assert [option.text for option in options[:-1]] == ["tap Try Gold for a month", "tap Start trial", "tap Maybe Later", "back"]

    def test_a_waiting_assertion_asks_only_after_its_wait(self, decided, fake_time):
        phone, model = Phone(app(), promotion()), PopupModel("tap Maybe Later")
        decided(phone, model).verifier.assert_presence("Balance card", "10")
        assert (phone.taps, len(model.shown)) == ([MAYBE_LATER], 1)
        assert fake_time.now >= 10

    def test_an_ios_alert_is_answered_through_the_driver(self, decided):
        phone = Phone(app(), platform="ios")
        phone.app, waiting = [], phone.app
        phone.alert = ("Allow notifications?", ["Allow", "Don't Allow"])

        class Answers(PopupModel):
            def decide(self, situation, options):
                phone.app = waiting
                return super().decide(situation, options)

        model = Answers("alert Don't Allow")
        decided(phone, model).action_keyword.press_element("Balance card")
        assert (phone.answered, phone.taps) == (["Don't Allow"], [CARD])
        assert [option.text for option in model.shown[0][1][:-1]] == ["alert Allow", "alert Don't Allow"]

    @pytest.mark.parametrize(("layer", "answer", "code", "asked_to_heal"), [
        pytest.param(promotion, "stop", Code.E0206, False, id="nothing closes it safely"),
        pytest.param(promotion, "none", Code.E0201, True, id="no popup"),
        pytest.param(rate_us, "none", Code.E0201, True, id="a dialog that belongs to the test"),
        pytest.param(promotion, RuntimeError("503"), Code.E0201, True, id="no decision"),
        pytest.param(rate_us, RuntimeError("503"), Code.E0206, False, id="no decision about a declared dialog"),
        pytest.param(promotion, "tap Start trial", Code.E0408, False, id="the tap changes nothing"),
    ])
    def test_the_step_fails_with_what_was_decided(self, decided, layer, answer, code, asked_to_heal):
        phone, llm = Phone(app(), layer()), ScriptedModel({"action": "give_up", "reason": "it is not here"})
        action = decided(phone, PopupModel(answer, "both buttons start a trial"), llm=llm).action_keyword
        with pytest.raises(OpticsError) as caught:
            action.press_element("Balance card")
        assert caught.value.code == code
        assert CARD not in phone.taps
        assert bool(llm.prompts) is asked_to_heal
        if answer == "stop":
            assert "both buttons start a trial" in caught.value.message

    def test_a_popup_that_keeps_coming_back_ends_the_step(self, decided):
        phone = Phone(app(), promotion("Gold", then=promotion("Silver", then=promotion("Bronze"))))
        action = decided(phone, PopupModel("tap Maybe Later")).action_keyword
        with pytest.raises(OpticsError) as caught:
            action.press_element("Balance card")
        assert (caught.value.code, phone.taps) == (Code.E0407, [MAYBE_LATER, MAYBE_LATER])

    def test_a_model_that_taps_its_way_through_the_app_is_stopped_in_the_same_step(self, decided):
        class Wanders(PopupModel):
            def decide(self, situation, options):
                self.label = f"tap Page {len(self.shown) + 1}"
                return super().decide(situation, options)

        spots, page = [(100, 100 * n) for n in range(1, 6)], None
        for n, spot in reversed(list(enumerate(spots, 1))):
            page = Layer([Node(f"Page {n}", spot, closes=True)], then=page)
        phone = Phone([], page)
        action = decided(phone, Wanders("")).action_keyword
        with pytest.raises(OpticsError) as caught:
            action.press_element("Balance card")
        assert (caught.value.code, phone.taps) == (Code.E0407, spots[:2])

    @pytest.mark.parametrize(("dialogs", "questions", "taps"), [
        pytest.param([], 1, [], id="once"),
        pytest.param([rate_us_dialog()], 2, [MAYBE_LATER], id="again about a dialog that comes up"),
    ])
    def test_a_wait_for_an_element_to_go_asks(self, tmp_path, fake_time, dialogs, questions, taps):
        phone, model = Phone([Node("Loading", CARD), Node("0%", SAVINGS)]), ClosesDialogs()
        original = phone.find

        def progresses(text, index=0):
            phone.app[1] = Node(f"{len(phone.lookups)}%", SAVINGS)
            if model.shown and dialogs:
                phone.layers.append(dialogs.pop())
            return original(text, index)

        phone.find = progresses
        keywords = phone_keywords(phone, tmp_path, modules={"check": [("Is Element", ["${busy}", "invisible", "3"])]},
                                  decisions={POPUP_HANDLING: model})
        for locator in ("Spinner", "Loading"):
            keywords.flow_control.session.elements.add_element("busy", locator)
        with pytest.raises(OpticsError) as caught:
            keywords.flow_control.execute_module("check")
        assert "visible but expected invisible" in caught.value.message
        assert (len(model.shown), phone.taps) == (questions, taps)

    def test_the_tap_goes_to_the_dialogs_own_control(self, decided):
        close = Node("Close", MAYBE_LATER, closes=True)
        phone = Phone([Node("Close", SAVINGS), *app()], Layer([Node("Rate Us", (50, 50)), close], dialog=True))
        decided(phone, PopupModel("tap Close")).action_keyword.press_element("Balance card")
        assert phone.taps == [MAYBE_LATER, CARD]

    @pytest.mark.parametrize(("page", "popup", "label"), [
        pytest.param([], promotion, "tap Maybe Later", id="a popup"),
        pytest.param([Node("Close", SAVINGS)], lambda: Layer([Node("Rate Us", (50, 50)), Node("Close", MAYBE_LATER)], dialog=True),
                     "tap Close", id="a dialog over a page with the same control"),
    ])
    def test_a_popup_that_closes_while_the_model_decides_is_not_tapped(self, decided, run, page, popup, label):
        phone = Phone([*page, *app()], popup())

        class Slow(PopupModel):
            def decide(self, situation, options):
                phone.layers.clear()
                return super().decide(situation, options)

        decided(phone, Slow(label)).action_keyword.press_element("Balance card")
        assert phone.taps == [CARD]
        assert seen(run.drain(), "verdict", "action") == [("handled", "nothing: the popup went away by itself")]

    @pytest.mark.parametrize("answer", ["tap Maybe Later", "none", "stop", RuntimeError("503")], ids=str)
    def test_a_sensitive_rule_that_matches_only_once_the_model_has_decided_still_holds(self, decided, run, answer):
        phone, llm = Phone(app(), promotion()), ScriptedModel({"action": "give_up", "reason": "it is not here"})

        class Slow(PopupModel):
            def decide(self, situation, options):
                phone.layers[0].nodes.append(Node("Confirm with your PIN", (50, 90)))
                return super().decide(situation, options)

        pin = rule("PIN", detect={"text_contains": ["your PIN"]}, sensitive=True)
        action = decided(phone, Slow(answer), pin, llm=llm).action_keyword
        with pytest.raises(OpticsError) as caught:
            action.press_element("Balance card")
        assert (caught.value.code, phone.taps, llm.prompts, run.stop is not None) == (Code.E0408, [], [], True)

    @pytest.mark.parametrize(("title", "taps"), [
        pytest.param("Delete your account?", [SAVINGS, CARD], id="another dialog"),
        pytest.param("Offer ends in 4 s", [MAYBE_LATER, CARD], id="the same one, counting down"),
    ])
    def test_a_choice_is_not_carried_over_to_a_dialog_the_model_did_not_see(self, decided, title, taps):
        def dialog(name):
            return Layer([Node(name, (50, 50)), Node("OK", MAYBE_LATER, closes=True), Node("Cancel", SAVINGS, closes=True)], dialog=True)

        phone = Phone(app(), dialog("Offer ends in 5 s"))

        class Slow(PopupModel):
            def decide(self, situation, options):
                self.label = "tap OK" if not self.shown else "tap Cancel"
                phone.layers[:] = [dialog(title)]
                return super().decide(situation, options)

        decided(phone, Slow("")).action_keyword.press_element("Balance card")
        assert phone.taps == taps

    def test_a_dialog_that_comes_up_while_the_model_sees_no_popup_is_another_question(self, decided):
        phone = Phone(app(), Layer([Node("Loading", SAVINGS)]))

        class Slow(ClosesDialogs):
            def decide(self, situation, options):
                phone.layers[:] = [rate_us_dialog()]
                return super().decide(situation, options)

        decided(phone, Slow()).action_keyword.press_element("Balance card")
        assert phone.taps == [MAYBE_LATER, CARD]

    def test_a_dialog_that_comes_up_while_the_model_fails_to_answer_stops_the_step(self, decided):
        phone, llm = Phone(app(), promotion()), ScriptedModel({"action": "give_up", "reason": "it is not here"})

        class Down(PopupModel):
            def decide(self, situation, options):
                phone.layers.append(Layer([Node("Rate Us", (50, 50))], dialog=True))
                return super().decide(situation, options)

        action = decided(phone, Down(RuntimeError("503")), llm=llm).action_keyword
        with pytest.raises(OpticsError) as caught:
            action.press_element("Balance card")
        assert (caught.value.code, phone.taps, llm.prompts) == (Code.E0206, [], [])

    def test_what_a_rule_does_leaves_the_model_its_own_two_actions(self, decided):
        phone = Phone(app(), Layer(rate_us().nodes, then=promotion("Gold", then=promotion("Silver"))))
        decided(phone, PopupModel("tap Maybe Later"), rule(POPUP_HANDLING)).action_keyword.press_element("Balance card")
        assert phone.taps == [MAYBE_LATER, MAYBE_LATER, MAYBE_LATER, CARD]

    def test_a_crowded_screen_still_offers_the_back_key(self, decided):
        phone = Phone(app(), Layer([Node(f"Offer {n}", (50, 50)) for n in range(80)]))
        model = PopupModel("none")
        action = decided(phone, model).action_keyword
        with pytest.raises(OpticsError):
            action.press_element("Balance card")
        [(_, options)] = model.shown
        assert "back" in [option.text for option in options]
        assert len(options) == 61

    def test_a_dialog_that_stays_is_not_gone_because_the_page_behind_it_changed(self, decided, run):
        phone = Phone([Node("0:01", SAVINGS), *app()], Layer([Node("Rate Us", (50, 50)), Node("Close", MAYBE_LATER)], dialog=True))

        def ticks(x, y):
            phone.taps.append((x, y))
            phone.app[0] = Node("0:02", SAVINGS)

        phone.tap = ticks
        action = decided(phone, PopupModel("tap Close")).action_keyword
        with pytest.raises(OpticsError) as caught:
            action.press_element("Balance card")
        assert (caught.value.code, phone.taps) == (Code.E0408, [MAYBE_LATER])
        assert seen(run.drain(), "popup_gone") == [(False,)]

    def test_a_rules_module_does_not_end_the_decisions_of_the_step_it_runs_in(self, tmp_path, run, fake_time):
        phone = Phone(app(), rate_us())

        class ThenAnOffer(PopupModel):
            def decide(self, situation, options):
                if "Try Gold" in situation.context:
                    self.label = "tap Maybe Later"
                else:
                    phone.layers.append(promotion())
                return super().decide(situation, options)

        close = rule(action={"type": "module", "target": "Close Rate Us"})
        keywords = phone_keywords(phone, tmp_path, (close,), {"Close Rate Us": [
            ("Press Element", ["Maybe Later"]), ("Is Element", ["Rate Us", "invisible", "0"]),
        ]}, popups=run, decisions={POPUP_HANDLING: ThenAnOffer("none")})
        keywords.action_keyword.press_element("Balance card")
        assert phone.taps == [MAYBE_LATER, MAYBE_LATER, CARD]

    def test_a_rule_that_matches_leaves_nothing_to_decide(self, decided, run):
        phone, model = Phone(app(), rate_us()), PopupModel("tap Maybe Later")
        action = decided(phone, model, rule(sensitive=True)).action_keyword
        with pytest.raises(OpticsError) as caught:
            action.press_element("Balance card")
        assert (caught.value.code, phone.taps, model.shown) == (Code.E0408, [], [])


class TestDragElement:
    def test_a_popup_that_hides_the_target(self, keywords, run, model):
        phone = Phone([*app(), Node("Savings", SAVINGS)], rate_us())
        keywords(phone, rule()).action_keyword.drag_element("Balance card", "Savings")
        assert (phone.taps, phone.drags, model.prompts) == ([MAYBE_LATER], [(CARD, SAVINGS)], [])
        assert seen(run.drain(), "check", "verdict", "keyword", "element") == [
            ("on_failure", "handled", "drag_element", "Balance card")]
