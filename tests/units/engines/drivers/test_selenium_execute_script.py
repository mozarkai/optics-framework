"""Selenium Execute Script reports a thrown script as E0401 and keeps a dead session detectable."""

import pytest
from selenium.common.exceptions import InvalidSessionIdException, JavascriptException

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.session_liveness import is_dead_session_error
from optics_framework.engines.drivers.selenium import SeleniumDriver


class Events:
    def capture_event(self, name):
        pass


class Browser:
    """A webdriver whose execute_script either returns a value or raises."""

    def __init__(self, outcome):
        self.outcome = outcome

    def execute_script(self, script, *args):
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome


def selenium(outcome) -> SeleniumDriver:
    driver = SeleniumDriver(config={"capabilities": {"browserName": "chrome"}}, event_sdk=Events())
    driver.driver = Browser(outcome)
    return driver


def test_a_throwing_script_fails_as_e0401():
    thrown = JavascriptException("boom")
    driver = selenium(thrown)
    with pytest.raises(OpticsError, match="Failed to execute script: boom") as caught:
        driver.execute_script("throw new Error('boom')")
    error = caught.value
    assert (error.code, error.summary, error.__cause__) == (Code.E0401, "Failed to execute script: boom", thrown)


def test_a_lost_session_inside_a_script_still_counts_as_dead():
    thrown = InvalidSessionIdException("invalid session id")
    driver = selenium(thrown)
    with pytest.raises(OpticsError, match="Failed to execute script") as caught:
        driver.execute_script("return document")
    assert is_dead_session_error(caught.value)
    assert caught.value.__cause__ is thrown


def test_a_successful_script_returns_its_result():
    assert selenium(4).execute_script("return 2 + 2") == 4
