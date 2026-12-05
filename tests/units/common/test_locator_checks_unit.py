"""Unit tests for locator reliability checks, screen variation undo, and snapshot window bounds."""
from __future__ import annotations

import numpy as np
import pytest
from pydantic import ValidationError

from optics_framework.common import locator_checks, locator_routes
from optics_framework.common.driver_interface import ScreenChange
from optics_framework.common.elementsource_interface import ElementSourceInterface
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.screen_snapshot import REDACTED, RefTable
from optics_framework.common.strategies import StrategyManager, TextDetectionStrategy, TextElementStrategy, XPathStrategy
from optics_framework.engines.drivers.playwright import Playwright


class _StubSource(ElementSourceInterface):
    def __init__(self, *, counts: dict[str, int | None] | None = None, boxes: dict[str, tuple] | None = None, can: bool = True) -> None:
        self._counts = counts or {}
        self._boxes = boxes or {}
        self._can = can
        self.locate_calls: list[str] = []

    def capture(self):
        return np.zeros((100, 100, 3), dtype=np.uint8)

    def get_page_source(self):
        return "", ""

    def get_interactive_elements(self, filter_config=None):
        return []

    def can_locate(self, element: str) -> bool:
        return self._can

    def count(self, element: str) -> int | None:
        return self._counts.get(element)

    def locate(self, element: str, index: int | None = None):
        self.locate_calls.append(element)
        return element if element in self._boxes else None

    def get_bbox_for_element(self, element):
        return self._boxes.get(element)

    def locate_using_index(self):
        return None

    def assert_elements(self, elements, timeout=30, rule="any"):
        return None


def _stub_target(label: str = "Pay now") -> locator_checks.Target:
    row = {"label": label, "bounds": [10, 10, 110, 50], "extra": {"tag": "button", "data-qa": "pay"}}
    return locator_checks.Target(row=row, box=(10, 10, 110, 50), label=label, cls="button", secret=False)


def test_report_order_ranks_unique_over_many_when_a_look_is_not_checked():
    target = _stub_target()
    looks = [locator_checks.Look("now", ran=True), locator_checks.Look("scroll", ran=False, why="out of time")]
    candidates = [
        locator_checks.Candidate("xpath=//button[1]", locator_checks.Kind.POSITION),
        locator_checks.Candidate('xpath=//button[@data-qa="pay"]', locator_checks.Kind.DATA),
    ]
    results = [
        [locator_checks.Result("now", 3, locator_checks.Found.SAME), locator_checks.Result("scroll", None, locator_checks.Found.NOT_CHECKED, "out of time")],
        [locator_checks.Result("now", 1, locator_checks.Found.SAME), locator_checks.Result("scroll", None, locator_checks.Found.NOT_CHECKED, "out of time")],
    ]
    report = locator_checks.Report(target=target, looks=looks, candidates=candidates, results=results)
    assert report.order() == [1, 0]


def test_measure_skips_vary_after_deadline_and_marks_not_checked():
    target = _stub_target()
    candidates = [locator_checks.Candidate("Pay now", locator_checks.Kind.TEXT)]
    looks = [locator_checks.Look("now"), locator_checks.Look("scroll", ScreenChange.SCROLL)]
    varied: list[ScreenChange] = []

    def vary(change, size):
        varied.append(change)
        return lambda: None

    ticks = iter([10.0, 10.0, 15.0])
    screen = locator_checks.Screen(
        count=lambda _: 1,
        hit=lambda _: (10, 10, 110, 50),
        vary=vary,
    )
    report = locator_checks.measure(screen, target, candidates, looks, timeout_s=2.0, clock=lambda: next(ticks), deadline=12.0)

    assert varied == []
    assert [look.ran for look in report.looks] == [True, False]
    assert report.looks[1].why == "out of time"
    assert report.results[0][1].found is locator_checks.Found.NOT_CHECKED
    assert report.results[0][1].why == "out of time"


def test_measure_preserves_primary_error_when_undo_also_raises():
    target = _stub_target()
    candidates = [locator_checks.Candidate("Pay now", locator_checks.Kind.TEXT)]
    looks = [locator_checks.Look("scroll", ScreenChange.SCROLL)]

    def broken_undo():
        raise RuntimeError("page closed during undo")

    def boom(_locator):
        raise OpticsError(Code.E0106, message="session dropped")

    screen = locator_checks.Screen(
        count=lambda _: 1,
        hit=boom,
        vary=lambda _change, _size: broken_undo,
        read=boom,
    )
    with pytest.raises(OpticsError) as exc_info:
        locator_checks.measure(screen, target, candidates, looks, timeout_s=5.0)
    assert exc_info.value.code == Code.E0106


def test_read_locator_falls_back_across_sources_and_ocr():
    src1 = _StubSource(counts={"css=.btn": 0, "xpath=//missing": 0}, boxes={})
    src2 = _StubSource(counts={}, boxes={"css=.btn": ((10, 20), (50, 40))})
    fallback = InstanceFallback([src1, src2])
    manager = StrategyManager(element_source=fallback, text_detection=None, image_detection=None)
    manager.locator_strategies = [XPathStrategy(src1), TextElementStrategy(src1), TextElementStrategy(src2)]

    # Source 1 reports 0 matches, source 2 cannot count (None) and finds the element -> fallback must not short-circuit.
    count, hit = locator_checks.read_locator(manager, "css=.btn")
    assert count is None
    assert hit == (10, 20, 50, 40)

    # Every applicable source reports 0 matches and there is no OCR -> short-circuits without calling locate().
    assert locator_checks.read_locator(manager, "xpath=//missing") == (0, None)
    assert "xpath=//missing" not in src1.locate_calls
    assert "xpath=//missing" not in src2.locate_calls

    # Add an OCR reader: Text locator with count=0 on DOM must still fall through to OCR.
    class _StubOCR:
        def find_element(self, _screenshot, _text, index=0, strict=False):
            return ("OCR Label", (77, 88), None)

    src1._counts["OCR Label"] = 0
    manager.locator_strategies.append(TextDetectionStrategy(src1, _StubOCR(), manager))
    assert locator_checks.read_locator(manager, "OCR Label") == (None, (77, 88, 77, 88))


def test_target_at_redacts_native_password_ios_secure_and_secret_names():
    rows = [
        {"bounds": [0, 0, 100, 40], "text": "9999", "extra": {"password": "true"}},
        {"bounds": [0, 50, 100, 90], "cls": "XCUIElementTypeSecureTextField", "label": "abc"},
        {"bounds": [0, 100, 100, 140], "text": "123456", "extra": {"resource-id": "com.app:id/otp_input"}},
        {"bounds": [0, 150, 100, 190], "cls": "button", "label": "Checkout", "extra": {"tag": "button"}},
    ]
    for y in (20, 70, 120):
        target = locator_checks.target_at(rows, (50, y))
        assert target is not None
        assert target.secret is True
        assert target.label == REDACTED

    normal = locator_checks.target_at(rows, (50, 170))
    assert normal is not None
    assert normal.secret is False
    assert normal.label == "Checkout"


def test_candidates_and_kind_classification_for_native_and_web_rows():
    native_row = {
        "bounds": [0, 0, 200, 50],
        "cls": "android.widget.Button",
        "class": "android.widget.Button",
        "label": "Continue",
        "extra": {
            "bounds": "[0,0][200,50]",
            "clickable": "true",
            "index": "2",
            "package": "com.example",
            "password": "false",
            "resource-id": "com.example:id/next_btn",
            "content-desc": "Next step",
        },
    }
    native_target = locator_checks.target_at([native_row], (10, 10))
    assert native_target is not None
    native_cands = locator_checks.candidates_for(native_target, saved=[
        "id:login",
        "id=login2",
        'xpath=//*[@resource-id="com.example:id/next_btn"]',
        'xpath=//android.widget.Button[@text="Continue"]',
        'xpath=//button[@data-qa="Continue"]',
        "Continue",
    ])
    by_loc = {c.locator: c.kind for c in native_cands}
    assert by_loc["id:login"] is locator_checks.Kind.ID
    assert by_loc["id=login2"] is locator_checks.Kind.ID
    assert by_loc['xpath=//*[@resource-id="com.example:id/next_btn"]'] is locator_checks.Kind.ID
    assert by_loc['xpath=//android.widget.Button[@text="Continue"]'] is locator_checks.Kind.TEXT
    assert by_loc['xpath=//button[@data-qa="Continue"]'] is locator_checks.Kind.DATA
    assert by_loc["Continue"] is locator_checks.Kind.TEXT
    # Native layout/state attrs and normalize-space() XPath must not be generated for native rows.
    assert not any("@clickable=" in c.locator or "@bounds=" in c.locator or "normalize-space()" in c.locator for c in native_cands)

    # Empty label still classifies plain text locator as TEXT.
    assert locator_checks._kind_of("Submit", "") is locator_checks.Kind.TEXT


def test_screen_of_routes_vary_screen_to_active_instance_only():
    calls: list[tuple[str, ScreenChange]] = []

    class _Driver:
        def __init__(self, name: str) -> None:
            self.name = name

        def vary_screen(self, change: ScreenChange, _size=None):
            calls.append((self.name, change))
            return lambda: None

    d1, d2 = _Driver("first"), _Driver("second")
    fallback = InstanceFallback([d1, d2])
    fallback.current_instance = d2
    manager = StrategyManager(element_source=_StubSource(), text_detection=None, image_detection=None)

    locator_checks.screen_of(manager, fallback).vary(ScreenChange.SCROLL, None)
    assert calls == [("second", ScreenChange.SCROLL)]
    assert fallback.active_instance is d2

    with pytest.raises(OpticsError) as exc_info:
        locator_checks.screen_of(manager, InstanceFallback([])).vary(ScreenChange.SCROLL, None)
    assert exc_info.value.code == Code.E0101


def test_locator_check_models_bound_looks_and_viewport_dimensions():
    with pytest.raises(ValidationError):
        locator_routes.LookSpec(name="viewport", size=(7681, 800))
    with pytest.raises(ValidationError):
        locator_routes.LocatorCheck(locator="Pay now", looks=["reread"] * 17)


def test_ref_table_preserves_unscaled_window_bounds():
    table = RefTable()
    snap = table.snapshot([
        {"label": "OK", "act": ["tap"], "bounds": [20, 40, 120, 80], "window_bounds": [10, 20, 60, 40]},
    ])
    row = snap.rows[0]
    assert row.bounds == (20, 40, 120, 80)
    assert row.window_bounds == (10, 20, 60, 40)


def test_playwright_scroll_at_bottom_and_color_scheme_restore_contracts():
    eval_calls: list[tuple[str, object]] = []
    media_calls: list[str] = []
    mouse_calls: list[tuple[int, int]] = []

    class _FakeMouse:
        async def wheel(self, dx: int, dy: int):
            mouse_calls.append((dx, dy))

    class _FakePage:
        viewport_size = {"width": 1280, "height": 720}
        mouse = _FakeMouse()

        async def evaluate(self, script: str, arg=None):
            eval_calls.append((script, arg))
            if "scrollHeight" in script:
                return [0, 1000, 600, 1000]  # already at bottom (y >= max_y)
            if "prefers-color-scheme: dark" in script:
                return False
            return None

        async def emulate_media(self, *, color_scheme: str):
            media_calls.append(color_scheme)

    driver = Playwright({"capabilities": {"settle_timeout_ms": 0}})
    driver.page = _FakePage()  # type: ignore[assignment]

    undo_scroll = driver.vary_screen(ScreenChange.SCROLL)
    # Scrolled up (-600) since page was at the bottom.
    assert mouse_calls == [(0, -600)]
    undo_scroll()
    assert any("scrollTo" in script and arg == [0, 1000] for script, arg in eval_calls)

    undo_color = driver.vary_screen(ScreenChange.COLOR_SCHEME)
    undo_color()
    assert media_calls == ["dark", "light"]


def test_locator_routes_target_propagates_session_dead():
    class _DeadManager:
        locator_strategies = []
        element_source = InstanceFallback([])

        def locate(self, _locator):
            raise OpticsError(Code.E0106, message="session dropped")

    body = locator_routes.LocatorCheck(locator="Pay now")
    with pytest.raises(OpticsError) as exc_info:
        locator_routes._target(_DeadManager(), [], body, [])
    assert exc_info.value.code == Code.E0106
