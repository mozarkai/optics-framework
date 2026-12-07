"""Regression tests for Appium web-session screen-point bounding box conversion."""

from contextlib import nullcontext
from types import SimpleNamespace
from typing import Any

import cv2
import numpy as np
import pytest
from selenium.common.exceptions import InvalidSessionIdException

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.strategies import boxed_frame
from optics_framework.engines.elementsources.appium_find_element import AppiumFindElement
from optics_framework.engines.elementsources.appium_page_source import AppiumPageSource


class _FakeWebElement:
    def __init__(self, rect: dict[str, int], *, displayed: bool = True):
        self.rect = rect
        self._displayed = displayed

    def is_displayed(self) -> bool:
        return self._displayed


class _FakeMobileWebDriver:
    def __init__(
        self,
        elements: dict[tuple[str, str], _FakeWebElement],
        screen_rects: dict[int, dict[str, int] | Exception],
        *,
        is_web_page: bool = True,
        is_web_ui: bool = False,
        window_size: dict[str, int] | None = None,
        areas_error: Exception | None = None,
    ):
        self.driver = self
        self._elements = elements
        self._screen_rects = screen_rects
        self._is_web_page = is_web_page
        self._is_web_ui = is_web_ui
        self._window_size = window_size or {"width": 390, "height": 844}
        self._areas_error = areas_error
        self.rect_calls: list[Any] = []
        self.ui_helper = SimpleNamespace(
            find_xpath=lambda locator, strict=False: (locator, None),
            one_read=nullcontext,
        )

    def get_window_size(self) -> dict[str, int]:
        return dict(self._window_size)

    def native_ui_platform(self):
        return None if self._is_web_page else "ios"

    def is_web_page(self) -> bool:
        return self._is_web_page

    def is_web_ui(self) -> bool:
        return self._is_web_ui

    def find_element(self, by: str, value: str):
        return self._elements[(by, value)]

    def app_areas(self) -> list[dict[str, int]]:
        if self._areas_error is not None:
            raise self._areas_error
        return [{"x": 0, "y": 0, **self._window_size}]

    def web_element_screen_rect(self, element: Any) -> dict[str, int]:
        self.rect_calls.append(element)
        mapped = self._screen_rects[id(element)]
        if isinstance(mapped, Exception):
            raise mapped
        return mapped


def test_ios_web_find_element_converts_wide_css_rect_to_screen_points():
    # Button sits at CSS x=700 on a 980px desktop viewport, which maps onto x=279 on a 390pt iPhone.
    btn = _FakeWebElement({"x": 700, "y": 200, "width": 120, "height": 40})
    driver = _FakeMobileWebDriver(
        {("css selector", "#buy"): btn},
        {id(btn): {"x": 279, "y": 274, "width": 48, "height": 16}},
    )
    source = AppiumFindElement(driver)

    assert source.get_bbox_for_element(btn) == ((279, 274), (327, 290))
    assert source.get_element_bboxes(["css=#buy"]) == [((279, 274), (327, 290))]
    assert source.check_elements(["css=#buy"], visible=True) == [True]
    assert source.assert_elements_visible(["css=#buy"], timeout=0.5) is not None


def test_ios_web_page_source_converts_dom_element_bboxes_to_screen_points():
    btn = _FakeWebElement({"x": 700, "y": 200, "width": 120, "height": 40})
    driver = _FakeMobileWebDriver(
        {("xpath", "//button[@id='buy']"): btn},
        {id(btn): {"x": 279, "y": 274, "width": 48, "height": 16}},
    )
    source = AppiumPageSource(driver)

    assert source.get_bbox_for_element(btn) == ((279, 274), (327, 290))
    assert source.get_element_bboxes(["//button[@id='buy']"]) == [((279, 274), (327, 290))]


def test_ios_web_off_view_element_rejected_by_screen_rect_is_not_visible():
    hidden = _FakeWebElement({"x": 20, "y": 20, "width": 100, "height": 40})
    off_view = OpticsError(Code.E0201, message="Cannot place the web element: its centre is outside the web view.")
    driver = _FakeMobileWebDriver(
        {("css selector", "#behind-toolbar"): hidden},
        {id(hidden): off_view},
    )
    source = AppiumFindElement(driver)

    assert source.get_bbox_for_element(hidden) is None
    assert source.check_elements(["css=#behind-toolbar"], visible=True) == [False]


@pytest.mark.parametrize(("is_web_page", "is_web_ui"), [(True, True), (False, False)])
def test_tv_and_native_sessions_keep_direct_element_rect_without_web_transform(is_web_page, is_web_ui):
    el = _FakeWebElement({"x": 100, "y": 200, "width": 80, "height": 30})
    driver = _FakeMobileWebDriver(
        {("css selector", "#tile"): el, ("xpath", "//XCUIElementTypeButton"): el},
        {},
        is_web_page=is_web_page,
        is_web_ui=is_web_ui,
    )
    source = AppiumFindElement(driver)

    assert source.get_bbox_for_element(el) == ((100, 200), (180, 230))
    assert driver.rect_calls == []


@pytest.mark.parametrize("failure_target", ["rect", "app_areas"])
def test_dead_session_propagates_as_e0106_during_bounds_check(failure_target):
    el = _FakeWebElement({"x": 50, "y": 50, "width": 40, "height": 20})
    dead = InvalidSessionIdException("A session is either terminated or not started")
    screen_rects = {id(el): dead if failure_target == "rect" else {"x": 50, "y": 50, "width": 40, "height": 20}}
    driver = _FakeMobileWebDriver(
        {("css selector", "#btn"): el},
        screen_rects,
        areas_error=dead if failure_target == "app_areas" else None,
    )
    source = AppiumFindElement(driver)

    with pytest.raises(OpticsError) as exc_info:
        source.check_elements(["css=#btn"], visible=True)

    assert exc_info.value.code == Code.E0106


def test_ios_web_boxed_frame_annotates_at_screen_points_not_css_pixels():
    btn = _FakeWebElement({"x": 700, "y": 200, "width": 120, "height": 40})
    driver = _FakeMobileWebDriver(
        {("css selector", "#buy"): btn},
        {id(btn): {"x": 100, "y": 200, "width": 50, "height": 20}},
        window_size={"width": 390, "height": 844},
    )
    source = AppiumFindElement(driver)
    # 3x Retina screenshot (1170x2532) over 390x844 screen points -> box at x=300..450, y=600..660
    frame = np.zeros((2532, 1170, 3), dtype=np.uint8)

    annotated = boxed_frame(frame, source, lambda: [source.get_bbox_for_element(btn)])

    assert annotated is not None
    # CSS box edge at 3x would land at x=2100 (outside 1170); screen box draws on y=600, x=300..450.
    assert np.any(annotated[600, 300:450] != 0)
    assert not np.any(annotated[600, 500:1170] != 0)
    assert cv2.countNonZero(cv2.cvtColor(annotated, cv2.COLOR_BGR2GRAY)) > 0
