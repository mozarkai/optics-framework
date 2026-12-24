"""A press on a control that stays disabled ends at the element timeout and counts as nothing sent to the page."""
import pytest

pytest.importorskip("selenium")

from selenium.common.exceptions import StaleElementReferenceException  # noqa: E402

from optics_framework.common.error import NotActed  # noqa: E402
from optics_framework.engines.drivers import selenium as selenium_driver  # noqa: E402
from optics_framework.engines.drivers.selenium import SeleniumDriver  # noqa: E402

pytestmark = pytest.mark.white_box

class Events:
    def get_current_time_for_events(self):
        return 0

class Clock:
    """The driver's ``time``: a sleep moves it on at once, so no test waits or depends on the scheduler."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds

class Button:
    """A button the page enables ``after_s`` seconds after the test's clock starts."""

    def __init__(self, clock, after_s):
        self.clock, self.enabled_at, self.clicked = clock, after_s, False

    def get_attribute(self, name):
        return None

    def is_enabled(self):
        return self.clock.now >= self.enabled_at

    def click(self):
        self.clicked = True

class Replaced(Button):
    """A button the page replaced: every call on it is stale, and the lookup that found it is remembered."""

    def __init__(self, clock):
        super().__init__(clock, after_s=0)
        self.optics_lookup = ("css=#late", 0)

    def get_attribute(self, name):
        raise StaleElementReferenceException("detached")

class WebDriver:
    """Finds ``found`` for any lookup; every found node counts as visible."""

    def __init__(self, found):
        self.found = found

    def find_elements(self, by, value):
        return list(self.found)

    def execute_script(self, script, *args):
        return [True] * len(args[0])

    def __getattr__(self, name):
        return None

@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(selenium_driver, "time", clock)
    return clock

def make_driver(timeout_ms=50):
    return SeleniumDriver({"capabilities": {"browserName": "chrome", "element_timeout_ms": timeout_ms}}, event_sdk=Events())

def test_a_button_enabled_after_the_timeout_is_not_pressed(clock):
    button = Button(clock, after_s=0.15)

    with pytest.raises(NotActed, match="stayed disabled"):
        make_driver(timeout_ms=50).press_element(button)

    assert button.clicked is False
    assert clock.now == pytest.approx(0.05)

def test_a_button_enabled_within_the_timeout_is_pressed(clock):
    button = Button(clock, after_s=0.3)

    make_driver(timeout_ms=1000).press_element(button)

    assert button.clicked is True

def test_the_node_that_replaces_the_button_during_the_wait_is_pressed(clock):
    replacement = Button(clock, after_s=0)
    driver = make_driver(timeout_ms=1000)
    driver.driver = WebDriver([replacement])

    driver.press_element(Replaced(clock))

    assert replacement.clicked is True

def test_a_replaced_button_that_is_gone_is_not_pressed_and_sends_nothing(clock):
    driver = make_driver(timeout_ms=1000)
    driver.driver = WebDriver([])

    with pytest.raises(NotActed, match="replaced"):
        driver.press_element(Replaced(clock))

class Page:
    """A page whose control under a coordinate press is disabled or not, as the press script reports it."""

    def __init__(self, reports):
        self.reports, self.scripts = reports, []

    def execute_script(self, script, *args):
        self.scripts.append(script)
        return self.reports

def test_a_coordinate_press_on_a_disabled_control_is_refused_before_anything_is_sent():
    driver = make_driver()
    driver.driver = Page("disabled")

    with pytest.raises(NotActed, match="disabled"):
        driver.press_coordinates(10, 20)

def test_a_coordinate_press_on_an_enabled_control_is_sent():
    driver = make_driver()
    driver.driver = Page(None)

    driver.press_coordinates(10, 20)

    assert len(driver.driver.scripts) == 1
