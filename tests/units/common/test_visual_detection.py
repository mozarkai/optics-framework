import cv2
import numpy as np
import pytest

from optics_framework.api.verifier import Verifier
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.strategies import StrategyManager
from optics_framework.common.visual_detection import (
    MAX_VISUAL_IMAGE_EDGE,
    _encode_model_image,
    _validated_box,
    parse_visual_locator,
)
from tests.units.fakes import Node, Phone, PhoneDriver, PhoneSource, phone_keywords


class FakeVisionModel:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def generate_json(self, prompt, response_schema, images=None, system=None, *, temperature=None):
        self.calls.append({
            "prompt": prompt,
            "response_schema": response_schema,
            "images": images,
            "system": system,
            "temperature": temperature,
        })
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def _manager(phone, model=None, template_resolver=None):
    source = PhoneSource(phone, PhoneDriver(phone))
    manager = StrategyManager(
        InstanceFallback([source]),
        None,
        None,
        llm_provider=(lambda: InstanceFallback([model])) if model is not None else None,
        template_resolver=template_resolver,
    )
    return manager, source


def _found_box():
    return {
        "found": True,
        "ambiguous": False,
        "x_min": 0.20,
        "y_min": 0.30,
        "x_max": 0.40,
        "y_max": 0.50,
    }


def test_parse_visual_description_and_reference_image():
    assert parse_visual_locator("visual:the blue Pay button").description == "the blue Pay button"
    target = parse_visual_locator("visual:image:pay-button.png")
    assert target.reference_image == "pay-button.png"
    assert target.description is None


@pytest.mark.parametrize("locator", ["visual:", "visual:image:"])
def test_visual_locator_requires_a_target(locator):
    with pytest.raises(OpticsError) as caught:
        parse_visual_locator(locator)
    assert caught.value.code == Code.E0205


def test_description_locator_uses_one_screenshot_and_returns_window_coordinates():
    model = FakeVisionModel(_found_box())
    manager, _ = _manager(Phone([Node("Pay", (30, 40))]), model)

    results = list(manager.locate("visual:the blue Pay button"))

    assert len(results) == 1
    assert results[0].value == (30, 40)
    assert len(model.calls) == 1
    assert len(model.calls[0]["images"]) == 1
    assert "the blue Pay button" in model.calls[0]["prompt"]
    assert model.calls[0]["temperature"] == 0.0


def test_reference_image_is_sent_with_the_current_screenshot(tmp_path):
    reference = tmp_path / "pay-button.png"
    assert cv2.imwrite(str(reference), np.full((20, 30, 3), 127, dtype=np.uint8))
    model = FakeVisionModel(_found_box())
    manager, _ = _manager(
        Phone([Node("Pay", (30, 40))]),
        model,
        template_resolver=lambda name: str(reference) if name == reference.name else None,
    )

    results = list(manager.locate("visual:image:pay-button.png"))

    assert len(results) == 1
    assert results[0].value == (30, 40)
    assert len(model.calls[0]["images"]) == 2
    assert "reference Image 2" in model.calls[0]["prompt"]


def test_reference_image_missing_from_project_assets_fails_before_model_call():
    model = FakeVisionModel(_found_box())
    manager, _ = _manager(Phone([Node("Pay", (30, 40))]), model, template_resolver=lambda _name: None)

    with pytest.raises(OpticsError) as caught:
        list(manager.locate("visual:image:missing.png"))

    assert caught.value.code == Code.E0205
    assert model.calls == []


def test_ordinary_locator_does_not_initialize_or_call_visual_model():
    model = FakeVisionModel(_found_box())
    phone = Phone([Node("Submit", (30, 40))])
    provider_calls = []

    def llm_provider():
        provider_calls.append(True)
        return InstanceFallback([model])

    source = PhoneSource(phone, PhoneDriver(phone))
    manager = StrategyManager(
        InstanceFallback([source]),
        None,
        None,
        llm_provider=llm_provider,
    )

    results = list(manager.locate("Submit"))

    assert len(results) == 1
    assert results[0].value is phone.app[0]
    assert results[0].value.at == (30, 40)
    assert provider_calls == []
    assert model.calls == []


def test_visual_locator_crops_to_aoi_and_offsets_model_coordinates():
    model = FakeVisionModel(_found_box())
    manager, _ = _manager(Phone([Node("Pay", (30, 30))]), model)

    results = list(
        manager.locate(
            "visual:the blue Pay button",
            aoi_x=20,
            aoi_y=10,
            aoi_width=40,
            aoi_height=50,
        )
    )

    assert len(results) == 1
    assert results[0].value == (32, 30)
    cropped = cv2.imdecode(np.frombuffer(model.calls[0]["images"][0], np.uint8), cv2.IMREAD_COLOR)
    assert cropped.shape[:2] == (50, 40)


def test_visual_strategy_can_back_assertion_visibility():
    model = FakeVisionModel(_found_box())
    manager, _ = _manager(Phone([Node("Pay", (30, 40))]), model)

    passed, _timestamp, _annotated = manager.assert_visibility(
        ["visual:the blue Pay button"], "Visual", timeout=1, rule="any"
    )

    assert passed is True
    assert len(model.calls) == 1


def test_press_element_uses_visual_coordinates_through_the_existing_action_path(tmp_path):
    model = FakeVisionModel(_found_box())
    phone = Phone([Node("Pay", (30, 40))])
    action = phone_keywords(phone, tmp_path, llm=model).action_keyword

    action.press_element("visual:the blue Pay button")

    assert phone.taps == [(30, 40)]
    assert len(model.calls) == 1


def test_visual_provider_errors_are_not_reported_as_element_not_found():
    failure = OpticsError(Code.E0801, message="vision endpoint unavailable")
    manager, _ = _manager(Phone([Node("Pay", (30, 40))]), FakeVisionModel(failure))

    with pytest.raises(OpticsError) as caught:
        list(manager.locate("visual:the blue Pay button"))

    assert caught.value.code == Code.E0801
    assert "vision endpoint unavailable" in caught.value.message


def test_visual_not_found_does_not_return_click_coordinates():
    model = FakeVisionModel({
        "found": False,
        "ambiguous": False,
        "x_min": 0,
        "y_min": 0,
        "x_max": 0,
        "y_max": 0,
    })
    manager, _ = _manager(Phone([]), model)

    with pytest.raises(OpticsError) as caught:
        list(manager.locate("visual:the missing Pay button"))

    assert caught.value.code == Code.E0201


def test_ambiguous_visual_result_is_not_actionable():
    model = FakeVisionModel({
        "found": True,
        "ambiguous": True,
        "x_min": 0.1,
        "y_min": 0.1,
        "x_max": 0.5,
        "y_max": 0.5,
    })
    manager, _ = _manager(Phone([]), model)

    with pytest.raises(OpticsError) as caught:
        list(manager.locate("visual:a Pay button"))

    assert caught.value.code == Code.E0201


@pytest.mark.parametrize(
    "response",
    [
        {"found": True, "ambiguous": False, "x_min": -0.1, "y_min": 0.1, "x_max": 0.5, "y_max": 0.5},
        {"found": True, "ambiguous": False, "x_min": 0.8, "y_min": 0.1, "x_max": 0.2, "y_max": 0.5},
        {"found": True, "ambiguous": False, "x_min": float("nan"), "y_min": 0.1, "x_max": 0.5, "y_max": 0.5},
    ],
)
def test_invalid_model_box_is_rejected(response):
    with pytest.raises(OpticsError) as caught:
        _validated_box(response, 100, 100)
    assert caught.value.code == Code.E0801


def test_visual_image_preprocessing_bounds_the_long_edge():
    data = np.full((2400, 1200, 3), 255, dtype=np.uint8)
    encoded = _encode_model_image(data)
    decoded = cv2.imdecode(np.frombuffer(encoded, np.uint8), cv2.IMREAD_COLOR)
    assert max(decoded.shape[:2]) == MAX_VISUAL_IMAGE_EDGE


def test_missing_llm_configuration_fails_only_when_visual_locator_is_used():
    manager, _ = _manager(Phone([Node("Submit", (30, 40))]))

    with pytest.raises(OpticsError) as caught:
        list(manager.locate("visual:the blue Pay button"))

    assert caught.value.code == Code.E0501


def test_verifier_groups_visual_locators_for_assertions():
    verifier = Verifier.__new__(Verifier)
    grouped = verifier._group_elements_by_type(["visual:the blue Pay button", "Submit"])
    assert grouped["Visual"] == ["visual:the blue Pay button"]
    assert grouped["Text"] == ["Submit"]
