import pytest
from selenium.webdriver.common.by import By

from optics_framework.engines.drivers.selenium import SeleniumDriver


class _Option:
    def __init__(self, parent, label, *, enabled=True):
        self.parent = parent
        self.label = label
        self.enabled = enabled
        self.selected = False

    def get_dom_attribute(self, name):
        return self.label if name == "label" else None

    def get_attribute(self, name):
        if name == "index":
            return str(self.parent.options.index(self))
        return None

    def is_selected(self):
        return self.selected

    def is_enabled(self):
        return self.enabled

    def click(self):
        self.selected = True


class _SelectElement:
    tag_name = "select"

    def __init__(self, options):
        self.options = options
        self.reordered = False

    def get_dom_attribute(self, name):
        return None

    def find_elements(self, by, value):
        if by == By.TAG_NAME and value == "option":
            options = list(self.options)
            if not self.reordered:
                self.options.reverse()
                self.reordered = True
            return options
        return []


class _EventSDK:
    def __init__(self):
        self.events = []

    def get_current_time_for_events(self):
        return "timestamp"

    def capture_event_with_time_input(self, event_name, timestamp):
        self.events.append((event_name, timestamp))


def _driver_with_event_sdk():
    driver = SeleniumDriver.__new__(SeleniumDriver)
    driver.event_sdk = _EventSDK()
    return driver


def test_label_selection_keeps_the_matched_option_when_options_reorder():
    matched = _Option(None, "Extra large")
    other = _Option(None, "Regular")
    element = _SelectElement([matched, other])
    matched.parent = element
    other.parent = element
    driver = _driver_with_event_sdk()

    assert driver.select_option(element, "Extra large", event_name="select") is True

    assert matched.selected
    assert not other.selected
    assert element.reordered
    assert driver.event_sdk.events == [("select", "timestamp")]


def test_disabled_labelled_option_is_not_selected_or_recorded():
    disabled = _Option(None, "Unavailable", enabled=False)
    element = _SelectElement([disabled])
    disabled.parent = element
    driver = _driver_with_event_sdk()

    with pytest.raises(NotImplementedError, match="disabled option"):
        driver.select_option(element, "Unavailable", event_name="select")

    assert not disabled.selected
    assert driver.event_sdk.events == []
