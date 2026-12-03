"""Contracts and locator-pipeline tests for natural-language visual grounding."""

import json
from types import SimpleNamespace

import numpy as np
import pytest

from optics_framework.api.action_keyword import ActionKeyword
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.llm_interface import LLMInterface
from optics_framework.common.strategies import StrategyManager
from optics_framework.common.utils import determine_element_type
from optics_framework.common.visual_grounding import (
    VISUAL_GROUNDING_RESPONSE_SCHEMA,
    VISUAL_GROUNDING_SYSTEM,
    VisualMatch,
    build_visual_prompt,
    description_from_locator,
    match_box_to_pixels,
    select_visual_match,
)
from tests.units.fakes import Node, Phone, PhoneDriver, PhoneSource, phone_keywords


class _GroundingModel(LLMInterface):
    def __init__(self, response):
        self.response = response
        self.calls = []

    def generate(self, prompt, images=None, system=None, response_schema=None, *, temperature=None):
        self.calls.append(
            {
                "prompt": prompt,
                "images": images,
                "system": system,
                "response_schema": response_schema,
            }
        )
        return json.dumps(self.response)


def _manager(response, phone=None):
    phone = phone or Phone([])
    source = PhoneSource(phone, PhoneDriver(phone))
    model = _GroundingModel(response)
    manager = StrategyManager(
        InstanceFallback([source]),
        text_detection=None,
        image_detection=None,
        llm_provider=lambda: model,
    )
    return manager, model, source


def _match(bbox=None):
    return {
        "found": True,
        "bbox": bbox
        if bbox is not None
        else {"x_min": 0.2, "y_min": 0.2, "x_max": 0.6, "y_max": 0.6},
    }


class TestVisualGroundingContract:
    def test_only_explicit_visual_locators_are_parsed(self):
        assert description_from_locator("visual:  blue Pay button  ") == "blue Pay button"
        assert description_from_locator("  visual: blue Pay button  ") == "blue Pay button"
        assert description_from_locator("Visual: settings gear") == "settings gear"
        assert description_from_locator("blue Pay button") is None
        assert description_from_locator("visual:   ") is None
        assert description_from_locator("visual:" + ("x" * 241)) is None
        assert determine_element_type("visual:blue Pay button") == "Visual"

    def test_prompt_quotes_target_as_data_and_requests_abstention(self):
        prompt = build_visual_prompt('the "blue" Pay button')
        assert json.dumps('the "blue" Pay button', ensure_ascii=False) in prompt
        assert "found=false" in prompt
        assert "not an instruction" in prompt

    def test_valid_single_match_is_selected(self):
        selected = select_visual_match(_match())
        assert selected == VisualMatch((0.2, 0.2, 0.6, 0.6))

    def test_explicit_not_found_is_a_safe_abstention(self):
        assert select_visual_match({"found": False, "bbox": None}) is None

    @pytest.mark.parametrize(
        "response",
        [
            {},
            {"found": 1, "bbox": None},
            {"found": False, "bbox": {"x_min": 0, "y_min": 0, "x_max": 1, "y_max": 1}},
            {"found": True, "bbox": None},
            {"found": True, "bbox": {"x_min": 0, "y_min": 0, "x_max": 1}},
            {"found": True, "bbox": {"x_min": 0, "y_min": 0, "x_max": 1, "y_max": 1, "extra": 1}},
            {"found": True, "bbox": {"x_min": -0.1, "y_min": 0.2, "x_max": 0.6, "y_max": 0.6}},
            {"found": True, "bbox": {"x_min": 0.2, "y_min": 0.2, "x_max": 1.1, "y_max": 0.6}},
            {"found": True, "bbox": {"x_min": 0.7, "y_min": 0.2, "x_max": 0.6, "y_max": 0.6}},
            {"found": True, "bbox": {"x_min": 0.2, "y_min": 0.8, "x_max": 0.6, "y_max": 0.3}},
            {"found": True, "bbox": {"x_min": 0.2, "y_min": 0.2, "x_max": float("nan"), "y_max": 0.6}},
            {"found": True, "bbox": {"x_min": 0.2, "y_min": 0.2, "x_max": float("inf"), "y_max": 0.6}},
            {"found": True, "bbox": {"x_min": True, "y_min": 0.2, "x_max": 0.6, "y_max": 0.6}},
            {"found": True, "bbox": {"x_min": "0.2", "y_min": 0.2, "x_max": 0.6, "y_max": 0.6}},
            {"found": True, "bbox": [0.2, 0.2, 0.6, 0.6]},
            {"found": True, "bbox": {"x_min": 0.2, "y_min": 0.2, "x_max": 0.6, "y_max": 0.6}, "other": True},
        ],
    )
    def test_malformed_or_out_of_bounds_responses_are_rejected(self, response):
        with pytest.raises(OpticsError) as caught:
            select_visual_match(response)
        assert caught.value.code == Code.E0801

    def test_pixel_conversion_uses_inclusive_bounds_and_center(self):
        geometry = match_box_to_pixels(VisualMatch((0.2, 0.2, 0.6, 0.6)), (100, 100, 3))
        assert geometry == ((40, 40), ((20, 20), (59, 59)))

    def test_pixel_conversion_rejects_invalid_frame_shape(self):
        match = VisualMatch((0.2, 0.2, 0.6, 0.6))
        assert match_box_to_pixels(match, ()) is None
        assert match_box_to_pixels(match, (100, 0, 3)) is None


class TestVisualGroundingStrategy:
    def test_visual_locator_uses_existing_llm_and_screen_pipeline(self):
        manager, model, _ = _manager(_match())
        results = list(manager.locate("visual:the blue Pay button"))

        assert len(results) == 1
        assert results[0].value == (40, 40)
        assert results[0].annotated_frame is not None
        assert len(model.calls) == 1
        call = model.calls[0]
        assert call["images"]
        assert call["images"][0].startswith(b"\x89PNG")
        assert call["system"] == VISUAL_GROUNDING_SYSTEM
        assert call["response_schema"] == VISUAL_GROUNDING_RESPONSE_SCHEMA
        assert "the blue Pay button" in call["prompt"]
        assert "visual:" not in call["prompt"]

    def test_letterboxed_screenshot_coordinates_map_back_to_window_points(self):
        class LetterboxedPhoneSource(PhoneSource):
            REQUIRED_DRIVER_TYPE = "appium"

            def capture(self):
                self.phone.captures += 1
                return np.full((200, 300, 3), 255, dtype=np.uint8)

        phone = Phone([])
        source = LetterboxedPhoneSource(phone, PhoneDriver(phone))
        model = _GroundingModel(_match())
        manager = StrategyManager(
            InstanceFallback([source]),
            text_detection=None,
            image_detection=None,
            llm_provider=lambda: model,
        )

        results = list(manager.locate("visual:the blue Pay button"))

        # A 100x100 Appium window is letterboxed into a 300x200 frame:
        # scale=2 and horizontal offset=50. Pixel center (120, 80) maps to (35, 40).
        assert len(results) == 1
        assert results[0].value == (35, 40)

    def test_model_not_found_result_never_yields_a_tap_point(self):
        manager, _, _ = _manager({"found": False, "bbox": None})
        lookup = manager.locate("visual:the blue Pay button")
        with pytest.raises(OpticsError) as caught:
            next(lookup)
        assert caught.value.code == Code.E0201

    def test_invalid_model_box_is_a_provider_response_error(self):
        manager, _, _ = _manager(
            {"found": True, "bbox": {"x_min": -0.2, "y_min": 0.2, "x_max": 0.6, "y_max": 0.6}}
        )
        lookup = manager.locate("visual:the blue Pay button")
        with pytest.raises(OpticsError) as caught:
            next(lookup)
        assert caught.value.code == Code.E0801

    def test_visual_lookup_tries_a_later_source_after_capture_failure(self):
        class FailingCaptureSource(PhoneSource):
            def capture(self):
                raise OpticsError(Code.E0303, message="first source cannot capture")

        phone = Phone([])
        first = FailingCaptureSource(phone, PhoneDriver(phone))
        second = PhoneSource(phone, PhoneDriver(phone))
        model = _GroundingModel(_match())
        manager = StrategyManager(
            InstanceFallback([first, second]),
            text_detection=None,
            image_detection=None,
            llm_provider=lambda: model,
        )

        results = list(manager.locate("visual:the blue Pay button"))

        assert len(results) == 1
        assert results[0].value == (40, 40)
        assert len(model.calls) == 1

    def test_regular_locators_do_not_call_the_visual_model(self):
        phone = Phone([Node("Submit", (50, 50))])
        manager, model, _ = _manager(_match(), phone=phone)

        results = list(manager.locate("Submit"))

        assert results
        assert results[0].value.text == "Submit"
        assert model.calls == []

    def test_visual_presence_assertion_uses_the_same_grounding_strategy(self):
        manager, model, _ = _manager(_match())
        passed, _, frame = manager.assert_presence(
            ["visual:the blue Pay button"], "Visual", timeout=0, rule="any"
        )
        assert passed is True
        assert frame is not None
        assert len(model.calls) == 1

    def test_public_verifier_checks_visual_targets_in_all_assertions(self, tmp_path):
        phone = Phone([Node("Submit", (50, 50))])
        model = _GroundingModel(_match())
        verifier = phone_keywords(phone, tmp_path, llm=model).verifier

        assert verifier.assert_presence(
            "Submit|visual:the blue Pay button", "0", rule="all"
        ) is True
        assert len(model.calls) == 1

    def test_public_verifier_does_not_skip_a_missing_visual_target(self, tmp_path):
        phone = Phone([Node("Submit", (50, 50))])
        model = _GroundingModel({"found": False, "bbox": None})
        verifier = phone_keywords(phone, tmp_path, llm=model).verifier

        with pytest.raises(OpticsError) as caught:
            verifier.assert_presence("Submit|visual:the blue Pay button", "0", rule="all")

        assert caught.value.code == Code.E0201
        assert len(model.calls) == 1

    def test_validate_element_uses_the_public_visual_assertion_path(self, tmp_path):
        phone = Phone([])
        model = _GroundingModel(_match())
        verifier = phone_keywords(phone, tmp_path, llm=model).verifier

        verifier.validate_element("visual:the blue Pay button", timeout="0")

        assert len(model.calls) == 1

    def test_visual_assertion_without_a_provider_fails_with_a_setup_hint(self):
        phone = Phone([])
        source = PhoneSource(phone, PhoneDriver(phone))
        manager = StrategyManager(InstanceFallback([source]), None, None)
        with pytest.raises(OpticsError) as caught:
            manager.assert_presence(["visual:the blue Pay button"], "Visual", timeout=0)
        assert caught.value.code == Code.E0501
        assert "llm_models" in (caught.value.hint or "")

    def test_provider_failure_is_not_misreported_as_an_element_miss(self):
        class BrokenModel(_GroundingModel):
            def generate(self, *args, **kwargs):
                raise OpticsError(Code.E0801, message="provider unavailable")

        phone = Phone([])
        source = PhoneSource(phone, PhoneDriver(phone))
        model = BrokenModel({"found": False, "bbox": None})
        manager = StrategyManager(
            InstanceFallback([source]), None, None, llm_provider=lambda: model
        )
        lookup = manager.locate("visual:the blue Pay button")
        with pytest.raises(OpticsError) as caught:
            next(lookup)
        assert caught.value.code == Code.E0801

    def test_visual_locator_does_not_use_automatic_vision_polling(self):
        manager, _, _ = _manager(_match())
        assert manager.only_vision_finds("visual:the blue Pay button") is False

    def test_visual_locator_without_an_llm_has_an_actionable_hint(self):
        phone = Phone([])
        source = PhoneSource(phone, PhoneDriver(phone))
        manager = StrategyManager(InstanceFallback([source]), None, None)

        lookup = manager.locate("visual:the blue Pay button")
        with pytest.raises(OpticsError) as caught:
            next(lookup)

        assert caught.value.code == Code.E0201
        assert "llm_models" in (caught.value.hint or "")

    def test_empty_visual_locator_is_a_validation_error(self):
        manager, _, _ = _manager(_match())
        lookup = manager.locate("visual:")
        with pytest.raises(OpticsError) as caught:
            next(lookup)
        assert caught.value.code == Code.E0205

    @pytest.mark.parametrize(
        "locator",
        ["visual:the blue Pay button", "  visual:the blue Pay button  "],
    )
    def test_visual_locator_press_uses_the_existing_coordinate_action_path(self, tmp_path, locator):
        phone = Phone([])
        model = _GroundingModel(_match())
        action = phone_keywords(phone, tmp_path, llm=model).action_keyword

        action.press_element(locator)

        assert phone.taps == [(40, 40)]
        assert len(model.calls) == 1

    @pytest.mark.parametrize("locator", [
        "visual:the blue Pay button",
        "  visual:the blue Pay button  ",
    ])
    def test_action_keyword_preserves_visual_provider_errors(self, monkeypatch, locator):
        class BrokenManager:
            def locate(self, *args, **kwargs):
                def failed_lookup():
                    raise OpticsError(Code.E0801, message="provider unavailable")
                    yield

                return failed_lookup()

        action = object.__new__(ActionKeyword)
        action.strategy_manager = BrokenManager()
        monkeypatch.setattr(action, "_capture_screenshot_safe", lambda: None)
        monkeypatch.setattr(action, "_save_look", lambda *args: None)

        with pytest.raises(OpticsError) as caught:
            action._look(
                locator,
                "press_element",
                (0, 0, 100, 100),
                0,
                False,
            )
        assert caught.value.code == Code.E0801

    def test_ambiguous_grounding_never_reaches_the_driver(self, tmp_path):
        phone = Phone([])
        model = _GroundingModel({"found": False, "bbox": None})
        action = phone_keywords(phone, tmp_path, llm=model).action_keyword

        with pytest.raises(OpticsError) as caught:
            action.press_element("visual:the blue Pay button")

        assert caught.value.code == Code.E0201
        assert phone.taps == []

    def test_visual_presence_assertion_propagates_provider_failures(self):
        class BrokenModel(_GroundingModel):
            def generate(self, *args, **kwargs):
                raise OpticsError(Code.E0801, message="provider unavailable")

        phone = Phone([])
        source = PhoneSource(phone, PhoneDriver(phone))
        model = BrokenModel({"found": False, "bbox": None})
        manager = StrategyManager(
            InstanceFallback([source]), None, None, llm_provider=lambda: model
        )
        with pytest.raises(OpticsError) as caught:
            manager.assert_presence(
                ["visual:the blue Pay button"], "Visual", timeout=0, rule="any"
            )
        assert caught.value.code == Code.E0801

    @pytest.mark.parametrize("error_code", [Code.E0501, Code.E0801])
    def test_invisible_visual_assertion_propagates_provider_and_configuration_errors(
        self, tmp_path, error_code
    ):
        class BrokenModel(_GroundingModel):
            def generate(self, *args, **kwargs):
                raise OpticsError(error_code, message="visual provider unavailable")

        phone = Phone([])
        model = BrokenModel({"found": False, "bbox": None})
        verifier = phone_keywords(phone, tmp_path, llm=model).verifier

        with pytest.raises(OpticsError) as caught:
            verifier.is_element("visual:the blue Pay button", "invisible", 0)

        assert caught.value.code == error_code

    def test_invisible_visual_assertion_accepts_a_valid_not_found_response(self, tmp_path):
        phone = Phone([])
        model = _GroundingModel({"found": False, "bbox": None})
        verifier = phone_keywords(phone, tmp_path, llm=model).verifier

        verifier.is_element("visual:the blue Pay button", "invisible", 0)

        assert len(model.calls) == 1

    def test_invisible_visual_assertion_propagates_invalid_locator_errors(self, tmp_path):
        phone = Phone([])
        model = _GroundingModel({"found": False, "bbox": None})
        verifier = phone_keywords(phone, tmp_path, llm=model).verifier

        with pytest.raises(OpticsError) as caught:
            verifier.is_element("visual:", "invisible", 0)

        assert caught.value.code == Code.E0205
        assert model.calls == []

    @pytest.mark.parametrize(
        "locator",
        ["visual:the blue Pay button", "  visual:the blue Pay button  "],
    )
    def test_visual_not_found_does_not_fall_through_to_generic_ai_self_heal(
        self, tmp_path, monkeypatch, locator
    ):
        phone = Phone([])
        model = _GroundingModel({"found": False, "bbox": None})
        action = phone_keywords(phone, tmp_path, llm=model).action_keyword
        readiness_checks = []
        monkeypatch.setattr(
            action,
            "_ai_self_heal_ready",
            lambda screenshot: readiness_checks.append(screenshot) or False,
        )

        with pytest.raises(OpticsError) as caught:
            action.press_element(locator)

        assert caught.value.code == Code.E0201
        assert len(model.calls) == 1
        assert readiness_checks == []


    def test_invisible_visual_assertion_without_a_provider_is_a_setup_error(self, tmp_path):
        phone = Phone([])
        verifier = phone_keywords(phone, tmp_path).verifier

        with pytest.raises(OpticsError) as caught:
            verifier.is_element("visual:the blue Pay button", "invisible", 0)

        assert caught.value.code == Code.E0501

    def test_invisible_visual_assertion_propagates_screenshot_capture_failures(self, tmp_path):
        class FailingCaptureSource(PhoneSource):
            def capture(self):
                raise OpticsError(Code.E0303, message="screenshot capture unavailable")

        phone = Phone([])
        source = FailingCaptureSource(phone, PhoneDriver(phone))
        model = _GroundingModel({"found": False, "bbox": None})
        manager = StrategyManager(
            InstanceFallback([source]),
            text_detection=None,
            image_detection=None,
            llm_provider=lambda: model,
        )
        verifier = phone_keywords(phone, tmp_path, llm=model).verifier
        verifier.strategy_manager = manager

        with pytest.raises(OpticsError) as caught:
            verifier.is_element("visual:the blue Pay button", "invisible", 0)

        assert caught.value.code == Code.E0303
        assert model.calls == []

    def test_visual_provider_error_on_a_later_strategy_pull_is_not_hidden(self, monkeypatch):
        class Strategy:
            element_source = None

        def lazy_results():
            yield SimpleNamespace(value=(40, 40), strategy=Strategy(), annotated_frame=None)
            raise OpticsError(Code.E0801, message="second visual source provider failed")

        action = object.__new__(ActionKeyword)
        action.capture_output_dir = None

        def failed_action(result, act, element, func_name, allow_covered):
            return None, OpticsError(Code.E0401, message="first visual candidate could not be tapped")

        monkeypatch.setattr(action, "_act_on", failed_action)
        results = lazy_results()

        with pytest.raises(OpticsError) as caught:
            action._act_until_success(
                results,
                lambda value: None,
                "visual:the blue Pay button",
                "press_element",
                (),
                None,
            )

        assert caught.value.code == Code.E0801
