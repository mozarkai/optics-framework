import cv2
import numpy as np
import pytest

from optics_framework.common import fallback
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.strategies import StrategyManager
from optics_framework.common.visual_detection import MAX_VISUAL_IMAGE_EDGE, parse_visual_locator
from tests.units.fakes import Node, Phone, PhoneDriver, PhoneSource, phone_keywords


class FakeVisionModel:
    def __init__(self, *responses, repeat_last=False):
        self.responses = list(responses)
        self.repeat_last = repeat_last
        self.calls = []

    def generate_json(self, prompt, response_schema, images=None, system=None):
        self.calls.append({
            "prompt": prompt,
            "response_schema": response_schema,
            "images": images,
            "system": system,
        })
        response = self.responses[0] if self.repeat_last and len(self.responses) == 1 else self.responses.pop(0)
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


def _locate_all(manager, element):
    return list(manager.locate(element))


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

    results = _locate_all(manager, "visual:the blue Pay button")

    assert len(results) == 1
    assert results[0].value == (30, 40)
    assert len(model.calls) == 1
    assert len(model.calls[0]["images"]) == 1
    assert "the blue Pay button" in model.calls[0]["prompt"]


def test_reference_image_is_sent_with_the_current_screenshot(tmp_path):
    reference = tmp_path / "pay-button.png"
    assert cv2.imwrite(str(reference), np.full((20, 30, 3), 127, dtype=np.uint8))
    model = FakeVisionModel(_found_box())
    manager, _ = _manager(
        Phone([Node("Pay", (30, 40))]),
        model,
        template_resolver=lambda name: str(reference) if name == reference.name else None,
    )

    results = _locate_all(manager, "visual:image:pay-button.png")

    assert len(results) == 1
    assert results[0].value == (30, 40)
    assert len(model.calls[0]["images"]) == 2
    assert "reference Image 2" in model.calls[0]["prompt"]


def test_reference_image_missing_from_project_assets_fails_before_model_call():
    model = FakeVisionModel(_found_box())
    manager, _ = _manager(Phone([Node("Pay", (30, 40))]), model, template_resolver=lambda _name: None)

    with pytest.raises(OpticsError) as caught:
        _locate_all(manager, "visual:image:missing.png")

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

    results = _locate_all(manager, "Submit")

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

    passed, _timestamp, _annotated, _found_by = manager.assert_visibility(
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


def test_press_element_repeats_visual_coordinate_presses_with_offsets_and_events(tmp_path):
    model = FakeVisionModel(_found_box())
    phone = Phone([Node("Pay", (30, 40))])
    action = phone_keywords(phone, tmp_path, llm=model).action_keyword

    action.press_element(
        "visual:the blue Pay button", repeat="3", offset_x="2", offset_y="3", event_name="visual-pay"
    )

    assert phone.taps == [(32, 43)] * 3
    assert phone.named == ["visual-pay"] * 3
    assert len(model.calls) == 1


def test_partial_coordinate_repeat_does_not_retry_another_locator_result(tmp_path, monkeypatch):
    model = FakeVisionModel(_found_box())
    phone = Phone([Node("Pay", (30, 40))])
    action = phone_keywords(phone, tmp_path, llm=model).action_keyword
    locate = action.strategy_manager.locate

    def duplicate_locate_result(*args, **kwargs):
        result = next(iter(locate(*args, **kwargs)))
        yield result
        yield result

    monkeypatch.setattr(action.strategy_manager, "locate", duplicate_locate_result)
    driver = action.driver.instances[0]
    press = driver.press_coordinates
    calls = []

    def fail_on_second_press(x, y, event_name=None):
        calls.append((x, y, event_name))
        if len(calls) == 1:
            return press(x, y, event_name=event_name)
        raise RuntimeError("driver failed during repeated press")

    monkeypatch.setattr(driver, "press_coordinates", fail_on_second_press)

    with pytest.raises(OpticsError) as caught:
        action.press_element("visual:the blue Pay button", repeat="3")

    assert caught.value.code == Code.E0405
    assert calls == [(30, 40, None), (30, 40, None)]
    assert phone.taps == [(30, 40)]


@pytest.mark.parametrize("error_code", [Code.E0501, Code.E0801])
def test_detect_and_press_propagates_visual_provider_and_configuration_errors(tmp_path, error_code):
    phone = Phone([])
    if error_code == Code.E0501:
        action = phone_keywords(phone, tmp_path).action_keyword
    else:
        failure = OpticsError(error_code, message="vision endpoint unavailable")
        action = phone_keywords(phone, tmp_path, llm=FakeVisionModel(failure)).action_keyword

    with pytest.raises(OpticsError) as caught:
        action.detect_and_press("visual:the blue Pay button", timeout="1")

    assert caught.value.code == error_code
    assert phone.taps == []


def test_ambiguous_visual_action_does_not_use_ai_self_heal(tmp_path, monkeypatch, fake_time):
    ambiguous = {
        "found": True,
        "ambiguous": True,
        "x_min": 0.1,
        "y_min": 0.1,
        "x_max": 0.5,
        "y_max": 0.5,
    }
    model = FakeVisionModel(ambiguous, repeat_last=True)
    phone = Phone([])
    action = phone_keywords(phone, tmp_path, llm=model).action_keyword
    heal_calls = []
    monkeypatch.setattr(action, "_ai_self_heal", lambda *args, **kwargs: heal_calls.append(args) or True)

    with pytest.raises(OpticsError) as caught:
        action.press_element("visual:a Pay button")

    assert caught.value.code == Code.E0201
    assert heal_calls == []
    assert phone.taps == []
    assert len(model.calls) > 1
    assert fake_time.now >= 5


def test_failed_visual_action_does_not_use_ai_self_heal_but_keeps_popup_check(tmp_path, monkeypatch):
    model = FakeVisionModel(_found_box())
    phone = Phone([Node("Pay", (30, 40))])
    action = phone_keywords(phone, tmp_path, llm=model).action_keyword
    heal_calls, popup_checks, input_sent = [], [], []
    monkeypatch.setattr(fallback, "input_sent", lambda: input_sent.append(True))

    def fail_press(*_args, **_kwargs):
        raise OpticsError(Code.E0401, message="coordinate press failed")

    monkeypatch.setattr(action.driver.instances[0], "press_coordinates", fail_press)
    monkeypatch.setattr(action, "_ai_self_heal", lambda *args, **kwargs: heal_calls.append(args) or True)
    monkeypatch.setattr(
        action, "_popup_before_self_heal", lambda retry=True: popup_checks.append(retry) or False
    )

    with pytest.raises(OpticsError) as caught:
        action.press_element("visual:the blue Pay button")

    assert caught.value.code == Code.X0201
    assert heal_calls == []
    assert popup_checks == [False]
    assert input_sent == [True]
    assert phone.taps == []


@pytest.mark.parametrize("point", [(-1, 40), (320, 40), (20, -1), (20, 568)])
@pytest.mark.parametrize("use_aoi", [False, True])
def test_visual_locator_rejects_points_outside_the_driver_window(tmp_path, monkeypatch, point, use_aoi):
    manager, _ = _manager(Phone([Node("Pay", (30, 40))]), FakeVisionModel(_found_box()))
    monkeypatch.setattr(
        "optics_framework.common.strategies.utils.screenshot_point_to_window",
        lambda *_args: point,
    )
    monkeypatch.setattr(
        "optics_framework.common.strategies.utils._window_size_from_source",
        lambda _source: (320, 568),
    )

    def locate():
        if use_aoi:
            return list(manager.locate(
                "visual:the blue Pay button",
                aoi_x=0, aoi_y=0, aoi_width=100, aoi_height=100,
            ))
        return _locate_all(manager, "visual:the blue Pay button")

    with pytest.raises(OpticsError) as caught:
        locate()

    assert caught.value.code == Code.E0201


def test_nonvisual_validate_screen_keeps_legacy_false_result_for_invalid_rule(tmp_path):
    verifier = phone_keywords(Phone([]), tmp_path).verifier

    assert verifier.validate_screen("Submit", timeout="1", rule="some") is False


def test_nonvisual_visible_check_keeps_legacy_not_visible_result_after_lookup_error(tmp_path, monkeypatch):
    verifier = phone_keywords(Phone([]), tmp_path).verifier

    def fail_lookup(*_args, **_kwargs):
        raise OpticsError(Code.E0801, message="non-visual lookup error")

    monkeypatch.setattr(verifier, "_assert_common", fail_lookup)

    with pytest.raises(OpticsError) as caught:
        verifier.is_element("Submit", "visible", 1)

    assert caught.value.code == Code.E0401


def test_mixed_validate_screen_does_not_relabel_text_provider_errors_as_visual(tmp_path, monkeypatch):
    verifier = phone_keywords(Phone([]), tmp_path).verifier

    def fail_text_group(elements, element_type, *_args, **_kwargs):
        assert element_type == "Text"
        raise OpticsError(Code.E0801, message="text lookup failed")

    monkeypatch.setattr(verifier, "_look_for_group", fail_text_group)

    assert verifier.validate_screen("Submit|visual:the blue Pay button", timeout="1", rule="any") is False


def test_visual_action_preserves_provider_errors(tmp_path):
    failure = OpticsError(Code.E0801, message="vision endpoint unavailable")
    model = FakeVisionModel(failure)
    phone = Phone([])
    action = phone_keywords(phone, tmp_path, llm=model).action_keyword

    with pytest.raises(OpticsError) as caught:
        action.press_element("visual:the blue Pay button")

    assert caught.value.code == Code.E0801
    assert len(model.calls) == 1
    assert phone.taps == []


@pytest.mark.parametrize("state", ["visible", "invisible"])
@pytest.mark.parametrize("error_code", [Code.E0501, Code.E0801])
def test_visual_visibility_checks_propagate_provider_and_configuration_errors(tmp_path, state, error_code):
    if error_code == Code.E0501:
        keywords = phone_keywords(Phone([]), tmp_path)
    else:
        failure = OpticsError(error_code, message="vision endpoint unavailable")
        keywords = phone_keywords(Phone([]), tmp_path, llm=FakeVisionModel(failure))

    with pytest.raises(OpticsError) as caught:
        keywords.verifier.is_element("visual:the blue Pay button", state, 1)

    assert caught.value.code == error_code


@pytest.mark.parametrize("error_code", [Code.E0501, Code.E0801])
def test_validate_screen_propagates_visual_provider_and_configuration_errors(tmp_path, error_code):
    if error_code == Code.E0501:
        keywords = phone_keywords(Phone([]), tmp_path)
    else:
        failure = OpticsError(error_code, message="vision endpoint unavailable")
        keywords = phone_keywords(Phone([]), tmp_path, llm=FakeVisionModel(failure))

    with pytest.raises(OpticsError) as caught:
        keywords.verifier.validate_screen("visual:the blue Pay button", timeout="1")

    assert caught.value.code == error_code


@pytest.mark.parametrize("error_code", [Code.E0501, Code.E0801])
def test_visual_element_state_check_propagates_provider_and_configuration_errors(tmp_path, error_code):
    if error_code == Code.E0501:
        keywords = phone_keywords(Phone([]), tmp_path)
    else:
        failure = OpticsError(error_code, message="vision endpoint unavailable")
        keywords = phone_keywords(Phone([]), tmp_path, llm=FakeVisionModel(failure))

    with pytest.raises(OpticsError) as caught:
        keywords.verifier.is_element("visual:the blue Pay button", "enabled", 1)

    assert caught.value.code == error_code


def test_visual_provider_errors_are_not_reported_as_element_not_found():
    failure = OpticsError(Code.E0801, message="vision endpoint unavailable")
    manager, _ = _manager(Phone([Node("Pay", (30, 40))]), FakeVisionModel(failure))

    with pytest.raises(OpticsError) as caught:
        _locate_all(manager, "visual:the blue Pay button")

    assert caught.value.code == Code.E0801
    assert "vision endpoint unavailable" in caught.value.message


def test_unexpected_visual_provider_errors_are_normalized_and_not_hidden():
    manager, _ = _manager(Phone([Node("Pay", (30, 40))]), FakeVisionModel(RuntimeError("provider socket closed")))

    with pytest.raises(OpticsError) as caught:
        _locate_all(manager, "visual:the blue Pay button")

    assert caught.value.code == Code.E0801
    assert "provider socket closed" in caught.value.message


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
        _locate_all(manager, "visual:the missing Pay button")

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
        _locate_all(manager, "visual:a Pay button")

    assert caught.value.code == Code.E0201


@pytest.mark.parametrize(
    "response",
    [
        {"found": True, "ambiguous": False, "x_min": -0.1, "y_min": 0.1, "x_max": 0.5, "y_max": 0.5},
        {"found": True, "ambiguous": False, "x_min": 0.8, "y_min": 0.1, "x_max": 0.2, "y_max": 0.5},
        {"found": True, "ambiguous": False, "x_min": float("nan"), "y_min": 0.1, "x_max": 0.5, "y_max": 0.5},
    ],
)
def test_invalid_model_box_is_rejected_through_public_locator(response):
    model = FakeVisionModel(response)
    manager, _ = _manager(Phone([]), model)

    with pytest.raises(OpticsError) as caught:
        _locate_all(manager, "visual:the Pay button")

    assert caught.value.code == Code.E0801
    assert len(model.calls) == 1


def test_visual_image_preprocessing_bounds_the_long_edge(monkeypatch):
    model = FakeVisionModel(_found_box())
    manager, source = _manager(Phone([]), model)
    source.capture = lambda: np.full((2400, 1200, 3), 255, dtype=np.uint8)
    # This test covers model-image resizing, not screenshot-to-window coordinate mapping.
    monkeypatch.setattr(
        "optics_framework.common.strategies.utils.screenshot_point_to_window",
        lambda *_args: (30, 40),
    )

    _locate_all(manager, "visual:the Pay button")

    encoded = model.calls[0]["images"][0]
    decoded = cv2.imdecode(np.frombuffer(encoded, np.uint8), cv2.IMREAD_COLOR)
    assert max(decoded.shape[:2]) == MAX_VISUAL_IMAGE_EDGE


def test_missing_llm_configuration_fails_only_when_visual_locator_is_used():
    manager, _ = _manager(Phone([Node("Submit", (30, 40))]))

    with pytest.raises(OpticsError) as caught:
        _locate_all(manager, "visual:the blue Pay button")

    assert caught.value.code == Code.E0501


def test_verifier_asserts_mixed_visual_and_text_locators_through_public_api(tmp_path):
    model = FakeVisionModel(_found_box())
    phone = Phone([Node("Submit", (60, 80))])
    verifier = phone_keywords(phone, tmp_path, llm=model).verifier

    assert verifier.assert_presence(
        "visual:the blue Pay button|Submit", timeout_str="1", rule="all"
    ) is True
    assert len(model.calls) == 1
