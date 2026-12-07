import pytest
from selenium.common.exceptions import InvalidSessionIdException, TimeoutException

from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.eventSDK import EventSDK
from optics_framework.engines.drivers.selenium import SeleniumDriver


class _UnreadablePage:
    def __init__(self, error):
        self.error = error

    def execute_script(self, *_):
        raise self.error


@pytest.mark.parametrize("lost", [False, True])
def test_a_popup_read_failure_does_not_hide_a_lost_session(lost):
    driver = SeleniumDriver(
        {"capabilities": {"browserName": "chrome"}}, event_sdk=EventSDK(ConfigHandler(Config())),
    )
    error = InvalidSessionIdException("Session ended") if lost else TimeoutException("Page still loading")
    driver.driver = _UnreadablePage(error)

    if lost:
        with pytest.raises(InvalidSessionIdException, match="Session ended"):
            driver.popup_screen("<html><body>Checkout</body></html>")
    else:
        assert driver.popup_screen("<html><body>Checkout</body></html>").readable is False
