"""A platform's own lookups (``predicate=``, ``classchain=``, ``uiautomator=``) through the Optics facade, on a fake Appium server."""
import pytest
from appium import webdriver as appium_webdriver
from selenium.common.exceptions import InvalidSelectorException

from optics_framework.api.action_keyword import ActionKeyword
from optics_framework.common import native_locators, utils
from optics_framework.common.elementsource_interface import ElementSourceInterface
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.strategies import StrategyManager
from optics_framework.optics import Optics
from tests.units.fake_appium import AppiumServer

ANDROID = {"platformName": "Android", "appium:automationName": "UiAutomator2", "appium:appPackage": "in.app"}
IOS = {"platformName": "iOS", "appium:automationName": "XCUITest", "appium:bundleId": "in.app"}
PAGE = (
    '<hierarchy>'
    '<b class="Button" name="Cancel" text="Cancel" bounds="[0,0][100,50]"/>'
    '<b class="Button" name="Pay" text="Pay" bounds="[0,60][100,110]"/>'
    '</hierarchy>'
)
PAY = "//*[@name='Pay']"


@pytest.fixture
def phone(monkeypatch):
    sessions = []

    def start(capabilities, native):
        server = AppiumServer(page=PAGE, native=native)
        monkeypatch.setattr(appium_webdriver, "Remote", server.remote)
        optics = Optics()
        optics.setup(config={
            "driver_sources": [{"appium": {"enabled": True, "url": "http://appium.test:4723", "capabilities": capabilities}}],
            "elements_sources": [{"appium_find_element": {"enabled": True}}],
        })
        optics.launch_app()
        sessions.append(optics)
        return optics, server

    yield start
    for optics in sessions:
        optics.quit()


@pytest.mark.parametrize(("capabilities", "by", "locator"), [
    pytest.param(ANDROID, "-android predicate string", "predicate=text == 'Pay'", id="android predicate"),
    pytest.param(ANDROID, "-android class chain", "classchain=**/Button[`text == 'Pay'`]", id="android class chain"),
    pytest.param(ANDROID, "-android uiautomator", 'uiautomator=new UiSelector().text("Pay")', id="android uiautomator"),
    pytest.param(IOS, "-ios predicate string", "predicate=label == 'Pay'", id="ios predicate"),
    pytest.param(IOS, "-ios class chain", "classchain=**/XCUIElementTypeButton[`label == 'Pay'`]", id="ios class chain"),
])
def test_a_platform_lookup_finds_what_the_device_answers(phone, capabilities, by, locator):
    optics, server = phone(capabilities, {(by, locator.split("=", 1)[1]): PAY})
    optics.press_element(locator)
    optics.assert_presence(locator, timeout="1")
    assert server.commands("click") == [("click", "[0,60][100,110]")]


@pytest.mark.parametrize(("step", "code", "says"), [
    pytest.param(lambda o: o.press_element('uiautomator=new UiSelector().text("Pay")'), Code.E0201,
                 "No element source in this session runs 'uiautomator=' lookups.", id="press, lookup the platform lacks"),
    pytest.param(lambda o: o.assert_presence('uiautomator=new UiSelector().text("Pay")', timeout="1"), Code.E0201,
                 "No configured element source can look for", id="assert, lookup the platform lacks"),
    pytest.param(lambda o: o.press_element("predicate="), Code.E0205,
                 "'predicate=' names no query; write it as predicate=<query>.", id="press, no query"),
    pytest.param(lambda o: o.assert_presence("classchain=", timeout="1"), Code.E0205,
                 "'classchain=' names no query; write it as classchain=<query>.", id="assert, no query"),
])
def test_a_lookup_that_cannot_run_fails_at_once_and_says_why(phone, step, code, says):
    optics, server = phone(IOS, {})
    with pytest.raises(OpticsError) as caught:
        step(optics)
    assert (caught.value.code, says in str(caught.value)) == (code, True)
    assert server.commands("click") == []


def test_one_element_holds_a_lookup_per_platform_and_skips_the_others_without_self_heal(phone, monkeypatch):
    optics, server = phone(IOS, {("-ios predicate string", "label == 'Pay'"): PAY})
    healed = []
    monkeypatch.setattr(ActionKeyword, "_ai_self_heal", lambda _self, element, *_: healed.append(element) or False)
    optics.press_element(['uiautomator=new UiSelector().text("Pay")', "predicate=label == 'Pay'"])
    assert (server.commands("click"), healed) == ([("click", "[0,60][100,110]")], [])


@pytest.mark.parametrize("step", [
    pytest.param(lambda o, locator: o.press_element(locator), id="press"),
    pytest.param(lambda o, locator: o.assert_presence(locator, timeout="30"), id="assert"),
    pytest.param(lambda o, locator: o.assert_text(locator, "Pay", timeout="30"), id="assert text"),
    pytest.param(lambda o, locator: o.scroll_until_element_appears(locator, "down", "30"), id="scroll until"),
])
def test_a_query_the_device_refuses_fails_at_once_with_the_devices_reason(phone, step):
    asked = []

    def refuse(by, query):
        asked.append(query)
        raise InvalidSelectorException("Message: Invalid predicate: Unable to parse the format string")

    optics, _ = phone(ANDROID, {("-android predicate string", "text === 'Pay'"): refuse})
    with pytest.raises(OpticsError) as caught:
        step(optics, "predicate=text === 'Pay'")
    assert (caught.value.code, len(asked)) == (Code.E0201, 1)
    assert "The device refused 'predicate=text === 'Pay'': Invalid predicate: Unable to parse the format string" in str(caught.value)


def test_a_refused_query_in_an_any_list_does_not_hide_the_others(phone):
    refused = InvalidSelectorException("Message: Invalid predicate")
    optics, _ = phone(ANDROID, {("-android predicate string", "text === 'Pay'"): refused,
                                ("-android predicate string", "text == 'Pay'"): PAY})
    assert optics.assert_presence("predicate=text === 'Pay'|predicate=text == 'Pay'", timeout="1", rule="any") is True


def test_a_predicates_or_stays_in_its_locator_in_an_assertion_list(phone):
    query = "text == 'Pay' || text == 'Paid'"
    optics, _ = phone(ANDROID, {("-android predicate string", query): PAY})
    assert optics.assert_presence(f"predicate={query}|Cancel", timeout="1", rule="all") is True


def test_an_index_picks_that_match_of_a_platform_lookup(phone):
    optics, server = phone(ANDROID, {("-android predicate string", "text == 'Pay' OR text == 'Cancel'"): "//b"})
    optics.press_element("predicate=text == 'Pay' OR text == 'Cancel'", index="1")
    assert server.commands("click") == [("click", "[0,60][100,110]")]


def test_a_source_offers_a_lookup_by_naming_it_and_gets_only_the_lookups_it_names(monkeypatch):
    monkeypatch.setattr(native_locators, "_names", set(native_locators.registered()) | {"predicate"})
    assert utils.determine_element_type("viewtag=pay") == "Text"

    class ViewTagSource(ElementSourceInterface):
        NATIVE_LOOKUPS = {"viewtag": "-android viewtag"}

        def __init__(self):
            self.asked = []

        def capture(self):
            raise NotImplementedError

        def locate(self, element, index=None):
            self.asked.append(element)
            return "node"

        def assert_elements(self, elements, timeout=30, rule="any"):
            raise NotImplementedError

        def get_interactive_elements(self, filter_config=None, compact=False):
            raise NotImplementedError

    source = ViewTagSource()
    strategies = StrategyManager(source, text_detection=None, image_detection=None)
    found = next(strategies.locate("viewtag=pay")).value
    undeclared = strategies.locate("predicate=label == 'OK'")
    with pytest.raises(OpticsError) as caught:
        next(undeclared)
    assert (found, source.asked, caught.value.code) == ("node", ["viewtag=pay"], Code.E0201)
    assert "No element source in this session runs 'predicate=' lookups." in str(caught.value)


@pytest.mark.parametrize("name", ["xpath", "css", "View Tag"])
def test_a_source_cannot_take_a_core_prefix_or_a_name_a_locator_cannot_hold(monkeypatch, name):
    monkeypatch.setattr(native_locators, "_names", set(native_locators.registered()))
    with pytest.raises(ValueError, match="cannot name a native lookup"):
        type("Clashing", (ElementSourceInterface,), {"NATIVE_LOOKUPS": {name: "-custom"}})
