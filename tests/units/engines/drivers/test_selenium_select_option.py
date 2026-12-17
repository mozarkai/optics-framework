"""A native dropdown option chosen by Selenium stays the one matched, even when the page changes the options meanwhile."""
import pytest

pytest.importorskip("selenium")

from optics_framework.engines.drivers.selenium import SeleniumDriver  # noqa: E402

pytestmark = pytest.mark.white_box

class Events:
    def get_current_time_for_events(self):
        return 0

class Option:
    def __init__(self, label):
        self.label, self.clicked = label, False

    def is_enabled(self):
        return True

    def is_selected(self):
        return False

    def click(self):
        self.clicked = True

class Dropdown:
    tag_name = "select"

    def __init__(self, *labels):
        self.options = [Option(label) for label in labels]

class WebDriver:
    """Answers the option lookup, then the page inserts "Medium" first, as a script might before the click."""

    def execute_script(self, script, dropdown, label):
        match = next((o for o in dropdown.options if o.label.strip() == label.strip()), None)
        dropdown.options.insert(0, Option("Medium"))
        return match

def test_the_matched_option_is_selected_after_the_page_inserts_one_before_it():
    driver = SeleniumDriver({"capabilities": {"browserName": "chrome"}}, event_sdk=Events())
    driver.driver = WebDriver()
    dropdown = Dropdown("Other", "Extra large")

    assert driver.select_option(dropdown, "Extra large") is True

    assert [o.label for o in dropdown.options if o.clicked] == ["Extra large"]

def test_the_label_matches_with_surrounding_whitespace_on_either_side():
    driver = SeleniumDriver({"capabilities": {"browserName": "chrome"}}, event_sdk=Events())
    driver.driver = WebDriver()
    dropdown = Dropdown(" Small ", "Large")

    assert driver.select_option(dropdown, "Small") is True

    assert [o.label for o in dropdown.options if o.clicked] == [" Small "]
