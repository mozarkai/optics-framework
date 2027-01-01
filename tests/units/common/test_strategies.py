"""StrategyManager on the fake phone: its element source, OCR engine and template matching are the ports."""
from types import SimpleNamespace

import pytest
from selenium.common.exceptions import InvalidSessionIdException, StaleElementReferenceException, WebDriverException

from optics_framework.common import keyword_outcome
from optics_framework.common.config_handler import Config, ConfigHandler
from optics_framework.common.error import Code, OpticsError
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

    def test_a_strict_screen_lists_labels_that_ocr_read_word_by_word_whole(self):
        phone = Phone([Node("Not", (50, 50)), Node("Paid", (62, 50))])
        source = TreeLess(phone, PhoneDriver(phone))
        source.driver.event_sdk = SimpleNamespace(config_handler=ConfigHandler(Config(strict_element_match=True)))
        screen = phone_screen(phone, ocr=True, sources=[source])
        assert [(row["text"], row["ocr_index"]) for row in screen.get_interactive_elements()] == [("Not Paid", 0)]


def _entry(text, x1, y1, x2, y2, kind="android.widget.TextView"):
    return {"text": text, "bounds": {"x1": x1, "y1": y1, "x2": x2, "y2": y2}, "extra": {"class": kind}}


class TestPictureTextRows:
    """OCR reads "Pay now" at (45, 45)-(55, 55)."""

    @pytest.mark.parametrize(("entry", "listed"), [
        pytest.param(_entry("Pay now", 44, 44, 56, 56), False, id="the page has it there"),
        pytest.param(_entry("PAY  NOW", 20, 40, 80, 60), False, id="a wider button has it, in capitals"),
        pytest.param(_entry("Pay naw", 44, 44, 56, 56), False, id="one letter read differently"),
        pytest.param(_entry("android.widget.ImageView", 20, 40, 80, 60), True, id="only the picture's class there"),
        pytest.param(_entry("Pay now", 45, 5, 55, 15), True, id="the page has it elsewhere"),
        pytest.param(_entry("Pay now or later", 0, 0, 100, 100, "android.webkit.WebView"), True, id="only the web view's title has it"),
    ])
    def test_only_text_the_page_does_not_give_there_is_listed(self, entry, listed):
        rows = phone_screen(Phone([Node("Pay now", (50, 50), ocr=True)]), ocr=True).picture_text_rows([entry])
        assert [row["text"] for row in rows] == (["Pay now"] if listed else [])

    @pytest.mark.parametrize(("on_page", "listed"), [("Pay ₹500", []), ("Pay ₹ 500.", []), ("Pay ₹1500", ["Pay ₹500"]), ("Pay ₹501", ["Pay ₹500"])])
    def test_another_amount_on_the_page_does_not_hide_the_one_in_the_picture(self, on_page, listed):
        screen = phone_screen(Phone([Node("Pay ₹500", (50, 50), ocr=True)]), ocr=True)
        assert [row["text"] for row in screen.picture_text_rows([_entry(on_page, 44, 44, 56, 56)])] == listed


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
