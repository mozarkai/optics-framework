"""Dead-session errors during get_element_bboxes must surface as OpticsError(E0106)."""
from types import SimpleNamespace

import pytest
from playwright.sync_api import Error as PlaywrightError
from selenium.common.exceptions import InvalidSessionIdException, NoSuchElementException

from optics_framework.common.error import Code, ElementNotFound, OpticsError
from optics_framework.engines.drivers import playwright_locator, selenium_locator
from optics_framework.engines.elementsources.appium_find_element import AppiumFindElement
from optics_framework.engines.elementsources.appium_page_source import AppiumPageSource
from optics_framework.engines.elementsources.playwright_find_element import PlaywrightFindElement
from optics_framework.engines.elementsources.selenium_find_element import SeleniumFindElement
from optics_framework.engines.elementsources.selenium_page_source import SeleniumPageSource


class _LiveWebElement:
    rect = {"x": 10, "y": 20, "width": 30, "height": 40}


class _DeadWebElement:
    def _boom(self):
        raise InvalidSessionIdException("invalid session id")

    @property
    def rect(self):
        return self._boom()

    @property
    def location(self):
        return self._boom()

    @property
    def size(self):
        return self._boom()


class _FakePlaywrightHandle:
    def __init__(self, rect=None, error=None):
        self._rect = rect
        self._error = error

    def evaluate_all(self, _script):
        if self._error is not None:
            raise self._error
        return self._rect


WEBELEMENT_SOURCES = [
    SeleniumPageSource,
    AppiumFindElement,
    AppiumPageSource,
]


@pytest.mark.parametrize("source_cls", WEBELEMENT_SOURCES)
@pytest.mark.parametrize("phase", ["locate", "bbox"])
def test_webelement_sources_raise_e0106_on_dead_session(monkeypatch, source_cls, phase):
    source = source_cls()

    def fake_locate(_element):
        if phase == "locate":
            raise InvalidSessionIdException("session deleted")
        return _DeadWebElement()

    monkeypatch.setattr(source, "locate", fake_locate)
    with pytest.raises(OpticsError) as exc_info:
        source.get_element_bboxes(["submit"])
    assert exc_info.value.code == Code.E0106


@pytest.mark.parametrize("source_cls", WEBELEMENT_SOURCES)
def test_webelement_sources_keep_none_for_missing_elements(monkeypatch, source_cls):
    source = source_cls()

    def fake_locate(element):
        if element == "missing":
            raise NoSuchElementException("no such element")
        return _LiveWebElement()

    monkeypatch.setattr(source, "locate", fake_locate)
    assert source.get_element_bboxes(["missing", "present"]) == [
        None,
        ((10, 20), (40, 60)),
    ]


@pytest.mark.parametrize("phase", ["locate", "bbox"])
def test_selenium_find_element_raises_e0106_on_dead_session(monkeypatch, phase):
    source = SeleniumFindElement(driver=object())

    def fake_find(_driver, _element):
        if phase == "locate":
            raise InvalidSessionIdException("session deleted")
        return _DeadWebElement()

    monkeypatch.setattr(selenium_locator, "find", fake_find)
    with pytest.raises(OpticsError) as exc_info:
        source.get_element_bboxes(["submit"])
    assert exc_info.value.code == Code.E0106


def test_selenium_find_element_keeps_none_for_missing_elements(monkeypatch):
    source = SeleniumFindElement(driver=object())

    def fake_find(_driver, element):
        if element == "missing":
            raise NoSuchElementException("no such element")
        return _LiveWebElement()

    monkeypatch.setattr(selenium_locator, "find", fake_find)
    assert source.get_element_bboxes(["missing", "present"]) == [
        None,
        ((10, 20), (40, 60)),
    ]


@pytest.mark.parametrize("phase", ["locate", "bbox"])
def test_playwright_find_element_raises_e0106_on_dead_session(monkeypatch, phase):
    driver = SimpleNamespace(page=object(), run=lambda value: value)
    source = PlaywrightFindElement(driver=driver)
    closed = PlaywrightError("Target page, context or browser has been closed")

    def fake_find(_driver, _element, exact=False):
        if phase == "locate":
            raise closed
        return _FakePlaywrightHandle(error=closed)

    monkeypatch.setattr(playwright_locator, "find", fake_find)
    with pytest.raises(OpticsError) as exc_info:
        source.get_element_bboxes(["submit"])
    assert exc_info.value.code == Code.E0106


def test_playwright_find_element_keeps_none_for_missing_elements(monkeypatch):
    driver = SimpleNamespace(page=object(), run=lambda value: value)
    source = PlaywrightFindElement(driver=driver)

    def fake_find(_driver, element, exact=False):
        if element == "missing":
            raise ElementNotFound("missing")
        return _FakePlaywrightHandle(rect=[10, 20, 30, 40])

    monkeypatch.setattr(playwright_locator, "find", fake_find)
    assert source.get_element_bboxes(["present", "missing", "present"]) == [
        ((10, 20), (40, 60)),
        None,
        ((10, 20), (40, 60)),
    ]
