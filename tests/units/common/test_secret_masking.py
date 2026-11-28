import json
from types import SimpleNamespace

import pytest

from optics_framework.common.events import Event, EventStatus, redact_event
from optics_framework.common.logging_config import mask_secrets, register_secret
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
    field = ["input", {"id": "pw", "type": "password", "value": "Hunter2"}, [0, 0, 300, 40], False, []]
    tv_snapshot = json.dumps(["html", {}, None, False, [["body", {}, None, False, [field]]]])
    wrapper = Appium.__new__(Appium)
    wrapper.capabilities = caps
    wrapper.driver = SimpleNamespace(capabilities=caps, page_source=html, execute_script=lambda _script: tv_snapshot)

    source = source_cls(driver=wrapper)
    returned, _ = source.get_page_source()
    assert "Hunter2" not in returned
    assert "****" in returned


def test_redaction_keeps_lookup_times_valid_json_when_a_secret_matches_its_digits():
    secrets = set()
    register_secret(secrets, "password", "12.5")
    event = Event(
        entity_type="keyword",
        entity_id="step-1",
        name="Press Element",
        status=EventStatus.RUNNING,
        extra={"lookup_times": json.dumps({"Element": 12.5})},
    )

    redacted = redact_event(event)

    assert json.loads(redacted.extra["lookup_times"]) == {"Element": 12.5}


@pytest.mark.parametrize(
    ("raw_url", "expected"),
    [
        ("https://user:rawpass@hub.example.com/wd/hub", "https://user:****@hub.example.com/wd/hub"),
        ("https://u:pa#ss@hub.example.com/wd/hub", "https://u:****@hub.example.com/wd/hub"),
        ("https://hub.example.com/wd/hub?api_key=rawkey&page=1", "https://hub.example.com/wd/hub?api_key=****&page=1"),
        ("https://hub.example.com/wd/hub?token=alpha;omega", "https://hub.example.com/wd/hub?token=****"),
    ],
)
def test_mask_secrets_masks_url_credentials_including_hash_and_semicolon(raw_url, expected):
    assert mask_secrets(raw_url) == expected
