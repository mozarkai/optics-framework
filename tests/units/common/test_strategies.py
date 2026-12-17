"""StrategyManager on the fake phone: its element source, OCR engine and template matching are the ports."""
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from selenium.common.exceptions import InvalidSessionIdException, StaleElementReferenceException, WebDriverException

from optics_framework.common import fallback, keyword_outcome
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.strategies import StrategyManager
from optics_framework.engines.elementsources.appium_web import AppiumWeb
from optics_framework.engines.elementsources.appium_find_element import AppiumFindElement
from tests.units.fakes import Node, Phone, PhoneDriver, PhoneSource, phone_screen

import optics_framework.engines.drivers.appium  # noqa: F401


def source_of(phone):
    return PhoneSource(phone, PhoneDriver(phone))


class TestLocate:

    @pytest.mark.parametrize(("values", "engine"), [
        (["Old", "Submit"], "OCR"),
        (["old.png", "submit.png"], "Image"),
    ])
    def test_camera_rescue_names_the_missing_text_or_template(self, values, engine):
        phone = Phone([Node("Submit", (50, 50), ocr=True, image="submit.png")])
        screen = phone_screen(phone, ocr=True, images=True)
        with keyword_outcome.capture() as outcome:
            found = fallback.run([values], lambda combo: next(screen.locate(combo[0])), "press_element")
        assert found.value == (50, 50)
        assert outcome.strategy == engine
        use, = outcome.locators
        assert (use.locator, use.missed[0].locator) == (values[1], values[0])

    def test_a_hidden_appium_web_target_is_reported_after_the_source_was_found(self, fake_time):
        web = SimpleNamespace(
            find_elements=lambda _by, query: [SimpleNamespace(is_displayed=lambda: query != "#hidden")],
            execute_script=lambda *_: ["Card", True, True, None],
        )
        driver = SimpleNamespace(
            native_ui_platform=lambda: "android", web_context=lambda *_: nullcontext(web),
            web_element_screen_rect=lambda _: {"x": 10, "y": 10, "width": 30, "height": 30},
        )
        screen = StrategyManager(AppiumWeb(driver), None, None)

        def locate_pair(combo):
            return [next(screen.locate(value)).value for value in combo]

        with keyword_outcome.capture() as outcome:
            points = fallback.run([["css=#card", "css=#other"], ["css=#hidden", "css=#bin"]], locate_pair, "drag_element")
        assert len(points) == 2
        assert [(use.locator, [m.locator for m in use.missed]) for use in outcome.locators] == [
            ("css=#card", []), ("css=#bin", ["css=#hidden"]),
        ]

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
