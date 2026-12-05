from unittest.mock import MagicMock

import pytest

from optics_framework.engines.drivers.selenium import SeleniumDriver

pytestmark = pytest.mark.white_box

FIRST = "https://example.com/store"
SECOND = "https://example.com/fields"


@pytest.fixture
def selenium(monkeypatch):
    driver = SeleniumDriver({"capabilities": {"browserName": "chrome", "browserURL": FIRST}}, event_sdk=MagicMock())
    browser = MagicMock()
    monkeypatch.setattr("optics_framework.engines.drivers.selenium.webdriver.Remote", MagicMock(return_value=browser))
    return driver, browser


def test_launch_app_goes_to_its_url_on_an_open_session(selenium):
    driver, browser = selenium
    driver.launch_app(FIRST)
    driver.launch_app(SECOND)
    assert [c.args[0] for c in browser.get.call_args_list] == [FIRST, SECOND]


def test_launch_app_without_a_url_reopens_the_url_launched_last(selenium):
    driver, browser = selenium
    driver.launch_app()
    driver.launch_app(SECOND)
    driver.launch_app()
    assert [c.args[0] for c in browser.get.call_args_list] == [FIRST, SECOND, SECOND]
