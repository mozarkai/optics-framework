"""How often a step on an Appium screen reads the page source: once for each look, and again on each poll."""
import pytest
from appium import webdriver as appium_webdriver

from optics_framework.optics import Optics
from tests.units.engines.elementsources.test_appium_page_source_matching import PAGE
from tests.units.fake_appium import AppiumServer

APPIUM = {"enabled": True, "url": "http://appium.test:4723", "capabilities": {
    "platformName": "Android", "appium:automationName": "UiAutomator2", "appium:appPackage": "in.app"}}
BUY_101 = "[0,0][200,50]"
LOADING = '<hierarchy rotation="0"><android.widget.ProgressBar class="android.widget.ProgressBar" bounds="[0,0][50,50]"/></hierarchy>'


@pytest.fixture
def screen(monkeypatch):
    sessions = []

    def on(server):
        monkeypatch.setattr(appium_webdriver, "Remote", server.remote)
        optics = Optics()
        sessions.append(optics)
        optics.setup(config={"driver_sources": [{"appium": APPIUM}],
                             "elements_sources": [{"appium_page_source": {"enabled": True}}]})
        optics.launch_app()
        server.log.clear()
        return optics
    yield on
    for optics in sessions:
        optics.quit()


@pytest.mark.parametrize(("step", "clicked"), [
    pytest.param(lambda optics: optics.press_element("Buy 101 devices"), [("click", BUY_101)], id="press by text"),
    pytest.param(lambda optics: optics.press_element("//*[@text='Buy 101 devices']"), [("click", BUY_101)],
                 id="press by xpath"),
    pytest.param(lambda optics: optics.assert_presence("Buy 101 devices"), [], id="assert by text"),
    pytest.param(lambda optics: optics.assert_presence("//*[@text='Buy 101 devices']"), [], id="assert by xpath"),
])
def test_a_step_on_a_still_screen_reads_its_page_source_once(screen, step, clicked):
    server = AppiumServer(page=PAGE)
    step(screen(server))
    assert (len(server.commands("page_source")), server.commands("click")) == (1, clicked)


def test_an_assertion_reads_the_screen_again_until_the_element_shows(screen):
    pages = [LOADING, LOADING, PAGE]
    server = AppiumServer({"page_source": lambda: pages.pop(0) if len(pages) > 1 else pages[0]})
    assert screen(server).assert_presence("//*[@text='Buy 101 devices']", timeout="5") is True
    assert len(server.commands("page_source")) == 3
