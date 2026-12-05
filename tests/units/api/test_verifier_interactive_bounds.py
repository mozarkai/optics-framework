from types import SimpleNamespace

import numpy as np

from optics_framework.common import fallback, utils
from optics_framework.common.models import ElementData
from optics_framework.common.runner.step_params import (
    bind_params,
    step_arguments,
    step_candidates,
)
from optics_framework.optics import Optics
from tests.units.engines.drivers.test_appium_ui_helper_compact import (
    ANDROID_SCREEN,
    _compact,
    _helper,
)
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


def _run_runner_step(name, method, params, elements):
    """Exercise the same binding, fallback, and storage pipeline as the runners."""
    params, store_as = utils.split_store_as(params)
    candidates = step_candidates(method, params, elements)

    def attempt(candidate_args):
        positional, keywords = step_arguments(method, candidate_args, elements)
        bind_params(name, method, positional, keywords)
        return utils.call_and_store(elements, method, positional, keywords, store_as)[1]

    return fallback.run(candidates, attempt, f"keyword '{name}'")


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

    def test_scale_bounds_normalizes_default_and_boolean_values(self, tmp_path):
        for value, scaled in (("omitted", True), (None, True), (True, True), ("True", True), (False, False), ("False", False)):
            verifier, phone, calls = _appium_verifier(
                tmp_path, screenshot_size=(200, 200), window_size=(100, 100)
            )

            elements = (
                verifier.get_interactive_elements()
                if value == "omitted"
                else verifier.get_interactive_elements(scale_bounds=value)
            )

            assert phone.captures == calls["window"] == int(scaled)
            assert elements[0]["bounds"] == (
                {"x1": 10, "y1": 30, "x2": 30, "y2": 50}
                if scaled
                else {"x1": 5, "y1": 15, "x2": 15, "y2": 25}
            )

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
            tmp_path, screenshot_size=(2160, 4800), window_size=(1080, 2400)
        )
        source = verifier.element_source.active_instance
        source.get_interactive_elements = lambda filter_config=None, compact=False: _compact(
            ANDROID_SCREEN
        )

        scaled = verifier.get_interactive_elements(compact=True)
        unscaled = verifier.get_interactive_elements(compact=True, scale_bounds=False)

        assert phone.captures == 1
        assert calls["window"] == 1
        assert scaled == [
            {
                "i": 0,
                "label": "OK",
                "cls": "android.widget.Button",
                "bounds": [20, 40, 400, 200],
                "act": ["tap"],
                "loc": '//android.widget.Button[@text="OK"]',
            },
            {
                "i": 1,
                "label": "Agree",
                "cls": "android.widget.CheckBox",
                "bounds": [20, 240, 400, 400],
                "act": ["tap", "toggle"],
                "loc": '//android.widget.CheckBox[@text="Agree"]',
            },
            {
                "i": 2,
                "label": "",
                "cls": "android.widget.EditText",
                "bounds": [20, 440, 1800, 600],
                "act": ["tap", "input"],
                "loc": "//android.widget.EditText",
            },
            {
                "i": 3,
                "label": "Read only",
                "cls": "android.widget.TextView",
                "bounds": [20, 640, 800, 760],
                "act": [],
                "loc": '//android.widget.TextView[@text="Read only"]',
            },
            {
                "i": 4,
                "label": "",
                "cls": "android.widget.ScrollView",
                "bounds": [0, 800, 2160, 4800],
                "act": ["scroll"],
                "loc": "//android.widget.ScrollView",
            },
        ]
        assert [element["bounds"] for element in unscaled] == [
            [10, 20, 200, 100],
            [10, 120, 200, 200],
            [10, 220, 900, 300],
            [10, 320, 400, 380],
            [0, 400, 1080, 2400],
        ]
        assert [{key: value for key, value in element.items() if key != "bounds"} for element in scaled] == [
            {key: value for key, value in element.items() if key != "bounds"}
            for element in unscaled
        ]

    def test_ocr_source_still_captures_when_scaling_is_disabled(self, tmp_path):
        phone = Phone([Node("OCR", (10, 20), ocr=True)])
        verifier = phone_keywords(phone, tmp_path, ocr=True, camera=True).verifier

        elements = verifier.get_interactive_elements(scale_bounds=False)

        assert phone.captures == 1
        assert elements[0]["text"] == "OCR"


class TestInteractiveElementCompatibility:
    def test_sdk_generated_positional_arguments_extract_without_scaling_io(self, tmp_path):
        verifier, phone, calls = _appium_verifier(tmp_path)
        source = verifier.element_source.active_instance
        source.get_interactive_elements = lambda filter_config=None, compact=False: _helper(
            ANDROID_SCREEN
        ).get_interactive_elements(filter_config, compact)
        optics = Optics()
        optics.verifier = verifier

        elements = optics.get_interactive_elements("all", "False", "False")

        assert phone.captures == 0
        assert calls["window"] == 0
        assert len(elements) == 6
        assert next(element for element in elements if element["text"] == "OK")["bounds"] == {
            "x1": 10,
            "y1": 20,
            "x2": 200,
            "y2": 100,
        }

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
        source = keywords.verifier.element_source.active_instance
        source.REQUIRED_DRIVER_TYPE = "appium"
        calls = {"window": 0}
        source.driver.get_window_size = lambda: calls.__setitem__("window", calls["window"] + 1) or {"width": 100, "height": 100}
        elements = ElementData()
        method = keywords.keyword_map["get_interactive_elements"]

        scaled = _run_runner_step(
            "get_interactive_elements",
            method,
            ["store_as=scaled"],
            elements,
        )
        unscaled = _run_runner_step(
            "get_interactive_elements",
            method,
            ["scale_bounds=false", "store_as=unscaled"],
            elements,
        )

        assert phone.captures == 1
        assert calls["window"] == 1
        assert scaled == {"scaled": elements.get_first("scaled")}
        assert unscaled == {"unscaled": elements.get_first("unscaled")}
        assert elements.get_first("scaled").startswith('[{"text": "First"')
        assert elements.get_first("unscaled").startswith('[{"text": "First"')
