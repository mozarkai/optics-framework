import numpy as np
import inspect
from types import SimpleNamespace

from optics_framework.common.models import ElementData
from optics_framework.common.runner.test_runnner import run_step
from optics_framework.optics import Optics
from tests.units.fakes import Node, Phone, phone_keywords


def _appium_verifier(tmp_path, screenshot_size=(100, 100), window_size=(100, 100)):
    phone = Phone([Node("First", (10, 20)), Node("Second", (30, 40))])
    verifier = phone_keywords(phone, tmp_path).verifier
    source = verifier.element_source.active_instance
    source.REQUIRED_DRIVER_TYPE = "appium"
    calls = {"window": 0}

    def capture():
        phone.captures += 1
        return np.full((*reversed(screenshot_size), 3), 255, dtype=np.uint8)

    def get_window_size():
        calls["window"] += 1
        return {"width": window_size[0], "height": window_size[1]}

    source.capture = capture
    source.driver.get_window_size = get_window_size
    return verifier, phone, calls


class TestInteractiveBoundsScaling:
    def test_default_scales_ios_bounds_into_screenshot_pixels(self, tmp_path):
        verifier, phone, calls = _appium_verifier(
            tmp_path, screenshot_size=(750, 1624), window_size=(375, 812)
        )

        elements = verifier.get_interactive_elements()

        assert phone.captures == 1
        assert calls["window"] == 1
        assert elements[0]["bounds"] == {"x1": 10, "y1": 30, "x2": 30, "y2": 50}

    def test_default_keeps_android_bounds_when_coordinate_spaces_match(self, tmp_path):
        verifier, phone, calls = _appium_verifier(tmp_path)

        elements = verifier.get_interactive_elements()

        assert phone.captures == 1
        assert calls["window"] == 1
        assert elements[0]["bounds"] == {"x1": 5, "y1": 15, "x2": 15, "y2": 25}

    def test_unscaled_bounds_skip_scaling_round_trips_and_preserve_content(
        self, tmp_path
    ):
        verifier, phone, calls = _appium_verifier(
            tmp_path, screenshot_size=(750, 1624), window_size=(375, 812)
        )

        unscaled = verifier.get_interactive_elements(scale_bounds=False)

        assert phone.captures == 0
        assert calls["window"] == 0
        assert [(el["text"], el["xpath"]) for el in unscaled] == [
            ("First", "//*[@text='First']"),
            ("Second", "//*[@text='Second']"),
        ]
        assert unscaled[0]["bounds"] == {"x1": 5, "y1": 15, "x2": 15, "y2": 25}

    def test_non_appium_sources_do_not_capture_or_query_window(self, tmp_path):
        phone = Phone([Node("First", (10, 20))])
        verifier = phone_keywords(phone, tmp_path).verifier
        source = verifier.element_source.active_instance
        calls = {"window": 0}
        source.driver.get_window_size = lambda: calls.__setitem__(
            "window", calls["window"] + 1
        )

        elements = verifier.get_interactive_elements()

        assert phone.captures == 0
        assert calls["window"] == 0
        assert elements[0]["text"] == "First"

    def test_compact_mode_preserves_content_and_skips_unneeded_scaling_io(self, tmp_path):
        verifier, phone, calls = _appium_verifier(
            tmp_path, screenshot_size=(750, 1624), window_size=(375, 812)
        )

        scaled = verifier.get_interactive_elements(compact=True)
        unscaled = verifier.get_interactive_elements(compact=True, scale_bounds=False)

        assert phone.captures == 1
        assert calls["window"] == 1
        assert [{k: v for k, v in element.items() if k != "bounds"} for element in scaled] == [
            {k: v for k, v in element.items() if k != "bounds"} for element in unscaled
        ]
        assert scaled[0]["bounds"] == {"x1": 10, "y1": 30, "x2": 30, "y2": 50}
        assert unscaled[0]["bounds"] == {"x1": 5, "y1": 15, "x2": 15, "y2": 25}

    def test_ocr_source_still_captures_when_scaling_is_disabled(self, tmp_path):
        phone = Phone([Node("OCR", (10, 20), ocr=True)])
        verifier = phone_keywords(phone, tmp_path, ocr=True, camera=True).verifier

        elements = verifier.get_interactive_elements(scale_bounds=False)

        assert phone.captures == 1
        assert elements[0]["text"] == "OCR"


class TestInteractiveElementCompatibility:
    def test_sdk_positional_scale_bounds_is_forwarded(self):
        calls = []
        optics = Optics()
        optics.verifier = SimpleNamespace(
            get_interactive_elements=lambda filter_config, compact, scale_bounds: (
                calls.append((filter_config, compact, scale_bounds))
            )
        )

        optics.get_interactive_elements(["buttons"], True, False)

        assert calls == [(["buttons"], True, False)]

    def test_sdk_forwards_scale_bounds_by_name(self):
        calls = []
        optics = Optics()
        optics.verifier = SimpleNamespace(
            get_interactive_elements=lambda filter_config, compact, scale_bounds: (
                calls.append((filter_config, compact, scale_bounds))
            )
        )

        optics.get_interactive_elements(scale_bounds=False)

        assert calls == [(None, False, False)]

    def test_registered_keyword_keeps_store_as_and_binds_scale_bounds(self, tmp_path):
        phone = Phone([Node("First", (10, 20))])
        keywords = phone_keywords(phone, tmp_path)
        verifier = keywords.verifier
        verifier.session = SimpleNamespace(elements=ElementData())
        source = verifier.element_source.active_instance
        source.REQUIRED_DRIVER_TYPE = "appium"
        calls = {"window": 0}
        source.driver.get_window_size = lambda: calls.__setitem__("window", calls["window"] + 1) or {"width": 100, "height": 100}

        run_step(
            "get_interactive_elements",
            keywords.keyword_map["get_interactive_elements"],
            [["store_as=scaled"]],
            verifier.session.elements,
        )
        run_step(
            "get_interactive_elements",
            keywords.keyword_map["get_interactive_elements"],
            [["scale_bounds=false"], ["store_as=unscaled"]],
            verifier.session.elements,
        )

        assert phone.captures == 1
        assert calls["window"] == 1
        assert verifier.session.elements.get_first("scaled").startswith('[{"text": "First"')
        assert verifier.session.elements.get_first("unscaled").startswith('[{"text": "First"')

    def test_registered_keyword_metadata_exposes_scale_bounds(self, tmp_path):
        method = phone_keywords(Phone([]), tmp_path).keyword_map["get_interactive_elements"]

        assert "scale_bounds" in inspect.signature(method).parameters
