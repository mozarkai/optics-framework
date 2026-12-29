"""A press on a control that stays disabled ends at the element timeout and counts as nothing sent to the page."""
import pytest

pytest.importorskip("selenium")

from selenium.common.exceptions import StaleElementReferenceException  # noqa: E402

from optics_framework.common.error import NotActed, PartlyActed  # noqa: E402
from optics_framework.engines.drivers import selenium as selenium_driver  # noqa: E402
from optics_framework.engines.drivers.selenium import SeleniumDriver  # noqa: E402

pytestmark = pytest.mark.white_box

class Events:
    def get_current_time_for_events(self):
        return 0

class Clock:
    """The driver's ``time``: a sleep moves it on at once, so no test waits or depends on the scheduler.
    ``lag`` is how much longer than asked each sleep takes, as a busy machine wakes late."""

    def __init__(self, lag=0.0):
        self.now, self.lag = 0.0, lag

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds + self.lag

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

class Fragile(Button):
    """A button that the first click disables, as a form does when it submits."""

    def __init__(self, clock):
        super().__init__(clock, after_s=0)
        self.clicks = 0

    def is_enabled(self):
        return self.clicks == 0

    def click(self):
        self.clicks += 1

class Replaced(Button):
    """A button the page replaced: every call on it is stale, and the lookup that found it is remembered."""

    def __init__(self, clock):
        super().__init__(clock, after_s=0)
        self.optics_lookup = ("css=#late", 0)

    def get_attribute(self, name):
        raise StaleElementReferenceException("detached")

class WebDriver:
    """Finds ``found`` for any lookup; every found node counts as visible."""

    def __init__(self, found, clock=None, lookup_s=0.0):
        self.found, self.clock, self.lookup_s = found, clock, lookup_s

    def find_elements(self, by, value):
        if self.clock is not None:
            self.clock.now += self.lookup_s
        return list(self.found)

    def execute_script(self, script, *args):
        return [True] * len(args[0])

    def __getattr__(self, name):
        return None

def install(monkeypatch, clock):
    monkeypatch.setattr(selenium_driver, "time", clock)
    return clock

@pytest.fixture
def clock(monkeypatch):
    return install(monkeypatch, Clock())

def make_driver(timeout_ms=50):
    return SeleniumDriver({"capabilities": {"browserName": "chrome", "element_timeout_ms": timeout_ms}}, event_sdk=Events())

def test_a_button_enabled_after_the_timeout_is_not_pressed(clock):
    button = Button(clock, after_s=0.15)
    driver = make_driver(timeout_ms=50)

    with pytest.raises(NotActed, match="stayed disabled"):
        driver.press_element(button)

    assert button.clicked is False
    assert clock.now == pytest.approx(0.05)

def test_a_button_enabled_while_the_poll_overslept_the_timeout_is_not_pressed(monkeypatch):
    clock = install(monkeypatch, Clock(lag=0.1))
    button = Button(clock, after_s=0.11)  # enabled after the deadline (0.1), before the late wake-up (0.125)
    driver = make_driver(timeout_ms=100)

    with pytest.raises(NotActed, match="stayed disabled"):
        driver.press_element(button)

    assert button.clicked is False

def test_a_button_enabled_early_in_a_short_timeout_is_pressed(clock):
    button = Button(clock, after_s=0.05)

    make_driver(timeout_ms=100).press_element(button)

    assert button.clicked is True

def test_a_button_that_is_enabled_at_once_is_pressed_even_with_no_time_left(clock):
    button = Button(clock, after_s=0)
    driver = make_driver(timeout_ms=0)

    driver.press_element(button)

    assert button.clicked is True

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
    stale = Replaced(clock)

    with pytest.raises(NotActed, match="replaced"):
        driver.press_element(stale)

def test_a_replacement_found_after_the_timeout_is_not_pressed(clock):
    replacement = Button(clock, after_s=0)
    driver = make_driver(timeout_ms=100)
    driver.driver = WebDriver([replacement], clock, lookup_s=0.2)
    stale = Replaced(clock)

    with pytest.raises(NotActed, match="stayed disabled"):
        driver.press_element(stale)

    assert replacement.clicked is False

def test_a_press_after_the_first_that_finds_the_control_disabled_is_partly_acted(clock):
    button = Fragile(clock)
    driver = make_driver(timeout_ms=100)

    with pytest.raises(PartlyActed, match="after 1 of 2"):
        driver.press_element(button, repeat=2)

    assert button.clicks == 1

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
