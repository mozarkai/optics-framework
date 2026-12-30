"""StrategyManager on the fake phone: its element source, OCR engine and template matching are the ports."""
from unittest.mock import Mock

import pytest
from selenium.common.exceptions import InvalidSessionIdException, StaleElementReferenceException, WebDriverException

from optics_framework.common import keyword_outcome
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.strategies import StrategyManager
from optics_framework.engines.elementsources.appium_find_element import AppiumFindElement
from tests.units.fakes import Node, Phone, PhoneDriver, PhoneSource, phone_screen

import optics_framework.engines.drivers.appium  # noqa: F401


def source_of(phone):
    return PhoneSource(phone, PhoneDriver(phone))


class TestLocate:

    @pytest.mark.parametrize("element", ["Submit", "submit.png"])
    def test_a_miss_records_no_time_for_a_vision_strategy_with_no_engine(self, element):
        results = phone_screen(Phone([])).locate(element)
        with keyword_outcome.capture() as outcome, pytest.raises(OpticsError):
            list(results)
        assert not {"OCR", "Image"} & set(outcome.lookup_s)


class TestAssertPresence:

    def test_a_presence_assertion_records_time_for_each_strategy_it_tries(self, fake_time):
        screen = phone_screen(Phone([Node("Submit", (50, 50), ocr=True)]), ocr=True)
        with keyword_outcome.capture() as outcome:
            screen.assert_presence(["Submit"], "Text", timeout=1, rule="any")
        assert set(outcome.lookup_s) == {"Text", "OCR"}
        assert all(seconds > 0 for seconds in outcome.lookup_s.values())


class TreeLess(PhoneSource):
    """A source with a page source that cannot list the screen's elements, as AppiumFindElement."""

    def get_interactive_elements(self, filter_config=None, compact=False):
        raise NotImplementedError("does not list elements")


class TestGetInteractiveElements:
    def test_ocr_lists_them_when_no_source_can(self):
        phone = Phone([Node("Submit", (50, 50))])
        assert phone_screen(phone, ocr=True, sources=[TreeLess(phone, PhoneDriver(phone))]).get_interactive_elements() == [
            {"text": "Submit", "bounds": {"x1": 45, "y1": 45, "x2": 55, "y2": 55}, "act": ["tap"],
             "extra": {"class": "Text"}, "ocr": True, "ocr_index": 0}]


class _StaleAfterFind:
    """A handle the driver gives out but can no longer resolve, as xa11y does inside an AppKit table."""

    @property
    def rect(self):
        raise StaleElementReferenceException("The element is no longer in the tree")


class _TableWebDriver:
    def native_ui_platform(self):
        return None

    def find_element(self, by, value):
        return _StaleAfterFind()


class TestEvidenceNeverDecidesTheVerdict:
    def test_a_found_element_passes_when_its_bounds_cannot_be_read(self):
        manager = phone_screen(None, sources=[AppiumFindElement(_TableWebDriver()), source_of(Phone([]))])
        passed, _, frame, _ = manager.assert_presence(["//button[@name='% CPU']"], "XPath", timeout=1, rule="any")
        assert passed is True
        assert frame is not None


def _dead():
    return InvalidSessionIdException("A session is either terminated or not started")


def _raises(error):
    def method(*_args, **_kwargs):
        raise error
    return method


def _locate(manager):
    return list(manager.locate("//button[@id='search']"))


@pytest.mark.parametrize(("method", "error", "call", "code"), [
    pytest.param("locate", _dead(), _locate, Code.E0106, id="locate"),
    pytest.param("locate", OpticsError(Code.E0201, message="Element of type XPath not found", cause=_dead()), _locate,
                 Code.E0106, id="locate wrapped"),
    pytest.param("check_elements", _dead(), lambda m: m.assert_presence(["text=Search"], "Text", timeout=10, rule="any"),
                 Code.E0106, id="assert"),
    pytest.param("get_page_source", _dead(), lambda m: m.capture_pagesource(), Code.E0106, id="page source"),
    pytest.param("capture", _dead(), lambda m: m.capture_screenshot(), Code.E0106, id="screenshot"),
    pytest.param("capture_screenshot_bytes", _dead(), lambda m: m.capture_screenshot_bytes(), Code.E0106,
                 id="screenshot bytes"),
    pytest.param("get_interactive_elements", _dead(), lambda m: m.get_interactive_elements(), Code.E0106,
                 id="screen elements"),
    pytest.param("locate", WebDriverException("stale element reference"), _locate, Code.E0201, id="a locate that fails"),
    pytest.param("capture_screenshot_bytes", RuntimeError("hub timeout"), lambda m: m.capture_screenshot_bytes(),
                 Code.E0303, id="a screenshot that fails"),
    pytest.param("get_interactive_elements", RuntimeError("tree read timed out"), lambda m: m.get_interactive_elements(),
                 Code.E0202, id="screen elements that fail"),
])
def test_a_source_that_fails(fake_time, method, error, call, code):
    source = source_of(Phone([]))
    setattr(source, method, _raises(error))
    screen = phone_screen(None, sources=[source])
    with pytest.raises(OpticsError) as caught:
        call(screen)
    assert caught.value.code == code


@pytest.mark.parametrize(("method", "call"), [
    pytest.param("locate", _locate, id="locate"),
    pytest.param("check_elements", lambda m: m.assert_presence(["text=Search"], "Text", timeout=10, rule="any"), id="assert"),
])
def test_a_refused_locator_outlasts_a_later_source_that_fails(fake_time, method, call):
    refusing, failing = source_of(Phone([])), source_of(Phone([]))
    setattr(refusing, method, _raises(OpticsError(Code.E0205, message="Invalid region '1,2,3'.")))
    setattr(failing, method, _raises(WebDriverException("stale element reference")))
    screen = phone_screen(None, sources=[refusing, failing])
    with pytest.raises(OpticsError) as caught:
        call(screen)
    assert caught.value.code == Code.E0205


def test_a_refused_locator_outlasts_a_camera_that_sees_nothing(fake_time):
    phone = Phone([])
    refusing, missing = source_of(phone), source_of(phone)
    refusing.check_elements = _raises(OpticsError(Code.E0205, message="Invalid region '1,2,3'."))
    for source in (refusing, missing):
        source.capture = _raises(OpticsError(Code.E0305, message="The camera does not see the screen."))
    screen = phone_screen(phone, ocr=True, sources=[refusing, missing])
    with pytest.raises(OpticsError) as caught:
        screen.assert_presence(["Search"], "Text", timeout=10, rule="any")
    assert caught.value.code == Code.E0205


def _screen_with_skipped_driver(*, secondary=True, independent=None):
    first, second = Mock(), Mock()
    first.read.side_effect = OpticsError(Code.E0106)
    drivers = InstanceFallback([first, second] if secondary else [first])
    if secondary:
        drivers.read()
    else:
        with pytest.raises(OpticsError):
            drivers.read()
    dead = PhoneSource(Phone([Node("Search", (10, 10))]), first)
    dead.locate = Mock(side_effect=OpticsError(Code.E0106))
    dead.check_elements = Mock(side_effect=OpticsError(Code.E0106))
    healthy = PhoneSource(Phone([Node("Search", (50, 50))]), second)
    if independent == "any driver":
        healthy.driver = first
        healthy.ACCEPTS_ANY_DRIVER = True
    elif independent == "no driver":
        healthy.driver = None
    sources = InstanceFallback([dead, healthy] if secondary else [dead])
    return StrategyManager(sources, None, None, driver=drivers), dead, healthy, drivers


@pytest.mark.parametrize("independent", [None, "any driver", "no driver"])
def test_lookup_skips_unavailable_driver_sources_but_keeps_independent_ones(independent):
    manager, dead, healthy, drivers = _screen_with_skipped_driver(independent=independent)
    result = next(manager.locate("Search"))
    assert result.strategy.element_source is healthy
    dead.locate.assert_not_called()
    assert manager.element_source.instances == [dead, healthy]
    dead.locate = Mock(return_value=Node("Search", (10, 10)))
    drivers.launch_app()
    assert next(manager.locate("Search")).strategy.element_source is dead


def test_assertion_skips_unavailable_driver_source():
    manager, dead, healthy, _ = _screen_with_skipped_driver()
    assert manager.assert_presence(["Search"], "Text", timeout=0)[3].element_source is healthy
    dead.check_elements.assert_not_called()


def test_all_skipped_driver_sources_raise_session_loss():
    manager, dead, _, _ = _screen_with_skipped_driver(secondary=False)
    results = manager.locate("Search")
    with pytest.raises(OpticsError) as caught:
        next(results)
    assert caught.value.code == Code.E0106
    dead.locate.assert_not_called()


def test_all_skipped_assertion_sources_raise_session_loss():
    manager, dead, _, _ = _screen_with_skipped_driver(secondary=False)
    with pytest.raises(OpticsError) as caught:
        manager.assert_presence(["Search"], "Text", timeout=0)
    assert caught.value.code == Code.E0106
    dead.check_elements.assert_not_called()
