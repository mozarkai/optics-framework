"""Characterization tests for strict_element_match and its Selenium caller."""
from types import SimpleNamespace

import pytest
from selenium.webdriver.common.by import By

from optics_framework.common import utils
from optics_framework.engines.drivers import selenium_locator


def _driver_with_config(strict):
    cfg = SimpleNamespace(strict_element_match=strict)
    return SimpleNamespace(event_sdk=SimpleNamespace(config_handler=SimpleNamespace(config=cfg)))


@pytest.mark.parametrize(("driver", "expected"), [
    pytest.param(_driver_with_config(True), True, id="enabled"),
    pytest.param(_driver_with_config(False), False, id="disabled"),
    pytest.param(_driver_with_config(1), True, id="truthy int coerces to True"),
    pytest.param(_driver_with_config(0), False, id="falsy int coerces to False"),
    pytest.param(_driver_with_config(None), False, id="None coerces to False"),
    pytest.param(None, False, id="None driver"),
    pytest.param(SimpleNamespace(), False, id="missing event_sdk"),
    pytest.param(SimpleNamespace(event_sdk=None), False, id="None event_sdk"),
    pytest.param(SimpleNamespace(event_sdk=SimpleNamespace()), False, id="missing config_handler"),
    pytest.param(SimpleNamespace(event_sdk=SimpleNamespace(config_handler=None)), False, id="None config_handler"),
    pytest.param(
        SimpleNamespace(event_sdk=SimpleNamespace(config_handler=SimpleNamespace())),
        False,
        id="missing config",
    ),
    pytest.param(
        SimpleNamespace(event_sdk=SimpleNamespace(config_handler=SimpleNamespace(config=None))),
        False,
        id="None config",
    ),
    pytest.param(
        SimpleNamespace(event_sdk=SimpleNamespace(config_handler=SimpleNamespace(config=SimpleNamespace()))),
        False,
        id="missing strict_element_match attribute",
    ),
])
def test_strict_element_match(driver, expected):
    assert utils.strict_element_match(driver) is expected


def test_strict_element_match_propagates_non_attribute_errors():
    class BrokenDriver:
        @property
        def event_sdk(self):
            raise RuntimeError("boom")

    driver = BrokenDriver()
    with pytest.raises(RuntimeError, match="boom"):
        utils.strict_element_match(driver)


@pytest.mark.parametrize(("strict", "expected_found", "expected_count"), [
    pytest.param(True, None, 0, id="strict rejects partial match"),
    pytest.param(False, "partial-node", 1, id="loose falls back to contains match"),
    pytest.param(None, "partial-node", 1, id="missing config defaults to loose"),
])
def test_selenium_locator_uses_strict_element_match(strict, expected_found, expected_count):
    class FakeWebDriver:
        def find_elements(self, by, selector):
            if by == By.XPATH and "contains(text()" in selector:
                return ["partial-node"]
            return []

    class FakeDriver:
        def __init__(self):
            if strict is not None:
                self.event_sdk = SimpleNamespace(
                    config_handler=SimpleNamespace(config=SimpleNamespace(strict_element_match=strict))
                )

        def require_webdriver(self):
            return FakeWebDriver()

    driver = FakeDriver()
    assert selenium_locator.find(driver, "Buy") == expected_found
    assert selenium_locator.count(driver, "Buy") == expected_count
