"""Appium.execute_script: a script that fails ends the step as E0401, not a raw driver error."""
import pytest
from selenium.common.exceptions import WebDriverException

from optics_framework.common.error import Code, OpticsError
from tests.units.fake_appium import AppiumServer, started_driver

CAPS = {"platformName": "Linux", "appium:automationName": "Xa11y", "appium:app": "mousepad"}


def test_a_page_script_that_throws_fails_as_e0401(monkeypatch):
    server = AppiumServer({"page script": WebDriverException("javascript error: boom\n(Session info: chrome=158)")})
    driver = started_driver(monkeypatch, server, CAPS)
    with pytest.raises(OpticsError) as caught:
        driver.execute_script("throw new Error('boom')")
    assert caught.value.code == Code.E0401
    assert caught.value.message == "Failed to execute script: javascript error: boom"


def test_a_mobile_command_that_throws_fails_as_e0401(monkeypatch):
    server = AppiumServer({"mobile: shell": WebDriverException("unknown error")})
    driver = started_driver(monkeypatch, server, CAPS)
    with pytest.raises(OpticsError) as caught:
        driver.execute_script("mobile: shell", {"command": "echo", "args": ["hi"]})
    assert caught.value.code == Code.E0401
