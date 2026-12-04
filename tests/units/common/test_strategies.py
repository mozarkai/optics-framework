"""StrategyManager on the fake phone: its element source, OCR engine and template matching are the ports."""
from contextvars import ContextVar
import threading
import pytest
from selenium.common.exceptions import InvalidSessionIdException, StaleElementReferenceException, WebDriverException

from optics_framework.common import keyword_outcome
from optics_framework.common.elementsource_interface import ElementSourceInterface
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.strategies import StrategyManager
from optics_framework.engines.elementsources.appium_find_element import AppiumFindElement
from tests.units.fakes import Node, Phone, PhoneDriver, PhoneImages, PhoneOCR, PhoneSource, phone_screen

import optics_framework.engines.drivers.appium  # noqa: F401


def source_of(phone):
    return PhoneSource(phone, PhoneDriver(phone))


class TestLocate:
    def test_an_image_is_found_by_template_matching(self):
        screen = phone_screen(Phone([Node("", (50, 60), image="button.png")]), images=True)
        assert [(type(r.strategy).__name__, r.value) for r in screen.locate("button.png")] == [
            ("ImageDetectionStrategy", (50, 60))]

    def test_a_source_whose_code_cannot_be_read_is_still_asked(self):
        built = {}
        exec("class NoSourceFile(PhoneSource):\n    def locate(self, element, index=None):\n"
             "        return PhoneSource.locate(self, element, index)", {"PhoneSource": PhoneSource}, built)
        phone = Phone([Node("Submit", (50, 50))])
        screen = phone_screen(phone, sources=[built["NoSourceFile"](phone, PhoneDriver(phone))])
        assert [r.value.text for r in screen.locate("Submit")] == ["Submit"]

    @pytest.mark.parametrize("element", ["Submit", "submit.png"])
    def test_a_miss_records_no_time_for_a_vision_strategy_with_no_engine(self, element):
        results = phone_screen(Phone([])).locate(element)
        with keyword_outcome.capture() as outcome, pytest.raises(OpticsError):
            list(results)
        assert not {"OCR", "Image"} & set(outcome.lookup_s)


class TestAssertVisibility:
    def test_a_text_only_element_is_read_by_ocr(self, fake_time):
        passed, _, _ = phone_screen(Phone([Node("Submit", (50, 50))]), ocr=True).assert_visibility(
            ["TEXT_ONLY:Submit"], "Text", timeout=1, rule="any")
        assert passed is True

    def test_a_text_only_element_is_not_looked_up_in_the_element_tree(self, fake_time):
        phone = Phone([Node("Submit", (50, 50))])
        screen = phone_screen(phone)
        with pytest.raises(OpticsError) as caught:
            screen.assert_visibility(["TEXT_ONLY:Submit"], "Text", timeout=1, rule="any")
        assert caught.value.code == Code.E0201
        assert phone.lookups == []


class TestAssertPresence:
    def test_a_miss_without_ocr_says_ocr_is_off(self):
        screen = phone_screen(Phone([]))
        with pytest.raises(OpticsError) as caught:
            screen.assert_presence(["Submit"], "Text", timeout=0, rule="any")
        assert (caught.value.code, caught.value.summary) == (Code.E0201, "'Submit' is not on the screen.")
        assert "OCR is off" in caught.value.hint

    def test_a_presence_assertion_records_time_for_each_strategy_it_tries(self, fake_time):
        screen = phone_screen(Phone([Node("Submit", (50, 50), ocr=True)]), ocr=True)
        with keyword_outcome.capture() as outcome:
            screen.assert_presence(["Submit"], "Text", timeout=1, rule="any")
        assert set(outcome.lookup_s) == {"Text", "OCR"}
        assert all(seconds > 0 for seconds in outcome.lookup_s.values())


class WaitOnly(PhoneSource):
    """A source that can only wait for elements, so an assertion round asks it through the default one-look check."""

    check_elements = ElementSourceInterface.check_elements

    def assert_elements(self, elements, timeout=30, rule="any"):
        if not any(self.phone.find(element) for element in elements):
            raise TimeoutError(elements)


def wait_only_screen():
    phone = Phone([Node("Submit", (50, 50))])
    return phone_screen(phone, sources=[WaitOnly(phone, PhoneDriver(phone))])


class TestWaitOnlySource:
    def test_one_shown_element_is_enough_for_any(self, fake_time):
        assert wait_only_screen().assert_presence(["Missing", "Submit"], "Text", timeout=1, rule="any")[0] is True

    def test_a_missing_element_fails_all(self, fake_time):
        screen = wait_only_screen()
        with pytest.raises(OpticsError) as caught:
            screen.assert_presence(["Missing", "Submit"], "Text", timeout=1, rule="all")
        assert caught.value.code == Code.E0201


class TreeLess(PhoneSource):
    """A source with a page source that cannot list the screen's elements, as AppiumFindElement."""

    def get_interactive_elements(self, filter_config=None, compact=False):
        raise NotImplementedError("does not list elements")


class TestGetInteractiveElements:
    def test_a_source_that_cannot_list_them_is_not_asked(self):
        phone = Phone([Node("Submit", (50, 50))])
        screen = phone_screen(phone, sources=[TreeLess(phone, PhoneDriver(phone))])
        with pytest.raises(OpticsError) as caught:
            screen.get_interactive_elements()
        assert str(caught.value) == "E0202: Could not list the elements on the screen"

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
        passed, _, frame = manager.assert_presence(["//button[@name='% CPU']"], "XPath", timeout=1, rule="any")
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


class TestConcurrentLocate:
    def test_worker_inherits_calling_context(self):
        phone = Phone([Node("Submit", (50, 50))])
        request_context = ContextVar("request_context")
        worker_entered = threading.Event()
        observed_values = []

        class ContextSource(PhoneSource):
            def locate(self, element, index=None):
                worker_entered.set()
                observed_values.append(request_context.get())
                return super().locate(element, index)

        manager = StrategyManager(
            InstanceFallback([ContextSource(phone, PhoneDriver(phone))]),
            InstanceFallback([PhoneOCR(phone)]),
            None,
            concurrent_locate=True,
        )
        token = request_context.set("caller-value")
        try:
            list(manager.locate("Submit"))
        finally:
            request_context.reset(token)

        assert worker_entered.wait(timeout=5)
        assert observed_values == ["caller-value"]

    def test_default_mode_is_sequential_and_skips_ocr_after_tree_hit(self):
        phone = Phone([Node("Submit", (50, 50))])
        ocr_calls = []

        class CountingOCR(PhoneOCR):
            def detect_text(self, input_data):
                ocr_calls.append(input_data)
                return super().detect_text(input_data)

        manager = StrategyManager(
            InstanceFallback([PhoneSource(phone, PhoneDriver(phone))]),
            InstanceFallback([CountingOCR(phone)]),
            None,
        )
        assert manager.concurrent_locate is False
        first = next(manager.locate("Submit"))
        assert type(first.strategy).__name__ == "TextElementStrategy"
        assert ocr_calls == []

    def test_overlapping_vision_and_driver_lookup_uses_single_pre_capture(self):
        phone = Phone([Node("Submit", (50, 50))])
        driver = PhoneDriver(phone)
        barrier = threading.Barrier(2, timeout=5)

        class BarrierSource(PhoneSource):
            def locate(self, element, index=None):
                barrier.wait()
                return super().locate(element, index)

        class BarrierOCR(PhoneOCR):
            def detect_text(self, input_data):
                barrier.wait()
                return super().detect_text(input_data)

        manager = StrategyManager(
            InstanceFallback([BarrierSource(phone, driver)]),
            InstanceFallback([BarrierOCR(phone)]),
            None,
            concurrent_locate=True,
        )
        results = list(manager.locate("Submit"))
        assert {type(r.strategy).__name__ for r in results} == {"TextElementStrategy", "TextDetectionStrategy"}
        assert phone.captures == 1

    def test_faster_ocr_result_is_yielded_before_slower_tree_result(self):
        phone = Phone([Node("Submit", (50, 50))])
        allow_tree = threading.Event()

        class SlowSource(PhoneSource):
            def locate(self, element, index=None):
                assert allow_tree.wait(timeout=5)
                return super().locate(element, index)

        manager = StrategyManager(
            InstanceFallback([SlowSource(phone, PhoneDriver(phone))]),
            InstanceFallback([PhoneOCR(phone)]),
            None,
            concurrent_locate=True,
        )
        gen = manager.locate("Submit")
        try:
            first = next(gen)
            assert type(first.strategy).__name__ == "TextDetectionStrategy"
            assert first.value == (50, 50)
            allow_tree.set()
            second = next(gen)
            assert type(second.strategy).__name__ == "TextElementStrategy"
            assert second.value.text == "Submit"
        finally:
            allow_tree.set()
            gen.close()

    def test_driver_calls_are_serialized_on_same_session_while_ocr_overlaps(self):
        phone = Phone([Node("Submit", (50, 50))])
        driver = PhoneDriver(phone)
        active_driver_calls = 0
        overlap_detected = False
        driver_lock_check = threading.Lock()
        tree_entered = threading.Event()
        ocr_running = threading.Event()

        def enter_driver():
            nonlocal active_driver_calls, overlap_detected
            with driver_lock_check:
                active_driver_calls += 1
                if active_driver_calls > 1:
                    overlap_detected = True

        def exit_driver():
            nonlocal active_driver_calls
            with driver_lock_check:
                active_driver_calls -= 1

        orig_get_window_size = driver.get_window_size

        def tracked_window_size():
            enter_driver()
            try:
                return orig_get_window_size()
            finally:
                exit_driver()

        driver.get_window_size = tracked_window_size

        class GatedSource(PhoneSource):
            def locate(self, element, index=None):
                enter_driver()
                try:
                    tree_entered.set()
                    assert ocr_running.wait(timeout=5)
                    return super().locate(element, index)
                finally:
                    exit_driver()

        class OverlappingOCR(PhoneOCR):
            def detect_text(self, input_data):
                assert tree_entered.wait(timeout=5)
                ocr_running.set()
                return super().detect_text(input_data)

        manager = StrategyManager(
            InstanceFallback([GatedSource(phone, driver)]),
            InstanceFallback([OverlappingOCR(phone)]),
            None,
            concurrent_locate=True,
        )
        results = list(manager.locate("Submit"))
        assert len(results) == 2
        assert overlap_detected is False

    def test_strategy_exception_falls_back_to_other_strategy(self):
        phone = Phone([Node("Submit", (50, 50))])

        class FailingSource(PhoneSource):
            def locate(self, element, index=None):
                raise RuntimeError("tree lookup crashed")

        manager = StrategyManager(
            InstanceFallback([FailingSource(phone, PhoneDriver(phone))]),
            InstanceFallback([PhoneOCR(phone)]),
            None,
            concurrent_locate=True,
        )
        results = list(manager.locate("Submit"))
        assert [(type(r.strategy).__name__, r.value) for r in results] == [("TextDetectionStrategy", (50, 50))]

    def test_all_strategies_failing_raises_e0201(self):
        phone = Phone([Node("Other", (10, 10))])
        manager = StrategyManager(
            InstanceFallback([PhoneSource(phone, PhoneDriver(phone))]),
            InstanceFallback([PhoneOCR(phone)]),
            None,
            concurrent_locate=True,
        )
        gen = manager.locate("Missing")
        with pytest.raises(OpticsError) as caught:
            list(gen)
        assert caught.value.code == Code.E0201

    def test_dead_session_raises_e0106(self):
        phone = Phone([Node("Submit", (50, 50))])
        phone.gone = True
        manager = StrategyManager(
            InstanceFallback([PhoneSource(phone, PhoneDriver(phone))]),
            InstanceFallback([PhoneOCR(phone)]),
            None,
            concurrent_locate=True,
        )
        gen = manager.locate("Submit")
        with pytest.raises(OpticsError) as caught:
            list(gen)
        assert caught.value.code == Code.E0106

    def test_generator_close_cancels_pending_without_blocking_on_slow_task(self):
        phone = Phone([Node("Submit", (50, 50))])
        release_slow = threading.Event()
        slow_returned = threading.Event()

        class SlowSource(PhoneSource):
            def locate(self, element, index=None):
                release_slow.wait(timeout=5)
                slow_returned.set()
                return super().locate(element, index)

        manager = StrategyManager(
            InstanceFallback([SlowSource(phone, PhoneDriver(phone))]),
            InstanceFallback([PhoneOCR(phone)]),
            None,
            concurrent_locate=True,
        )
        gen = manager.locate("Submit")
        first = next(gen)
        assert type(first.strategy).__name__ == "TextDetectionStrategy"
        gen.close()
        assert not slow_returned.is_set()
        release_slow.set()
        assert slow_returned.wait(timeout=5)

    def test_aoi_and_index_in_concurrent_mode(self):
        phone = Phone([
            Node("Field", (5, 50)),
            Node("Field", (50, 20)),
            Node("Field", (50, 80)),
        ])

        class CropAwareOCR(PhoneOCR):
            def detect_text(self, input_data):
                # Crop for aoi_x=20..100 has width 80; only the nodes with x >= 20 belong inside it.
                assert input_data.shape[:2] == (100, 80)
                in_crop = [n for n in self.phone.shown() if n.at[0] >= 20]
                lines = [
                    ([(n.at[0] - 25, n.at[1] - 5), (n.at[0] - 15, n.at[1] - 5), (n.at[0] - 15, n.at[1] + 5), (n.at[0] - 25, n.at[1] + 5)], n.text, 0.9)
                    for n in in_crop
                ]
                return "Field", lines

        manager = StrategyManager(
            InstanceFallback([PhoneSource(phone, PhoneDriver(phone))]),
            InstanceFallback([CropAwareOCR(phone)]),
            None,
            concurrent_locate=True,
        )
        results = list(manager.locate("Field", aoi_x=20, aoi_y=0, aoi_width=80, aoi_height=100, index=1))
        assert len(results) == 2
        ocr_results = [r for r in results if type(r.strategy).__name__ == "TextDetectionStrategy"]
        assert len(ocr_results) == 1
        assert ocr_results[0].value == (50, 80)

    def test_concurrent_image_matching_with_pre_captured_frame(self):
        phone = Phone([Node("", (40, 70), image="pay.png")])
        manager = StrategyManager(
            InstanceFallback([PhoneSource(phone, PhoneDriver(phone))]),
            None,
            InstanceFallback([PhoneImages(phone)]),
            concurrent_locate=True,
        )
        results = list(manager.locate("pay.png"))
        assert [(type(r.strategy).__name__, r.value) for r in results] == [("ImageDetectionStrategy", (40, 70))]
