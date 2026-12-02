"""Verifier on a fake phone: the real strategies over a fake driver, element source and OCR engine."""
import pytest

from optics_framework.common.error import Code, OpticsError
from tests.units.fakes import Node, Phone, PhoneSource, phone_keywords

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

    def test_a_hidden_element_is_invisible(self, verifier):
        check = verifier(Node("Loading", SUBMIT, hidden=True))
        check.is_element("Loading", "invisible", 0)
        expect_failure(lambda: check.is_element("Loading", "visible", 0), Code.E0401, "Element 'Loading' is not visible.")

    def test_a_shown_element_is_visible(self, verifier):
        check = verifier(Node("Loading", SUBMIT))
        check.is_element("Loading", "visible", 0)
        expect_failure(lambda: check.is_element("Loading", "invisible", 0), Code.E0401,
                       "Element 'Loading' is visible but expected invisible.")

    def test_each_locator_of_a_value_gets_the_check_its_sources_can_make(self, verifier, monkeypatch):
        check = verifier(Node("Loading", SUBMIT, hidden=True), Node("Spinner", (30, 40), hidden=True))
        # Only "Loading" has no source that tells shown from present, as native text under a web source.
        monkeypatch.setattr(check.strategy_manager, "can_tell_visible", lambda locators, kind: locators != ["Loading"])
        check.is_element("Missing|Loading", "visible", 0)
        expect_failure(lambda: check.is_element("Missing|Spinner", "visible", 0), Code.E0401,
                       "Element 'Missing|Spinner' is not visible.")
        expect_failure(lambda: check.is_element("Spinner|Loading", "invisible", 0), Code.E0401,
                       "Element 'Spinner|Loading' is visible but expected invisible.")

    def test_a_value_of_both_kinds_finds_its_presence_locator_without_waiting_out_the_other(
            self, verifier, monkeypatch, fake_time):
        check = verifier(Node("Loading", SUBMIT))
        monkeypatch.setattr(check.strategy_manager, "can_tell_visible", lambda locators, kind: locators != ["Loading"])
        check.is_element("Missing|Loading", "visible", 5)
        assert fake_time.now < 1

    def test_a_visibility_check_that_cannot_look_leaves_the_presence_check_to_decide(self, verifier, monkeypatch):
        check = verifier(Node("Loading", SUBMIT))
        monkeypatch.setattr(check.strategy_manager, "can_tell_visible", lambda locators, kind: locators != ["Loading"])

        def blind(*_args):
            raise OpticsError(Code.E0305, message="The camera does not see the screen.")
        monkeypatch.setattr(check.strategy_manager, "assert_visibility", blind)
        check.is_element("Spinner|Loading", "visible", 0)
        expect_failure(lambda: check.is_element("Spinner|Loading", "invisible", 0), Code.E0401,
                       "Element 'Spinner|Loading' is visible but expected invisible.")

    def test_a_source_that_cannot_tell_shown_from_present_reads_presence(self, verifier, monkeypatch):
        monkeypatch.delattr(PhoneSource, "assert_elements_visible")
        check = verifier(Node("Loading", SUBMIT, hidden=True))
        check.is_element("Loading", "visible", 0)
        expect_failure(lambda: check.is_element("Loading", "invisible", 0), Code.E0401,
                       "Element 'Loading' is visible but expected invisible.")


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
