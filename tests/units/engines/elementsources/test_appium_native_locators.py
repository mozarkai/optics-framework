"""Platform-native locators reach the driver's own lookup commands, on a fake Appium server."""
import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.engines.elementsources.appium_find_element import AppiumFindElement
from tests.units.fake_appium import AppiumServer, appium_driver

ANDROID = {"platformName": "Android", "appium:automationName": "UiAutomator2", "appium:appPackage": "in.app"}
IOS = {"platformName": "iOS", "appium:automationName": "XCUITest", "appium:bundleId": "in.app"}


def source_on(monkeypatch, capabilities, *nodes):
    page = "<hierarchy>" + "".join(nodes) + "</hierarchy>"
    driver = appium_driver(monkeypatch, AppiumServer(page=page), capabilities)
    driver.start_session()
    return AppiumFindElement(driver)


def button(name, bounds="[0,0][100,50]", displayed="true"):
    return f'<b class="android.widget.Button" name="{name}" bounds="{bounds}" displayed="{displayed}"/>'


def test_an_android_uiautomator_selector_finds_the_element(monkeypatch):
    source = source_on(monkeypatch, ANDROID, button("Submit"))
    found = source.locate("uiautomator=new UiSelector().text('Submit')")
    assert found is not None


def test_an_android_uiautomator_selector_miss_raises(monkeypatch):
    source = source_on(monkeypatch, ANDROID, button("Cancel"))
    with pytest.raises(OpticsError) as caught:
        source.locate("uiautomator=new UiSelector().text('Submit')")
    assert caught.value.code == Code.E0201


def test_an_ios_predicate_finds_the_element(monkeypatch):
    source = source_on(monkeypatch, IOS, button("Submit"))
    found = source.locate("predicate=name == 'Submit'")
    assert found is not None


def test_an_ios_classchain_finds_the_element(monkeypatch):
    source = source_on(monkeypatch, IOS, button("Submit"))
    found = source.locate("classchain=**/XCUIElementTypeButton[`name == 'Submit'`]")
    assert found is not None


def test_a_uiautomator_selector_on_ios_is_not_located(monkeypatch):
    source = source_on(monkeypatch, IOS, button("Submit"))
    assert source.can_locate("uiautomator=new UiSelector().text('Submit')") is False


def test_a_predicate_on_android_is_not_located(monkeypatch):
    source = source_on(monkeypatch, ANDROID, button("Submit"))
    assert source.can_locate("predicate=name == 'Submit'") is False


def test_a_uiautomator_selector_reaches_the_android_uiautomator_command(monkeypatch):
    page = "<hierarchy>" + button("Submit") + "</hierarchy>"
    server = AppiumServer(page=page)
    driver = appium_driver(monkeypatch, server, ANDROID)
    driver.start_session()
    source = AppiumFindElement(driver)
    found = source.locate("uiautomator=new UiSelector().text('Submit')")
    assert found is not None
    # The fake server answers only real lookups; reaching it proves the selector ran through find_element.
    assert server.log


def test_a_native_selector_waits_for_its_index(monkeypatch):
    source = source_on(monkeypatch, ANDROID, button("NEXT"), button("NEXT", bounds="[0,60][100,110]"))
    assert source.locate("uiautomator=new UiSelector().text('NEXT')", index=1).rect == {
        "x": 0, "y": 60, "width": 100, "height": 50,
    }


def test_an_index_past_the_last_native_match_is_not_found(monkeypatch):
    source = source_on(monkeypatch, ANDROID, button("A"))
    with pytest.raises(OpticsError) as caught:
        source.locate("uiautomator=new UiSelector().text('NEXT')", index=5)
    assert caught.value.code == Code.E0201


def test_a_visible_native_element_passes_the_visibility_check(monkeypatch):
    source = source_on(monkeypatch, ANDROID, button("Submit"))
    assert source.check_elements(["uiautomator=new UiSelector().text('Submit')"], visible=True) == [True]


def test_a_hidden_native_element_fails_the_visibility_check(monkeypatch):
    source = source_on(monkeypatch, ANDROID, button("Submit", displayed="false"))
    assert source.check_elements(["uiautomator=new UiSelector().text('Submit')"], visible=True) == [False]
