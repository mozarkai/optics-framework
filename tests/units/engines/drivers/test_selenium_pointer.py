from types import SimpleNamespace

import pytest
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.remote.command import Command

from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.eventSDK import EventSDK
from optics_framework.engines.drivers.selenium import SeleniumDriver


def test_a_failed_canvas_click_releases_the_pointer_and_keeps_the_original_error():
    failure = WebDriverException("Click interrupted after pointer down")
    commands = []

    def execute(command, params=None):
        commands.append(command)
        if command == Command.W3C_ACTIONS:
            raise failure
        if command == Command.W3C_CLEAR_ACTIONS:
            raise WebDriverException("Could not release actions")
        raise AssertionError(f"Unexpected command {command}")

    driver = SeleniumDriver({"capabilities": {"browserName": "chrome"}}, event_sdk=EventSDK(ConfigHandler(Config())))
    driver.driver = SimpleNamespace(execute_script=lambda script: True, execute=execute)

    with pytest.raises(WebDriverException, match="Click interrupted") as refused:
        driver.press_coordinates(10, 20)
    assert refused.value is failure
    assert commands == [Command.W3C_ACTIONS, Command.W3C_CLEAR_ACTIONS]
