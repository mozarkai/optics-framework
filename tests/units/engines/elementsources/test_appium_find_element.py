"""AppiumFindElement finds elements through the Appium session's own lookups, on a fake Appium server."""
import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.strategies import StrategyManager
from optics_framework.engines.elementsources.appium_find_element import AppiumFindElement
from optics_framework.engines.elementsources.appium_page_source import AppiumPageSource
from tests.units.fake_appium import AppiumServer, appium_driver

ANDROID = {"platformName": "Android", "appium:automationName": "UiAutomator2", "appium:appPackage": "in.app"}
ROW = '//b[@class="android.widget.Button"]'


def source_on(monkeypatch, *nodes):
    page = "<hierarchy>" + "".join(nodes) + "</hierarchy>"
    driver = appium_driver(monkeypatch, AppiumServer(page=page), ANDROID)
    driver.start_session()
    return AppiumFindElement(driver)


def button(name, bounds="[0,0][100,50]"):
    return f'<b class="android.widget.Button" name="{name}" bounds="{bounds}" displayed="true"/>'


ROWS = (button("Google"), button("Network", bounds="[0,60][100,110]"), button("Devices", bounds="[0,120][100,170]"))


@pytest.mark.parametrize(("index", "y"), [
    pytest.param(None, 0, id="no index is the first match"),
    pytest.param(0, 0, id="index 0"),
    pytest.param(2, 120, id="index 2"),
])
def test_an_index_picks_that_match_of_an_xpath(monkeypatch, index, y):
    assert source_on(monkeypatch, *ROWS).locate(ROW, index=index).rect["y"] == y


@pytest.mark.parametrize(("nodes", "index"), [
    pytest.param(ROWS, 3, id="past the last match"),
    pytest.param((), 0, id="no match at index 0"),
    pytest.param((), 1, id="no match at index 1"),
])
def test_an_xpath_without_that_match_is_not_found(monkeypatch, nodes, index):
    source = source_on(monkeypatch, *nodes)
    with pytest.raises(OpticsError) as caught:
        source.locate(ROW, index=index)
    assert caught.value.code == Code.E0201


def test_an_xpath_index_past_the_last_match_is_not_found_by_any_appium_source(monkeypatch):
    find = source_on(monkeypatch, *ROWS)
    strategies = StrategyManager(InstanceFallback([find, AppiumPageSource(driver=find.driver)]), None, None)
    assert next(strategies.locate(ROW, index=2)).value.rect["y"] == 120
    matches = strategies.locate(ROW, index=3)
    with pytest.raises(OpticsError) as caught:
        next(matches)
    assert caught.value.code == Code.E0201
