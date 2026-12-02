"""AppiumFindElement finds elements through the Appium session's own lookups, on a fake Appium server."""
import pytest
from appium.webdriver.common.appiumby import AppiumBy
from selenium.common.exceptions import NoSuchElementException

from optics_framework.common import utils
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.strategies import NativeLocatorStrategy, StrategyManager
from optics_framework.engines.drivers.appium_locators import (
    ANDROID_UIAUTOMATOR_PREFIX,
    ANDROID_UIAUTOMATOR_TYPE,
    IOS_PREDICATE_PREFIX,
    IOS_PREDICATE_TYPE,
    register_appium_locators,
)
from optics_framework.engines.elementsources.appium_find_element import AppiumFindElement
from optics_framework.engines.elementsources.appium_page_source import AppiumPageSource
from tests.units.fake_appium import AppiumServer, appium_driver

register_appium_locators()

UIAUTOMATOR = 'new UiSelector().text("Login")'
UIAUTOMATOR_LOCATOR = f"{ANDROID_UIAUTOMATOR_PREFIX}{UIAUTOMATOR}"
PREDICATE = 'type == "XCUIElementTypeButton" AND name ==[c] "Login"'
PREDICATE_LOCATOR = f"{IOS_PREDICATE_PREFIX}{PREDICATE}"

ANDROID = {"platformName": "Android", "appium:automationName": "UiAutomator2", "appium:appPackage": "in.app"}


def source_on(monkeypatch, *nodes):
    page = "<hierarchy>" + "".join(nodes) + "</hierarchy>"
    driver = appium_driver(monkeypatch, AppiumServer(page=page), ANDROID)
    driver.start_session()
    return AppiumFindElement(driver)


def button(name, bounds="[0,0][100,50]", displayed="true"):
    return f'<b class="android.widget.Button" name="{name}" bounds="{bounds}" displayed="{displayed}"/>'


@pytest.mark.parametrize(("node", "visible"), [
    pytest.param(button("Option 1"), True, id="on the screen"),
    pytest.param(button("Option 1", bounds="[0,5000][100,5050]"), False, id="scrolled off the screen"),
    pytest.param(button("Option 1", displayed="false"), False, id="hidden"),
    pytest.param(button("Option 2"), False, id="not in the tree"),
])
def test_a_visibility_check(monkeypatch, node, visible):
    assert source_on(monkeypatch, node).check_elements(["Option 1"], visible=True) == [visible]


def test_a_visible_element_passes_the_visibility_assertion(monkeypatch):
    result, timestamp = source_on(monkeypatch, button("Option 1")).assert_elements_visible(["Option 1"], timeout=1)
    assert (result, bool(timestamp)) == (True, True)


def test_an_index_picks_that_match_of_a_text(monkeypatch):
    source = source_on(monkeypatch, button("NEXT"), button("NEXT", bounds="[0,60][100,110]"))
    assert source.locate("NEXT", index=1).rect == {"x": 0, "y": 60, "width": 100, "height": 50}


def test_an_index_past_the_last_match_is_not_found(monkeypatch):
    source = source_on(monkeypatch, button("A"), button("B"))
    with pytest.raises(OpticsError) as caught:
        source.locate("android.widget.Button", index=5)
    assert caught.value.code == Code.E0201


class _Web:
    """The driver calls this. It records the strategy and returns a stand-in element."""

    def __init__(self, error=None):
        self.calls, self.many, self.error = [], [], error
        self.found = object()
        self.matches = [self.found, object()]

    def find_element(self, by, value):
        self.calls.append((by, value))
        if self.error is not None:
            raise self.error
        return self.found

    def find_elements(self, by, value):
        self.many.append((by, value))
        if self.error is not None:
            raise self.error
        return list(self.matches)


class _Session:
    def __init__(self, platform, web=None):
        self.driver = web or _Web()
        self._platform = platform

    def native_ui_platform(self):
        return self._platform


def _android(web=None):
    return AppiumFindElement(_Session("android", web))


def _screen(source):
    return StrategyManager(source, None, None, annotate_assertions=False)


def test_an_android_uiautomator_locator_uses_that_strategy():
    web = _Web()
    found = list(_screen(_android(web)).locate(UIAUTOMATOR_LOCATOR))
    assert [(type(result.strategy).__name__, result.value) for result in found] == [
        ("NativeLocatorStrategy", web.found),
    ]
    assert web.calls == [(AppiumBy.ANDROID_UIAUTOMATOR, UIAUTOMATOR)]


def test_an_assertion_finds_a_uiautomator_locator():
    web = _Web()
    passed, _timestamp, _frame = _screen(_android(web)).assert_presence(
        [UIAUTOMATOR_LOCATOR], ANDROID_UIAUTOMATOR_TYPE, timeout=0, rule="any",
    )
    assert passed is True
    assert web.calls == [(AppiumBy.ANDROID_UIAUTOMATOR, UIAUTOMATOR)]


def test_a_text_locator_stays_on_the_accessibility_id():
    web = _Web()
    found = list(_screen(_android(web)).locate("Login"))
    assert type(found[0].strategy).__name__ == "TextElementStrategy"
    assert web.calls == [(AppiumBy.ACCESSIBILITY_ID, "Login")]


def test_an_xpath_locator_stays_on_xpath():
    web = _Web()
    xpath = "//android.widget.Button[@text='Login']"
    found = list(_screen(_android(web)).locate(xpath))
    assert type(found[0].strategy).__name__ == "XPathStrategy"
    assert web.calls == [(AppiumBy.XPATH, xpath)]


def test_uiautomator_punctuation_and_case_still_select_the_strategy():
    web = _Web()
    _android(web).locate('  -ANDROID UIAUTOMATOR:  new UiSelector().text("Login")')
    assert web.calls == [(AppiumBy.ANDROID_UIAUTOMATOR, UIAUTOMATOR)]


def test_an_index_picks_that_uiautomator_match():
    web = _Web()
    assert _android(web).locate(UIAUTOMATOR_LOCATOR, index=1) is web.matches[1]
    assert web.many == [(AppiumBy.ANDROID_UIAUTOMATOR, UIAUTOMATOR)]
    assert web.calls == []


def test_count_uses_the_uiautomator_strategy():
    web = _Web()
    assert _android(web).count(UIAUTOMATOR_LOCATOR) == 2
    assert web.many == [(AppiumBy.ANDROID_UIAUTOMATOR, UIAUTOMATOR)]


def test_a_uiautomator_locator_without_a_selector_is_not_sent_to_the_driver():
    web = _Web()
    source = _android(web)
    with pytest.raises(OpticsError) as caught:
        source.locate(ANDROID_UIAUTOMATOR_PREFIX)
    assert caught.value.code == Code.E0201
    assert web.calls == []


def test_a_missed_uiautomator_locator_is_not_looked_up_as_text():
    web = _Web(error=NoSuchElementException("missing"))
    located = _screen(_android(web)).locate(UIAUTOMATOR_LOCATOR)
    with pytest.raises(OpticsError) as caught:
        next(located)
    assert caught.value.code == Code.E0201
    assert web.calls == [(AppiumBy.ANDROID_UIAUTOMATOR, UIAUTOMATOR)]


def test_an_ios_predicate_is_not_read_as_css_and_uses_the_predicate_strategy():
    web = _Web()
    source = AppiumFindElement(_Session("ios", web))
    assert utils.determine_element_type(PREDICATE_LOCATOR) == IOS_PREDICATE_TYPE
    assert utils.determine_element_type(UIAUTOMATOR_LOCATOR) == ANDROID_UIAUTOMATOR_TYPE
    assert source.locate(PREDICATE_LOCATOR) is web.found
    assert web.calls == [(AppiumBy.IOS_PREDICATE, PREDICATE)]


def test_a_session_without_a_phone_platform_does_not_run_uiautomator():
    web = _Web()
    source = AppiumFindElement(_Session(None, web))
    with pytest.raises(OpticsError) as caught:
        source.locate(UIAUTOMATOR_LOCATOR)
    assert caught.value.code == Code.E0201
    assert web.calls == []
    assert source.count(UIAUTOMATOR_LOCATOR) is None


def test_an_android_session_does_not_run_an_ios_predicate():
    web = _Web()
    screen = _screen(_android(web))
    native = [strategy for strategy in screen.locator_strategies if isinstance(strategy, NativeLocatorStrategy)]
    assert [strategy.registration.element_type for strategy in native] == [ANDROID_UIAUTOMATOR_TYPE]
    located = screen.locate(PREDICATE_LOCATOR)
    with pytest.raises(OpticsError) as caught:
        next(located)
    assert caught.value.code == Code.E0201
    assert web.calls == []


def test_the_page_source_does_not_run_a_uiautomator_locator():
    screen = _screen(AppiumPageSource(_Session("android")))
    assert not any(isinstance(strategy, NativeLocatorStrategy) for strategy in screen.locator_strategies)


def test_registering_the_appium_locators_twice_keeps_one_android_strategy():
    register_appium_locators()
    register_appium_locators()
    native = [
        strategy for strategy in _screen(_android()).locator_strategies if isinstance(strategy, NativeLocatorStrategy)
    ]
    assert [strategy.registration.name for strategy in native] == ["android-uiautomator"]
