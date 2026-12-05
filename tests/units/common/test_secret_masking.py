from types import SimpleNamespace

import pytest

from optics_framework.engines.drivers.appium import Appium
from optics_framework.engines.elementsources.appium_find_element import AppiumFindElement
from optics_framework.engines.elementsources.appium_page_source import AppiumPageSource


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
