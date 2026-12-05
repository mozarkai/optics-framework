from types import SimpleNamespace

import pytest

from optics_framework.common.logging_config import mask_secrets, register_secret
from optics_framework.common.models import ElementData
from optics_framework.engines.drivers.appium import Appium
from optics_framework.engines.elementsources.appium_find_element import AppiumFindElement
from optics_framework.engines.elementsources.appium_page_source import AppiumPageSource
from optics_framework.engines.elementsources.playwright_page_source import masked_page


def test_a_marked_element_stays_masked_after_the_first_stored_value():
    elements = ElementData()
    elements.add_element("pin", "@:5555")
    register_secret(elements.secrets, "title", "Backpack")

    assert mask_secrets("PIN 5555") == "PIN ****"


def test_masked_page_preserves_svg_and_deep_content_when_no_password_field_is_filled():
    html = (
        '<a href="#reset">Forgot password?</a>'
        '<svg viewBox="0 0 24 24"><path d="M0 0"/></svg>'
        + "<div>" * 280 + "DEEPTEXT" + "</div>" * 280
    )
    _, out = masked_page(html)
    assert out == html

    toggled = '<input id="p" type="text" autocomplete="current-password" value="Hunter2">'
    _, masked = masked_page(toggled)
    assert "Hunter2" not in masked
    assert "****" in masked


@pytest.mark.parametrize(
    ("platform", "xml", "xpath"),
    [
        ("Mac", '<App><XCUIElementTypeButton name="OK"/></App>', "//XCUIElementTypeButton[@name='OK']"),
        ("Windows", '<Window><Button AutomationId="Save"/></Window>', "//Button[@AutomationId='Save']"),
    ],
    ids=["macos_desktop_xml", "windows_desktop_xml"],
)
@pytest.mark.parametrize("source_cls", [AppiumPageSource, AppiumFindElement], ids=["page_source", "find_element"])
def test_appium_desktop_page_source_preserves_xml_case_for_xpath(platform, xml, xpath, source_cls):
    wrapper = Appium.__new__(Appium)
    wrapper.capabilities = {"platformName": platform}
    wrapper.driver = SimpleNamespace(capabilities=wrapper.capabilities, page_source=xml)

    source = source_cls(driver=wrapper)
    returned, _ = source.get_page_source()
    assert returned == xml
    assert len(source.root.xpath(xpath)) == 1


@pytest.mark.parametrize(
    "caps",
    [
        {"platformName": "TizenTV"},
        {"platformName": "iOS", "browserName": "Safari"},
    ],
    ids=["tizen_tv_web", "ios_safari_web"],
)
@pytest.mark.parametrize("source_cls", [AppiumPageSource, AppiumFindElement], ids=["page_source", "find_element"])
def test_appium_web_page_source_masks_typed_password(caps, source_cls):
    html = '<html><body><input id="pw" type="password" value="Hunter2"></body></html>'
    wrapper = Appium.__new__(Appium)
    wrapper.capabilities = caps
    wrapper.driver = SimpleNamespace(capabilities=caps, page_source=html)

    source = source_cls(driver=wrapper)
    returned, _ = source.get_page_source()
    assert "Hunter2" not in returned
    assert "****" in returned
