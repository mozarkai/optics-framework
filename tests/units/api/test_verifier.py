"""Verifier on a fake phone: the real strategies over a fake driver, element source and OCR engine."""
import asyncio
from types import SimpleNamespace

import pytest

from optics_framework.common import fallback, test_context, utils
from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.events import get_event_manager_registry
from optics_framework.common.execution import ExecutionEngine
from optics_framework.common.expose_api import _execute_keyword_with_fallback
from optics_framework.common.models import ApiData, ElementData, ModuleData
from optics_framework.api.verifier import timeout_seconds
from optics_framework.common.popup_guard import PopupRun
from optics_framework.optics import Optics
from tests.units.fakes import Layer, Node, Phone, PhoneBuilder, phone_keywords
from tests.units.popup_helpers import rule

SUBMIT = (10, 20)


@pytest.fixture
def verifier(tmp_path):
    def build(*nodes, ocr=False, images=False):
        return phone_keywords(Phone(nodes), tmp_path, ocr=ocr, images=images).verifier
    return build


def expect_failure(check, code, message):
    with pytest.raises(OpticsError) as failure:
        check()
    assert (failure.value.code, failure.value.message) == (code, message)


class TestTimeoutParameter:
    @pytest.mark.parametrize("timeout", [
        "2.5", "abc", "-1", "86401", "2.0000000000000001", "86400.000000000001", "1e999999999", "sNaN", 2.5, float("inf"), float("nan"), pytest.param(10**5000, id="a huge integer"),
    ])
    @pytest.mark.parametrize("check", ["assert_presence", "assert_visibility", "validate_element", "validate_screen"])
    def test_a_timeout_that_is_not_whole_seconds_is_refused(self, verifier, check, timeout):
        keyword = getattr(verifier(Node("Login", SUBMIT)), check)
        with pytest.raises(OpticsError) as refusal:
            keyword("Login", timeout)
        assert refusal.value.code == Code.E0403
        assert "'timeout" in refusal.value.message

    @pytest.mark.parametrize("value", [2, 2.0, "2", "2.0", " 2 "])
    def test_a_whole_number_of_seconds_is_accepted_in_any_form(self, value):
        assert timeout_seconds(value) == 2

    @pytest.mark.parametrize("state", ["visible", "invisible", "enabled", "disabled", "checked", "unchecked"])
    @pytest.mark.parametrize("timeout", ["2.5", "soon"])
    def test_is_element_refuses_a_timeout_that_is_not_whole_seconds(self, verifier, state, timeout):
        is_element = verifier(Node("Login", SUBMIT)).is_element
        with pytest.raises(OpticsError) as refusal:
            is_element("Login", state, timeout)
        assert refusal.value.code == Code.E0403


class TestAssertVisibility:
    def test_an_element_not_shown(self, verifier):
        expect_failure(lambda: verifier().assert_visibility("Option 47", "0"), Code.E0201, "'Option 47' is not on the screen.")

    @pytest.mark.parametrize("check", ["assert_visibility", "assert_presence"])
    @pytest.mark.parametrize("fail", [False, "false", " FALSE "])
    def test_an_element_not_shown_with_fail_off_returns_false(self, verifier, check, fail):
        assert getattr(verifier(), check)("Option 47", "0", fail=fail) is False

    @pytest.mark.parametrize("check", ["Assert Visibility", "Assert Presence"])
    @pytest.mark.parametrize(("locators", "found"), [(["Sign in", "Login"], True), (["Sign in", "Log on"], False)])
    def test_fail_off_tries_every_locator_of_an_element(self, tmp_path, check, locators, found):
        keywords = phone_keywords(Phone([Node("Login", SUBMIT)]), tmp_path,
                                  modules={"check": [(check, ["${login}", "timeout_str=0", "fail=false"])]})
        for locator in locators:
            keywords.flow_control.session.elements.add_element("login", locator)
        assert keywords.flow_control.execute_module("check") == [found]

    @pytest.mark.parametrize("check", ["assert_visibility", "assert_presence"])
    @pytest.mark.parametrize("elements", ["Option 47|button.png", "Submit|missing.png"])
    def test_any_of_two_kinds_passes_on_the_kind_shown(self, verifier, check, elements):
        shown = verifier(Node("Submit", SUBMIT), Node("", (50, 60), image="button.png"), images=True)
        assert getattr(shown, check)(elements, "0") is True


class TestAssertPresence:
    @pytest.mark.parametrize("locator", [
        pytest.param('//*[@text="Tom | Jerry"]', id="in double quotes"),
        pytest.param("//*[@text='Tom | Jerry']", id="in single quotes"),
        pytest.param("//*[contains(@text, '|')]", id="in a function call"),
        pytest.param("//a[@id='x' or (@name='|')]", id="in a nested predicate"),
        pytest.param("(//a|//b)[1]", id="a union in parentheses"),
    ])
    def test_a_pipe_inside_a_locator_stays_in_it(self, verifier, locator):
        assert verifier(Node(locator, SUBMIT)).assert_presence(locator, "0") is True

    @pytest.mark.parametrize("first", [
        pytest.param("Missing", id="after text"),
        pytest.param("Don't stop", id="after text with an apostrophe"),
        pytest.param("Price [USD", id="after text with a bracket"),
        pytest.param("css=#item\\[", id="after a CSS escape"),
    ])
    def test_a_pipe_between_locators_separates_them(self, verifier, first):
        assert verifier(Node("Submit", SUBMIT)).assert_presence(f"{first}|Submit", "0") is True


class TestClassLocators:
    """A native class name (`android.` or `xcui`) is a locator of its own type: the source looks it up by class,
    and OCR never reads it as text. Asserting one used to drop it before any lookup, so the step passed unchecked,
    and under ``all`` a suite was told every element was there while the class was never looked for."""

    BUTTON = "android.widget.Button"

    @pytest.mark.parametrize("locator", [
        pytest.param(BUTTON, id="an Android class"),
        pytest.param("XCUIElementTypeButton", id="an iOS class"),
    ])
    @pytest.mark.parametrize("check", ["assert_presence", "assert_visibility"])
    def test_a_class_that_is_not_on_the_screen_fails(self, verifier, check, locator):
        expect_failure(lambda: getattr(verifier(), check)(locator, "0"),
                       Code.E0201, f"'{locator}' is not on the screen.")

    def test_a_class_that_is_not_on_the_screen_fails_a_validation(self, verifier):
        expect_failure(lambda: verifier().validate_element(self.BUTTON, "0"),
                       Code.E0201, f"'{self.BUTTON}' is not on the screen.")

    @pytest.mark.parametrize("check", ["assert_presence", "assert_visibility"])
    def test_a_class_on_the_screen_passes(self, verifier, check):
        assert getattr(verifier(Node("Pay", SUBMIT, kind=self.BUTTON)), check)(self.BUTTON, "0") is True

    def test_a_class_on_the_screen_validates(self, verifier):
        assert verifier(Node("Pay", SUBMIT, kind=self.BUTTON)).validate_element(self.BUTTON, "0") is None

    def test_the_rule_waits_for_a_class_as_it_waits_for_text(self, verifier):
        expect_failure(lambda: verifier(Node("Submit", SUBMIT)).assert_presence(f"Submit|{self.BUTTON}", "0", rule="all"),
                       Code.E0201, f"'{self.BUTTON}' is not on the screen.")

    def test_the_source_looks_a_class_up(self, tmp_path):
        phone = Phone([Node("Pay", SUBMIT, kind=self.BUTTON)])
        assert phone_keywords(phone, tmp_path).verifier.assert_presence(self.BUTTON, "0") is True
        assert phone.lookups == [self.BUTTON]

    def test_ocr_does_not_read_a_class_locator_as_text(self, tmp_path):
        # The screen reads as the class name, but only OCR can see it. A class locator is a class lookup, so it
        # finds nothing; reading the screen for "android.widget.Button" would report a button that is not there.
        phone = Phone([Node(self.BUTTON, SUBMIT, ocr=True)])
        expect_failure(lambda: phone_keywords(phone, tmp_path, ocr=True).verifier.assert_presence(self.BUTTON, "0"),
                       Code.E0201, f"'{self.BUTTON}' is not on the screen.")

    def test_a_source_that_cannot_look_a_class_up_says_so(self, tmp_path):
        # A camera has no class lookup, so the step must say it cannot look, not pass as if it had.
        phone = Phone([Node("Pay", SUBMIT, kind=self.BUTTON)])
        expect_failure(lambda: phone_keywords(phone, tmp_path, camera=True).verifier.assert_presence(self.BUTTON, "0"),
                       Code.E0201, f"No configured element source can look for '{self.BUTTON}'")


class TestIsElement:
    @pytest.mark.parametrize("node", [
        pytest.param(Node("Submit", SUBMIT), id="an element"),
        pytest.param(Node("Submit", SUBMIT, web=True), id="a web element"),
    ])
    @pytest.mark.parametrize(("enabled", "state", "message"), [
        pytest.param(True, "enabled", None, id="enabled"),
        pytest.param(False, "disabled", None, id="disabled"),
        pytest.param(False, "enabled", "Element 'Submit' is disabled but expected enabled.", id="disabled, expected enabled"),
        pytest.param(True, "disabled", "Element 'Submit' is enabled but expected disabled.", id="enabled, expected disabled"),
    ])
    def test_state(self, verifier, node, enabled, state, message):
        node.enabled = enabled
        check = verifier(node)
        if message is None:
            check.is_element("Submit", state, 0)
        else:
            expect_failure(lambda: check.is_element("Submit", state, 0), Code.E0401, message)

    def test_an_element_not_shown(self, verifier):
        expect_failure(lambda: verifier().is_element("Submit", "enabled", 0), Code.E0201, "'Submit' is not on the screen.")

    def test_an_element_only_ocr_reads(self, verifier):
        expect_failure(lambda: verifier(Node("Submit", SUBMIT, ocr=True), ocr=True).is_element("Submit", "enabled", 0), Code.E0401,
              "Cannot check the enabled state of 'Submit': it was found only by OCR or image.")

    @pytest.mark.parametrize(("locators", "passes"), [(["Sign in", "Login"], True), (["Sign in", "Log on"], False)])
    def test_visible_tries_every_locator_of_an_element(self, tmp_path, locators, passes):
        keywords = phone_keywords(Phone([Node("Login", SUBMIT)]), tmp_path,
                                  modules={"check": [("Is Element", ["${login}", "visible", "0"])]})
        for locator in locators:
            keywords.flow_control.session.elements.add_element("login", locator)
        if passes:
            assert keywords.flow_control.execute_module("check") == [None]
        else:
            expect_failure(lambda: keywords.flow_control.execute_module("check"),
                           Code.E0401, f"check › Is Element: Element '{locators[-1]}' is not visible.")

    @pytest.mark.parametrize(("locators", "visible_locator"), [
        (["Sign in", "Login"], "Login"),
        (["Login", "Sign in"], "Login"),
        (["Sign in", "Log on"], None),
    ])
    def test_invisible_checks_every_locator_of_an_element(self, tmp_path, locators, visible_locator):
        keywords = phone_keywords(Phone([Node("Login", SUBMIT)]), tmp_path,
                                  modules={"check": [("Is Element", ["${login}", "invisible", "0"])]})
        for locator in locators:
            keywords.flow_control.session.elements.add_element("login", locator)
        if visible_locator is None:
            assert keywords.flow_control.execute_module("check") == [None]
        else:
            expect_failure(lambda: keywords.flow_control.execute_module("check"),
                           Code.E0401, f"check › Is Element: Element '{visible_locator}' is visible but expected invisible.")

    def test_invisible_waits_for_a_later_locator_to_disappear(self, tmp_path, fake_time):
        phone = Phone([Node("Login", SUBMIT)])
        keywords = phone_keywords(phone, tmp_path,
                                  modules={"check": [("Is Element", ["${login}", "invisible", "2"])]})
        for locator in ("Sign in", "Login"):
            keywords.flow_control.session.elements.add_element("login", locator)
        calls = 0
        original = phone.find

        def vanish_on_second_check(text, index=0):
            nonlocal calls
            if text == "Login":
                calls += 1
                if calls >= 2:
                    phone.app.clear()
            return original(text, index)

        phone.find = vanish_on_second_check
        assert keywords.flow_control.execute_module("check") == [None]
        assert calls == 2

    @pytest.mark.parametrize("visible_21st", [True, False])
    def test_invisible_checks_past_max_attempts_locators(self, tmp_path, visible_21st):
        nodes = [Node("Target", SUBMIT)] if visible_21st else []
        keywords = phone_keywords(Phone(nodes), tmp_path,
                                  modules={"check": [("Is Element", ["${login}", "invisible", "0"])]})
        for i in range(fallback.MAX_ATTEMPTS):
            keywords.flow_control.session.elements.add_element("login", f"Miss {i}")
        keywords.flow_control.session.elements.add_element("login", "Target")
        if visible_21st:
            expect_failure(lambda: keywords.flow_control.execute_module("check"),
                           Code.E0401, "check › Is Element: Element 'Target' is visible but expected invisible.")
        else:
            assert keywords.flow_control.execute_module("check") == [None]

    def test_invisible_fails_when_earlier_locator_reappears_mid_wait(self, tmp_path, fake_time):
        phone = Phone([Node("Login", SUBMIT)])
        keywords = phone_keywords(phone, tmp_path,
                                  modules={"check": [("Is Element", ["${login}", "invisible", "1"])]})
        for locator in ("Sign in", "Login"):
            keywords.flow_control.session.elements.add_element("login", locator)
        swapped = False
        original = phone.find

        def swap_to_first(text, index=0):
            nonlocal swapped
            if not swapped and text == "Login":
                swapped = True
                hit = original(text, index)
                phone.app[:] = [Node("Sign in", SUBMIT)]
                return hit
            return original(text, index)

        phone.find = swap_to_first
        expect_failure(lambda: keywords.flow_control.execute_module("check"),
                       Code.E0401, "check › Is Element: Element 'Sign in' is visible but expected invisible.")

    def test_invisible_recurring_popup_hits_max_per_step_e0407(self, tmp_path):
        popups = PopupRun(id="run1")
        token = test_context.popup_run.set(popups)
        try:
            def rate_us_layer():
                return Layer([Node("Rate Us", (50, 50), "android:id/alertTitle"), Node("Maybe Later", (10, 20), closes=True)], hides=True)

            phone = Phone([], rate_us_layer())
            original = phone.find

            def popup_returns_on_second_locator(text, index=0):
                if text == "Login" and not phone.layers:
                    phone.layers.append(rate_us_layer())
                return original(text, index)

            phone.find = popup_returns_on_second_locator
            keywords = phone_keywords(phone, tmp_path, rules=(rule(max_per_step=1),),
                                      modules={"check": [("Is Element", ["${login}", "invisible", "0"])]})
            for locator in ("Sign in", "Login"):
                keywords.flow_control.session.elements.add_element("login", locator)
            with pytest.raises(OpticsError) as failure:
                keywords.flow_control.execute_module("check")
            assert (failure.value.__cause__.code, failure.value.message) == (
                Code.E0407, "check › Is Element: Popup 'Rate Us' came back too often (step 1/1, run 1/5)")
        finally:
            test_context.popup_run.reset(token)

    def test_invisible_unknown_popup_does_not_rescan_all_locators(self, tmp_path):
        popups = PopupRun(id="run1")
        token = test_context.popup_run.set(popups)
        try:
            phone = Phone([], Layer([Node("Rate Us", (50, 50), "android:id/alertTitle"), Node("Maybe Later", (10, 20), closes=True)], hides=True))
            keywords = phone_keywords(phone, tmp_path, rules=(rule("Other", detect={"text_contains": ["unrelated"]}),),
                                      modules={"check": [("Is Element", ["${login}", "invisible", "0"])]})
            for locator in ("Sign in", "Login", "Submit"):
                keywords.flow_control.session.elements.add_element("login", locator)
            with pytest.raises(OpticsError) as failure:
                keywords.flow_control.execute_module("check")
            assert failure.value.__cause__.code == Code.E0206
            assert phone.lookups == ["Sign in"]
        finally:
            test_context.popup_run.reset(token)

    @pytest.mark.parametrize(("step_params", "locators", "expected_hit"), [
        pytest.param(["timeout=0", "${login}", "invisible"], ["Sign in", "Login"], "Login", id="named param before element"),
        pytest.param(["timeout=0", "element=${login}", "element_state=invisible"], ["Sign in", "Login"], "Login", id="named element param"),
        pytest.param(["timeout=0", "${login}", "invisible"], ["  ${env}_Missing  ", "  ${env}_Login  "], "prod_Login",
                     id="whitespace and inline var"),
        pytest.param(["timeout=0", "${login}", "invisible"], ["Missing", "  $${env}_Login  "], "${env}_Login",
                     id="escaped dollar var"),
    ])
    def test_invisible_binds_element_with_named_params_and_transformations(self, tmp_path, step_params, locators, expected_hit):
        keywords = phone_keywords(Phone([Node(expected_hit, SUBMIT)]), tmp_path,
                                  modules={"check": [("Is Element", step_params)]})
        keywords.flow_control.session.elements.add_element("env", "prod")
        for locator in locators:
            keywords.flow_control.session.elements.add_element("login", locator)
        expect_failure(lambda: keywords.flow_control.execute_module("check"),
                       Code.E0401, f"check › Is Element: Element '{expected_hit}' is visible but expected invisible.")

    @pytest.mark.parametrize(("locators", "node", "flags"), [
        pytest.param(["//button[@text='Sign in']", "//button[@text='Login']"], Node("//button[@text='Login']", SUBMIT), {}, id="xpath"),
        pytest.param(["id:sign_in", "id:login_btn"], Node(utils.resolve_locator("id:login_btn"), SUBMIT), {}, id="id"),
        pytest.param(["css=#sign-in", "css=#login-btn"], Node("css=#login-btn", SUBMIT), {}, id="css"),
        pytest.param(["sign_in.png", "login.png"], Node("", SUBMIT, image="login.png"), {"images": True}, id="image"),
        pytest.param(["Sign in", "Login"], Node("Login", SUBMIT, ocr=True), {"ocr": True}, id="ocr"),
    ])
    @pytest.mark.parametrize("state", ["visible", "invisible"])
    def test_visible_and_invisible_support_non_text_locators(self, tmp_path, locators, node, flags, state):
        keywords = phone_keywords(Phone([node]), tmp_path, **flags,
                                  modules={"check": [("Is Element", ["${login}", state, "0"])]})
        for locator in locators:
            keywords.flow_control.session.elements.add_element("login", locator)
        if state == "visible":
            assert keywords.flow_control.execute_module("check") == [None]
        else:
            expect_failure(lambda: keywords.flow_control.execute_module("check"),
                           Code.E0401, f"check › Is Element: Element '{locators[1]}' is visible but expected invisible.")

    def test_optics_sdk_and_run_async_paths(self, tmp_path):
        config = Config(execution_output_path=str(tmp_path), save_captures=False)
        phone = Phone([Node("Login", SUBMIT)])
        keywords = phone_keywords(phone, tmp_path)
        optics = Optics()
        optics.verifier = keywords.verifier

        assert optics.is_element(["Sign in", "Login"], "visible", "0") is None
        expect_failure(lambda: optics.is_element("Login", "visible", "2.5"), Code.E0403,
                       "'timeout' must be a whole number of seconds from 0 to 86400, got '2.5'")
        expect_failure(lambda: optics.is_element(timeout="0", element=["Sign in", "Login"], element_state="invisible"),
                       Code.E0401, "Element 'Login' is visible but expected invisible.")

        def call_nested(_combo):
            fallback.bind_alternatives("element", ["Sign in", "Login"])
            return optics.is_element("PopupButton", "invisible", "0")

        assert fallback.run([["Sign in", "Login"]], call_nested, "is_element") is None

        builder = PhoneBuilder(phone, config)
        session = SimpleNamespace(
            session_id="s1",
            optics=builder,
            driver=builder.get_driver(),
            modules=ModuleData(),
            elements=ElementData(),
            apis=ApiData(),
            config_handler=ConfigHandler(config),
            test_cases=None,
            templates=None,
            error_definitions=None,
        )

        async def exercise_api():
            session.keyword_lock = asyncio.Lock()
            engine = ExecutionEngine(SimpleNamespace(get_session=lambda _sid: session))
            try:
                for params in (
                    {"timeout": "0", "element": ["Sign in", "Login"], "element_state": "invisible"},
                    [["Sign in", "Login"], "invisible", "0"],
                ):
                    with pytest.raises(OpticsError) as failure:
                        await _execute_keyword_with_fallback(engine, "api_s1", "is_element", params, keywords.verifier.is_element)
                    assert (failure.value.code, failure.value.message) == (
                        Code.E0401, "Element 'Login' is visible but expected invisible."
                    )
            finally:
                get_event_manager_registry().remove_session("api_s1")

        session.session_id = "api_s1"
        asyncio.run(exercise_api())

    def test_invisible_ignores_other_parameter_fallback_pools(self, tmp_path):
        phone = Phone([Node("Submit", SUBMIT)])
        keywords = phone_keywords(phone, tmp_path,
                                  modules={"check": [("Is Element", ["Login", "invisible", "0", "${events}"])]})
        keywords.verifier.event_sdk = SimpleNamespace(capture_event=lambda name: None)
        for name in ("Login", "Submit"):
            keywords.flow_control.session.elements.add_element("events", name)
        assert keywords.flow_control.execute_module("check") == [None]
        assert "Submit" not in phone.lookups


class TestValidateScreen:
    @pytest.mark.parametrize("params", [["${login}", "0"], ["elements=${login}", "timeout=0"]])
    @pytest.mark.parametrize(("locators", "found"), [(["Sign in", "Login"], True), (["   ", "Login"], True), (["Sign in", "Log on"], False)])
    def test_tries_every_locator_of_an_element(self, tmp_path, params, locators, found):
        keywords = phone_keywords(Phone([Node("Login", SUBMIT)]), tmp_path,
                                  modules={"check": [("Validate Screen", params)]})
        for locator in locators:
            keywords.flow_control.session.elements.add_element("login", locator)
        assert keywords.flow_control.execute_module("check") == [found]

    def test_substitutes_own_vars_does_not_expand_named_param(self, tmp_path):
        keywords = phone_keywords(Phone([Node("Login", SUBMIT)]), tmp_path,
                                  modules={"hit": [("Validate Screen", ["Login", "0"])],
                                           "branch": [("Condition", ["True", "hit", "element=${missing}"])]})
        assert keywords.flow_control.execute_module("branch") == [[True]]

    def test_detect_and_press_tries_every_locator_of_an_element(self, tmp_path):
        phone = Phone([Node("Login", SUBMIT)])
        keywords = phone_keywords(phone, tmp_path,
                                  modules={"tap_login": [("Detect And Press", ["${login}", "0"])]})
        for locator in ("Sign in", "Login"):
            keywords.flow_control.session.elements.add_element("login", locator)
        keywords.flow_control.execute_module("tap_login")
        assert phone.taps == [SUBMIT]


class TestAssertText:
    @pytest.mark.parametrize("node", [
        pytest.param(Node("PIN", SUBMIT, value="4321"), id="an element"),
        pytest.param(Node("PIN", SUBMIT, value="4321", web=True), id="a web element"),
    ])
    @pytest.mark.parametrize("expected", [
        pytest.param("4321", id="text"),
        pytest.param("  4321 ", id="text with spaces around it"),
        pytest.param("@:4321", id="a secret"),
    ])
    def test_text_that_matches(self, verifier, node, expected):
        verifier(node).assert_text("PIN", expected, timeout="0")

    @pytest.mark.parametrize(("expected", "message"), [
        pytest.param("1234", "Element 'PIN' shows '4321' but expected '1234'.", id="text"),
        pytest.param("@:1234", "Element 'PIN' shows '****' but expected '****'.", id="a secret"),
    ])
    def test_text_that_does_not_match(self, verifier, expected, message):
        expect_failure(lambda: verifier(Node("PIN", SUBMIT, value="4321")).assert_text("PIN", expected, timeout="0"), Code.E0401, message)

    def test_text_only_ocr_reads(self, verifier):
        expect_failure(lambda: verifier(Node("DELHI", SUBMIT, ocr=True), ocr=True).assert_text("DELHI", "DELHI", timeout="0"),
              Code.E0401, "Cannot read the text of 'DELHI': it was found only by OCR or image.")

    def test_text_the_driver_cannot_read(self, verifier):
        expect_failure(lambda: verifier(Node("State", SUBMIT, readable=False)).assert_text("State", "DELHI", timeout="0"),
              Code.E0201, "'State' is not on the screen.")


class RegionPhone(Phone):
    """A phone whose element source refuses a region= locator it cannot read, as a terminal source does."""

    def find(self, text, index=0):
        if text.startswith("region="):
            raise OpticsError(Code.E0205, message=f"Invalid region '{text[7:]}'; expected region=r1,c1,r2,c2.")
        return super().find(text, index)


class TestALocatorTheSourceRefuses:
    @pytest.mark.parametrize("check", [
        pytest.param(lambda k: k.action_keyword.get_text("region=1,2,3"), id="get text"),
        pytest.param(lambda k: k.verifier.assert_presence("region=1,2,3", "0"), id="assert presence"),
        pytest.param(lambda k: k.verifier.is_element("region=1,2,3", "enabled", "0"), id="is element enabled"),
        pytest.param(lambda k: k.verifier.is_element("region=1,2,3", "invisible", "0"), id="is element invisible"),
    ])
    def test_fails_as_an_invalid_locator(self, tmp_path, check):
        keywords = phone_keywords(RegionPhone([Node("Submit", SUBMIT)]), tmp_path)
        expect_failure(lambda: check(keywords), Code.E0205, "Invalid region '1,2,3'; expected region=r1,c1,r2,c2.")

    @pytest.mark.parametrize(("step", "done"), [
        pytest.param(("Validate Screen", ["${login}", "0"]), lambda result, phone: result == [True], id="validate screen"),
        pytest.param(("Detect And Press", ["${login}", "0"]), lambda result, phone: phone.taps == [SUBMIT], id="detect and press"),
    ])
    def test_the_next_value_of_the_element_is_tried(self, tmp_path, step, done):
        phone = RegionPhone([Node("Login", SUBMIT)])
        keywords = phone_keywords(phone, tmp_path, modules={"check": [step]})
        for locator in ("region=1,2,3", "Login"):
            keywords.flow_control.session.elements.add_element("login", locator)
        assert done(keywords.flow_control.execute_module("check"), phone)
