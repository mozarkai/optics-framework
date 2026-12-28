"""Verifier on a fake phone: the real strategies over a fake driver, element source and OCR engine."""
import pytest

from optics_framework.common import test_context
from optics_framework.common.error import Code, OpticsError
from tests.units.fakes import Node, Phone, phone_keywords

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


class TestLocatorsOfSeveralTypes:
    """Under ``any`` every locator is looked for in each round. Text used to be looked for until the timeout before
    an XPath was tried at all, so an element listed as its XPath and a wrong text took the whole timeout to find."""

    FIELD = "//android.widget.EditText"

    @pytest.mark.parametrize("check", ["assert_presence", "assert_visibility", "validate_screen"])
    @pytest.mark.parametrize("elements", [
        pytest.param(f"{FIELD}|Account number box", id="the XPath first"),
        pytest.param(f"Account number box|{FIELD}", id="the wrong text first"),
    ])
    def test_a_wrong_text_does_not_hold_up_an_xpath_on_the_screen(self, verifier, fake_time, check, elements):
        assert getattr(verifier(Node(self.FIELD, SUBMIT)), check)(elements, "30") is True
        assert fake_time.slept == []

    @pytest.mark.parametrize("shown", [
        pytest.param(FIELD, id="the XPath"),
        pytest.param("Pay", id="the text"),
    ])
    def test_the_step_ends_as_soon_as_any_locator_appears(self, tmp_path, fake_time, shown):
        phone = Phone([])
        sleep = fake_time.sleep

        def appear(seconds):
            sleep(seconds)
            if fake_time.now >= 3 and not phone.app:
                phone.app.append(Node(shown, SUBMIT))

        fake_time.sleep = appear
        assert phone_keywords(phone, tmp_path).verifier.assert_presence(f"Pay|{self.FIELD}", "30") is True
        assert 3 <= fake_time.now < 4

    def test_none_shown_waits_one_timeout_and_names_the_first_type(self, verifier, fake_time):
        expect_failure(lambda: verifier().assert_presence(f"{self.FIELD}|Pay", "5"), Code.E0201, "'Pay' is not on the screen.")
        assert 5 <= fake_time.now < 6

    @pytest.mark.parametrize("locators", [
        pytest.param([FIELD, "Pay"], id="of two types"),
        pytest.param(["Pay", "Pay now"], id="of one type"),
    ])
    def test_a_named_elements_miss_names_every_locator(self, verifier, fake_time, locators):
        named = test_context.element_names.set(dict.fromkeys(locators, "pay_button"))
        try:
            expect_failure(lambda: verifier().assert_presence("|".join(locators), "1"), Code.E0201,
                           f"pay_button is not on the screen. Looked for '{locators[0]}' and '{locators[1]}'.")
        finally:
            test_context.element_names.reset(named)

    @pytest.mark.parametrize("elements", ["Login|id:", "id:|Login"])
    def test_an_id_locator_without_an_id_does_not_stop_the_look_for_the_rest(self, verifier, fake_time, elements):
        assert verifier(Node("Login", SUBMIT)).assert_presence(elements, "1") is True
        expect_failure(lambda: verifier().assert_presence(elements, "1"), Code.E0205, "'id:' names no id; write it as id:<id>.")

    def test_an_unreadable_image_does_not_stop_the_look_for_the_text(self, verifier, fake_time):
        assert verifier(Node("Login", SUBMIT)).assert_presence("missing.png|Login", "1") is True

    def test_a_missing_ocr_engine_is_the_reason_when_the_rest_missed(self, verifier, fake_time):
        keywords = verifier()
        with pytest.raises(OpticsError) as failure:
            keywords.assert_presence("Pay|text_only:Total", "1")
        assert "No text detection (OCR) engine is configured" in failure.value.summary

    def test_a_zero_timeout_still_looks_for_every_type(self, verifier):
        assert verifier(Node(self.FIELD, SUBMIT)).assert_presence(f"Pay|{self.FIELD}", "0") is True

    def test_an_ended_session_fails_the_step_at_once(self, tmp_path, fake_time):
        phone = Phone([])
        phone.gone = True
        verifier = phone_keywords(phone, tmp_path).verifier
        with pytest.raises(OpticsError) as failure:
            verifier.assert_presence(f"Pay|{self.FIELD}", "30")
        assert failure.value.code == Code.E0106
        assert fake_time.slept == []

    def test_a_blind_camera_does_not_end_the_wait_for_a_text(self, tmp_path, fake_time):
        phone = Phone([])
        verifier = phone_keywords(phone, tmp_path, images=True).verifier
        sleep = fake_time.sleep

        def blind():
            raise OpticsError(Code.E0305, "the camera does not see the screen")

        def appear(seconds):
            sleep(seconds)
            phone.app = [Node("Pay", SUBMIT)]

        verifier.strategy_manager.capture_screenshot = blind
        with pytest.raises(OpticsError) as failure:
            verifier.assert_presence("Pay|logo.png", "2")
        assert failure.value.code == Code.E0305
        fake_time.sleep = appear
        assert verifier.assert_presence("Pay|logo.png", "30") is True

    def test_a_text_only_locator_needs_ocr_for_itself_alone(self, verifier, fake_time):
        assert verifier(Node("Pay", SUBMIT)).assert_presence("text_only:Total|Pay", "5") is True
        assert fake_time.slept == []

    def test_an_element_in_the_page_but_not_visible(self, verifier):
        phone = verifier(Node("Submit", SUBMIT, hidden=True))
        assert phone.assert_presence("Submit|//gone", "0") is True
        expect_failure(lambda: phone.assert_visibility("Submit|//gone", "0"), Code.E0201, "'Submit' is not on the screen.")

    def test_a_type_nothing_can_look_for_does_not_stop_the_others(self, verifier):
        assert verifier(Node("Submit", SUBMIT)).assert_presence("button.png|Submit", "0") is True

    def test_all_still_needs_every_type(self, verifier):
        expect_failure(lambda: verifier(Node("Pay", SUBMIT)).assert_presence(f"Pay|{self.FIELD}", "0", rule="all"),
                       Code.E0201, f"'{self.FIELD}' is not on the screen.")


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
