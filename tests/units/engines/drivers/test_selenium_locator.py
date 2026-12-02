"""Selenium warns when the winning locator query matches several elements."""

import logging

from optics_framework.engines.drivers import selenium_locator
from optics_framework.engines.elementsources.selenium_find_element import SeleniumFindElement

LOCATOR = "Submit"


class WebDriver:
    """A webdriver whose every lookup returns the same elements."""

    def __init__(self, matches):
        self.matches = matches

    def find_elements(self, by, value):
        return list(self.matches)


class Driver:
    def __init__(self, matches):
        self.webdriver = WebDriver(matches)
        self.element_timeout_s = 0.0

    def require_webdriver(self):
        return self.webdriver


def _warnings(caplog):
    return [record for record in caplog.records if record.name == "optics.execution" and record.levelno >= logging.WARNING]


def test_several_matches_name_the_locator_and_the_count(caplog):
    driver = Driver(["first", "second"])
    with caplog.at_level(logging.WARNING, logger="optics.execution"):
        found = selenium_locator.find(driver, LOCATOR, warn_if_ambiguous=True)
    assert found == "first"
    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert warnings[0].name == "optics.execution"
    assert f"'{LOCATOR}' matches 2 elements" in warnings[0].getMessage()


def test_one_match_does_not_warn(caplog):
    with caplog.at_level(logging.WARNING, logger="optics.execution"):
        found = selenium_locator.find(Driver(["only"]), LOCATOR, warn_if_ambiguous=True)
    assert found == "only"
    assert _warnings(caplog) == []


def test_without_the_flag_several_matches_stay_quiet(caplog):
    with caplog.at_level(logging.WARNING, logger="optics.execution"):
        found = selenium_locator.find(Driver(["first", "second"]), LOCATOR)
    assert found == "first"
    assert _warnings(caplog) == []


def test_find_element_locate_warns_when_several_match(caplog):
    source = SeleniumFindElement(Driver(["first", "second"]))
    with caplog.at_level(logging.WARNING, logger="optics.execution"):
        found = source.locate(LOCATOR)
    assert found == "first"
    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert f"'{LOCATOR}' matches 2 elements" in warnings[0].getMessage()
