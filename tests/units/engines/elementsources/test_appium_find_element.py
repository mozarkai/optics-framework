"""AppiumFindElement finds elements through the Appium session's own lookups, on a fake Appium server."""
import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.engines.elementsources.appium_find_element import AppiumFindElement
from tests.units.fake_appium import AppiumServer, appium_driver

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



IOS = {"platformName": "iOS", "appium:automationName": "XCUITest", "appium:bundleId": "in.app"}
UISELECTOR = 'new UiSelector().text("OK")'
CHAIN = "**/*[`name == 'OK'`]"


def native_source(monkeypatch, capabilities):
    ok = "//*[@name='OK']"
    server = AppiumServer(page="<hierarchy>" + button("OK") + button("Cancel", bounds="[0,60][100,110]") + "</hierarchy>",
                          native={("-android uiautomator", UISELECTOR): ok,
                                  ("-android predicate string", "name == 'OK'"): ok,
                                  ("-ios predicate string", "name == 'OK'"): ok,
                                  ("-android class chain", CHAIN): ok,
                                  ("-ios class chain", CHAIN): ok,
                                  ("-ios class chain", "**/*"): "//b"})
    driver = appium_driver(monkeypatch, server, capabilities)
    driver.start_session()
    return AppiumFindElement(driver), server


@pytest.mark.parametrize(("capabilities", "element", "query"), [
    pytest.param(ANDROID, "predicate=name == 'OK'", ("-android predicate string", "name == 'OK'"), id="predicate on Android"),
    pytest.param(IOS, "predicate=name == 'OK'", ("-ios predicate string", "name == 'OK'"), id="predicate on iOS"),
    pytest.param(ANDROID, f"classchain={CHAIN}", ("-android class chain", CHAIN), id="class chain on Android"),
    pytest.param(IOS, f"classchain={CHAIN}", ("-ios class chain", CHAIN), id="class chain on iOS"),
    pytest.param(ANDROID, f"uiautomator={UISELECTOR}", ("-android uiautomator", UISELECTOR), id="UiSelector on Android"),
])
def test_a_platform_locator_is_sent_as_the_lookup_of_the_platform_in_front(monkeypatch, capabilities, element, query):
    source, server = native_source(monkeypatch, capabilities)
    assert source.can_locate(element) is True
    assert source.locate(element).rect == {"x": 0, "y": 0, "width": 100, "height": 50}
    assert server.finds == [query]


@pytest.mark.parametrize("element", [
    pytest.param(f"uiautomator={UISELECTOR}", id="UiSelector on iOS"),
    pytest.param("predicate=  ", id="no query"),
])
def test_a_platform_locator_the_device_cannot_answer_is_not_found_without_asking_it(monkeypatch, element):
    source, server = native_source(monkeypatch, IOS)
    assert source.can_locate(element) is False
    with pytest.raises(OpticsError) as caught:
        source.locate(element)
    assert caught.value.code == Code.E0201
    assert server.finds == []


def test_an_index_picks_that_match_of_a_platform_locator(monkeypatch):
    source, _ = native_source(monkeypatch, IOS)
    assert source.locate("classchain=**/*", index=1).rect["y"] == 60
    assert source.count("classchain=**/*") == 2


def test_a_ui_selector_says_once_that_a_predicate_replaces_it(monkeypatch, internal_log):
    monkeypatch.setattr("optics_framework.engines.elementsources.appium_find_element._warned", set())
    source, _ = native_source(monkeypatch, ANDROID)
    source.locate(f"uiautomator={UISELECTOR}")
    source.locate(f"uiautomator={UISELECTOR}")
    assert internal_log.count(("WARNING", "'uiautomator=' is deprecated; use 'predicate=' instead.")) == 1
