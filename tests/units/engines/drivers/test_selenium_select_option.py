"""A native dropdown option chosen by Selenium stays the one matched, even when the page changes the options meanwhile."""
import pytest

pytest.importorskip("selenium")

from optics_framework.common.error import OpticsError  # noqa: E402
from optics_framework.engines.drivers.selenium import SeleniumDriver  # noqa: E402

pytestmark = pytest.mark.white_box

class Events:
    def get_current_time_for_events(self):
        return 0

class Option:
    def __init__(self, label):
        self.label, self.clicked, self.enabled = label, False, True

    def is_enabled(self):
        return self.enabled

    def is_selected(self):
        return False

    def click(self):
        self.clicked = True

class Dropdown:
    tag_name = "select"

    def __init__(self, *labels, multiple=False):
        self.options, self.multiple = [Option(label) for label in labels], multiple

    def get_attribute(self, name):
        return "true" if name == "multiple" and self.multiple else None

class WebDriver:
    """Answers the option lookup, then the page inserts "Medium" first, as a script might before the click."""

    def execute_script(self, script, dropdown, label):
        matches = [o for o in dropdown.options if o.label.strip() == label.strip()]
        dropdown.options.insert(0, Option("Medium"))
        return matches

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

def clicked(dropdown):
    return [o for o in dropdown.options if o.clicked]

def test_a_multiple_select_takes_every_option_of_the_label():
    driver = SeleniumDriver({"capabilities": {"browserName": "chrome"}}, event_sdk=Events())
    driver.driver = WebDriver()
    dropdown = Dropdown("Medium", "Small", "Medium", multiple=True)

    assert driver.select_option(dropdown, "Medium") is True

    assert clicked(dropdown) == [dropdown.options[1], dropdown.options[3]]

def test_a_single_select_takes_only_the_first_option_of_the_label():
    driver = SeleniumDriver({"capabilities": {"browserName": "chrome"}}, event_sdk=Events())
    driver.driver = WebDriver()
    dropdown = Dropdown("Medium", "Small", "Medium")

    assert driver.select_option(dropdown, "Medium") is True

    assert clicked(dropdown) == [dropdown.options[1]]

def test_a_multiple_select_with_a_disabled_match_selects_none_of_them():
    driver = SeleniumDriver({"capabilities": {"browserName": "chrome"}}, event_sdk=Events())
    driver.driver = WebDriver()
    dropdown = Dropdown("Medium", "Medium", multiple=True)
    dropdown.options[1].enabled = False

    with pytest.raises(OpticsError, match="disabled"):
        driver.select_option(dropdown, "Medium")

    assert clicked(dropdown) == []
