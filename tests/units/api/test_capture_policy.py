"""Opt-in screenshot policy keeps failure evidence without pre-capturing successful lookups."""

import pytest

from optics_framework.common.config_handler import Config
from optics_framework.common import fallback, test_context
from optics_framework.common.error import Code, OpticsError
from tests.units.fakes import Node, Phone, phone_keywords


def test_capture_policy_off_disables_regular_capture_directory(tmp_path):
    config = Config(execution_output_path=str(tmp_path), capture_policy="off")
    assert config.capture_dir is None
    assert config.evidence_dir == str(tmp_path)
    assert Config(execution_output_path=str(tmp_path), save_captures=False).evidence_dir is None
    assert Config(execution_output_path=str(tmp_path), capture_policy="always").capture_dir == str(tmp_path)
    assert Config(execution_output_path=str(tmp_path), capture_policy="on_failure").capture_dir == str(tmp_path)


def test_on_failure_skips_eager_screenshot_for_successful_native_lookup(tmp_path, fake_time):
    phone = Phone([Node("Checkout", (50, 50), web=True)])
    action = phone_keywords(phone, tmp_path).action_keyword
    action._capture_policy = "on_failure"

    action.press_element("Checkout")

    assert phone.taps == [(50, 50)]
    assert phone.captures == 0
    assert list(tmp_path.glob("*failure*")) == []


def test_on_failure_retains_failure_screenshot(tmp_path, fake_time):
    phone = Phone([])
    action = phone_keywords(phone, tmp_path).action_keyword
    action._capture_policy = "on_failure"

    with pytest.raises(OpticsError):
        action.press_element("Absent")

    assert phone.captures >= 1
    assert list(tmp_path.glob("*press_element_failure.jpg")), "Failed action must save a screenshot"


def test_on_failure_keeps_camera_based_lookup_working(tmp_path, fake_time):
    phone = Phone([Node("Pay", (60, 80), ocr=True)])
    action = phone_keywords(phone, tmp_path, ocr=True, camera=True).action_keyword
    action._capture_policy = "on_failure"

    action.press_element("Pay")

    assert phone.taps == [(60, 80)]
    assert phone.captures >= 1


@pytest.mark.parametrize("nodes,source,target", [
    ([Node("Source", (20, 20))], "Source", "Missing"),
    ([Node("Target", (80, 80))], "Missing", "Target"),
])
def test_on_failure_saves_failed_drag_evidence(tmp_path, fake_time, nodes, source, target):
    phone = Phone(nodes)
    action = phone_keywords(phone, tmp_path).action_keyword
    action._capture_policy = "on_failure"

    with pytest.raises(OpticsError):
        action.drag_element(source, target)

    assert list(tmp_path.glob("*drag_element_failure.jpg"))


@pytest.mark.parametrize(("policy", "captures"), [("on_failure", 0), ("always", 1)])
def test_native_assertion_capture_policy(tmp_path, fake_time, policy, captures):
    phone = Phone([Node("Checkout", (50, 50), web=True)])
    verifier = phone_keywords(phone, tmp_path, capture_policy=policy, save_captures=True).verifier

    verifier.validate_element("Checkout", timeout="0")

    assert phone.captures == captures
    assert len(list(tmp_path.glob("*.jpg"))) == captures


@pytest.mark.parametrize(("visible", "state", "code"), [
    (False, "invisible", None),
    (True, "invisible", Code.E0401),
    (False, "visible", Code.E0401),
])
def test_visibility_saves_only_final_failure(tmp_path, fake_time, visible, state, code):
    phone = Phone([Node("Checkout", (50, 50), web=True)] if visible else [])
    verifier = phone_keywords(phone, tmp_path, capture_policy="on_failure", save_captures=True).verifier

    if code is None:
        verifier.is_element("Checkout", state, 0)
    else:
        with pytest.raises(OpticsError) as error:
            verifier.is_element("Checkout", state, 0)
        assert error.value.code == code

    assert phone.captures == (0 if code is None else 1)
    assert len(list(tmp_path.glob("*is_element_failure.jpg"))) == (0 if code is None else 1)


def test_visibility_fallback_does_not_save_intermediate_miss(tmp_path, fake_time):
    phone = Phone([Node("Checkout", (50, 50), web=True)])
    verifier = phone_keywords(phone, tmp_path, capture_policy="on_failure", save_captures=True).verifier

    fallback.run([["Missing", "Checkout"]], lambda combo: verifier.is_element(combo[0], "visible", 0), "visibility")

    assert phone.captures == 0
    assert not list(tmp_path.glob("*.jpg"))


def test_absence_checks_all_fallback_locators(tmp_path, fake_time):
    phone = Phone([Node("Checkout", (50, 50), web=True)])
    verifier = phone_keywords(phone, tmp_path, capture_policy="on_failure", save_captures=True).verifier

    def check(combo):
        token = test_context.fallback_alternatives.set({"element": ("Missing", "Checkout")})
        try:
            verifier.is_element(combo[0], "invisible", 0)
        finally:
            test_context.fallback_alternatives.reset(token)

    with pytest.raises(OpticsError) as error:
        fallback.run([["Missing", "Checkout"]], check, "visibility")

    assert error.value.code == Code.E0401
    assert phone.captures == 1
    assert len(list(tmp_path.glob("*is_element_failure.jpg"))) == 1


def test_on_failure_retains_vision_assertion_evidence(tmp_path, fake_time):
    phone = Phone([Node("Pay", (60, 80), ocr=True)])
    verifier = phone_keywords(phone, tmp_path, ocr=True, camera=True,
                              capture_policy="on_failure", save_captures=True).verifier

    verifier.validate_element("TEXT_ONLY:Pay", timeout="1")

    assert phone.captures >= 1
    assert list(tmp_path.glob("*detection_result.jpg"))


def test_screenshot_error_preserves_invisibility_error(tmp_path, fake_time, monkeypatch):
    phone = Phone([Node("Checkout", (50, 50), web=True)])
    keywords = phone_keywords(phone, tmp_path, capture_policy="on_failure", save_captures=True)
    attempted = []

    def unavailable():
        attempted.append(True)
        raise RuntimeError("camera unavailable")

    monkeypatch.setattr(keywords.action_keyword.strategy_manager, "capture_screenshot", unavailable)
    with pytest.raises(OpticsError, match="visible but expected invisible") as error:
        keywords.verifier.is_element("Checkout", "invisible", 0)

    assert error.value.code == Code.E0401
    assert attempted == [True]
    assert not list(tmp_path.glob("*.jpg"))


@pytest.mark.parametrize("keyword", ["validate_screen", "assert_presence"])
def test_successful_false_probe_does_not_save_failure(tmp_path, fake_time, keyword):
    phone = Phone([])
    verifier = phone_keywords(phone, tmp_path, capture_policy="on_failure", save_captures=True).verifier
    options = {"fail": False} if keyword == "assert_presence" else {}

    assert getattr(verifier, keyword)("android.widget.Button", "0", **options) is False
    assert phone.captures == 0
    assert not list(tmp_path.glob("*.jpg"))

def test_drag_fallback_does_not_save_intermediate_miss(tmp_path, fake_time):
    phone = Phone([Node("Source", (20, 20)), Node("Target", (80, 80))])
    action = phone_keywords(phone, tmp_path, capture_policy="on_failure", save_captures=True).action_keyword

    fallback.run([["Missing", "Source"]], lambda combo: action.drag_element(combo[0], "Target"), "drag")

    assert phone.drags == [((20, 20), (80, 80))]
    assert not list(tmp_path.glob("*drag_element_failure.jpg"))

def test_drag_target_fallback_does_not_save_intermediate_miss(tmp_path, fake_time):
    phone = Phone([Node("Source", (20, 20)), Node("Target", (80, 80))])
    action = phone_keywords(phone, tmp_path, capture_policy="on_failure", save_captures=True).action_keyword

    fallback.run([["Missing", "Target"]], lambda combo: action.drag_element("Source", combo[0]), "drag")

    assert phone.drags == [((20, 20), (80, 80))]
    assert not list(tmp_path.glob("*failure.jpg"))
