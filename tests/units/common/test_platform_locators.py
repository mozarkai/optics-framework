"""Unit tests for platform-native locator classification, routing, and driver extensibility."""
from types import SimpleNamespace
from typing import Any, Optional, Tuple
import numpy as np
import pytest

from optics_framework.api.verifier import Verifier
from optics_framework.common import keyword_outcome, utils
from optics_framework.common.driver_interface import DriverInterface
from optics_framework.common.elementsource_interface import ElementSourceInterface
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.strategies import PlatformStrategy, StrategyManager
from optics_framework.engines.elementsources.playwright_find_element import PlaywrightFindElement


def _make_verifier(driver: DriverInterface, source: ElementSourceInterface) -> Verifier:
    builder = SimpleNamespace(
        get_driver=lambda: InstanceFallback([driver]),
        get_element_source=lambda: InstanceFallback([source]),
        get_image_detection=lambda: None,
        get_text_detection=lambda: None,
        session_config=SimpleNamespace(save_captures=False, capture_dir=None),
        event_sdk=SimpleNamespace(capture_event=lambda *a, **kw: None),
        session=None,
    )
    return Verifier(builder)


@pytest.mark.parametrize(
    ("locator", "expected_type"),
    [
        # Appium native platform prefixes
        ('uiautomator=new UiSelector().text("Save")', "Platform"),
        ('UIAUTOMATOR=new UiSelector().resourceId("ok")', "Platform"),
        ("predicate=label == 'Continue' AND enabled == 1", "Platform"),
        ("classchain=**/XCUIElementTypeButton[`label == 'Save'`]", "Platform"),
        ("accessibility_id=checkout_button", "Platform"),
        # Playwright native/semantic/frame prefixes & Optics aliases
        ('role=button[name="Submit"]', "Platform"),
        ("label=Email Address", "Platform"),
        ("placeholder=Search products", "Platform"),
        ("alt=Company Logo", "Platform"),
        ("title=Close modal", "Platform"),
        ("id=login-btn", "Platform"),
        ("data-testid=primary-cta", "Platform"),
        ("data-test=order-row", "Platform"),
        ("data-test-id=nav-home", "Platform"),
        ("testid=hero-banner", "Platform"),
        ('frame=#payment >> role=button[name="Pay"]', "Platform"),
        ("loc=css:.submit-btn", "Platform"),
        ('loc=role:button[name="Save"]', "Platform"),
        ("loc=href:/pricing", "Platform"),
        # Existing classifications and escape hatches remain unchanged
        ("text=uiautomator=literal label", "Text"),
        ("text_only:role=button", "Text"),
        ("xpath=//android.widget.Button", "XPath"),
        ("css=.button.primary", "CSS"),
        ("id:login_button", "XPath"),
        ("android.widget.Button", "Class"),
        ("XCUIElementTypeButton", "Class"),
        ("assets/logo.png", "Image"),
        ("Sign In", "Text"),
    ],
)
def test_determine_element_type_handles_platform_and_legacy_locators(locator: str, expected_type: str):
    assert utils.determine_element_type(locator) == expected_type


def test_split_locators_preserves_pipes_inside_platform_expressions():
    raw = (
        'uiautomator=new UiSelector().text("Yes|No") | '
        "predicate=name == 'A|B' | "
        'frame=#frame >> role=button[name="Save"] | '
        "Save"
    )
    parts = [p.strip() for p in utils.split_locators(raw)]
    assert parts == [
        'uiautomator=new UiSelector().text("Yes|No")',
        "predicate=name == 'A|B'",
        'frame=#frame >> role=button[name="Save"]',
        "Save",
    ]
    assert [utils.determine_element_type(p) for p in parts] == [
        "Platform",
        "Platform",
        "Platform",
        "Text",
    ]


class _CustomNativeDriver(DriverInterface):
    """Test driver registering its own locator prefix and implementing ``locate_platform``."""

    LOCATOR_PREFIXES = ("customid=",)

    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    def launch_app(self, app_identifier=None, app_activity=None, event_name=None):
        return None

    def launch_other_app(self, app_name, event_name=None):
        return None

    def start_webview_session(self, url, event_name=None):
        return None

    def get_app_version(self):
        return "1.0"

    def press_element(self, element, repeat=1, event_name=None):
        return None

    def press_coordinates(self, coor_x, coor_y, repeat=1, event_name=None):
        return None

    def press_percentage_coordinates(self, percentage_x, percentage_y, repeat=1, event_name=None):
        return None

    def enter_text(self, text, event_name=None):
        return None

    def enter_text_element(self, element, text, event_name=None):
        return None

    def clear_text(self, event_name=None):
        return None

    def clear_text_element(self, element, event_name=None):
        return None

    def enter_text_using_keyboard(self, text, event_name=None):
        return None

    def press_keycode(self, keycode, event_name=None):
        return None

    def swipe(self, x_coor, y_coor, direction, swipe_length, event_name=None):
        return None

    def swipe_percentage(self, x_percentage, y_percentage, direction, swipe_percentage, event_name=None):
        return None

    def swipe_element(self, element, direction, swipe_length, event_name=None):
        return None

    def scroll(self, direction, duration, event_name=None):
        return None

    def scroll_from_element(self, element, direction, scroll_length, event_name=None):
        return None

    def get_text_element(self, element):
        return ""

    def execute_script(self, script, *args, event_name=None):
        return None

    def force_terminate_app(self, app_name, event_name=None):
        return None

    def terminate(self):
        return None

    def get_driver_session_id(self):
        return "custom-session"

    def locate_platform(self, element: str, index: int = 0) -> Any:
        self.calls.append((element, index))
        if element == "customid=missing":
            return None
        return {"matched": element, "index": index}


class _ScreenshotOnlySource(ElementSourceInterface):
    """Minimal source attached to a custom driver; does not implement ``locate`` itself."""

    def __init__(self, driver: DriverInterface) -> None:
        self.driver = driver

    def capture(self) -> np.ndarray:
        return np.zeros((10, 10, 3), dtype=np.uint8)

    def capture_screenshot(self, strategy: str = "default") -> Optional[np.ndarray]:
        return self.capture()

    def get_page_source(self) -> Tuple[str, str]:
        raise NotImplementedError

    def get_interactive_elements(self, filter_config=None):
        raise NotImplementedError

    def locate(self, element: Any, index: int | None = None):
        raise NotImplementedError

    def assert_elements(self, elements: Any, timeout: int = 30, rule: str = "any") -> None:
        raise NotImplementedError

    def assert_elements_visible(self, elements: Any, timeout: int = 30, rule: str = "any") -> None:
        raise NotImplementedError


class _RecordingTextDetection:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def detect_text(self, image, element=None):
        self.calls.append(str(element))
        return None, []

    def find_element(self, image, text, index=0, strict=False):
        self.calls.append(text)
        return None


def test_custom_driver_registers_prefix_and_routes_through_platform_strategy():
    assert utils.determine_element_type("customid=submit_btn") == "Platform"
    driver = _CustomNativeDriver()
    ocr = _RecordingTextDetection()
    manager = StrategyManager(
        element_source=_ScreenshotOnlySource(driver),
        text_detection=ocr,
        image_detection=None,
    )

    assert any(isinstance(s, PlatformStrategy) for s in manager.locator_strategies)
    results = list(manager.locate("customid=submit_btn", index=2))
    assert len(results) == 1
    assert isinstance(results[0].strategy, PlatformStrategy)
    assert results[0].value == {"matched": "customid=submit_btn", "index": 2}
    assert driver.calls == [("customid=submit_btn", 2)]
    assert ocr.calls == []


def test_custom_driver_rejects_foreign_prefix_without_calling_ocr():
    driver = _CustomNativeDriver()
    ocr = _RecordingTextDetection()
    manager = StrategyManager(
        element_source=_ScreenshotOnlySource(driver),
        text_detection=ocr,
        image_detection=None,
    )

    assert driver.can_locate_platform("customid=ok") is True
    assert driver.can_locate_platform("uiautomator=foo") is False

    matches = manager.locate("uiautomator=foo")
    with pytest.raises(OpticsError) as caught:
        next(matches)
    assert caught.value.code == Code.E0201
    assert driver.calls == []
    assert ocr.calls == []


def test_custom_driver_platform_assertion_and_verifier_grouping():
    driver = _CustomNativeDriver()
    verifier = _make_verifier(driver, _ScreenshotOnlySource(driver))
    grouped = verifier._group_elements_by_type([
        "customid=submit_btn",
        "//button",
        "Continue",
        "btn.png",
    ])
    assert grouped == {
        "Platform": ["customid=submit_btn"],
        "Text": ["Continue"],
        "XPath": ["//button"],
        "Image": ["btn.png"],
    }

    assert verifier.assert_presence("customid=submit_btn", timeout_str="1", fail=False) is True
    assert driver.calls == [("customid=submit_btn", 0)]


class _CustomElementSource(ElementSourceInterface):
    """Source declaring its own locator prefix and direct ``locate`` implementation."""

    LOCATOR_PREFIXES = ("widgetid=",)

    def __init__(self) -> None:
        self.calls: list[tuple[str, int | None]] = []

    def capture(self) -> np.ndarray:
        raise NotImplementedError

    def capture_screenshot(self, strategy: str = "default") -> Optional[np.ndarray]:
        raise NotImplementedError

    def get_page_source(self) -> Tuple[str, str]:
        raise NotImplementedError

    def get_interactive_elements(self, filter_config=None):
        raise NotImplementedError

    def locate(self, element: Any, index: int | None = None):
        self.calls.append((element, index))
        return {"widget": element}

    def assert_elements(self, elements: Any, timeout: int = 30, rule: str = "any") -> None:
        raise NotImplementedError

    def assert_elements_visible(self, elements: Any, timeout: int = 30, rule: str = "any") -> None:
        raise NotImplementedError


def test_custom_element_source_prefix_routes_through_platform_strategy():
    source = _CustomElementSource()
    manager = StrategyManager(element_source=source, text_detection=None, image_detection=None)

    assert utils.determine_element_type("widgetid=banner") == "Platform"
    result = next(manager.locate("widgetid=banner"))
    assert isinstance(result.strategy, PlatformStrategy)
    assert result.value == {"widget": "widgetid=banner"}
    assert source.calls == [("widgetid=banner", 0)]


def test_playwright_platform_prefixes_filter_cleanly_and_never_fall_back_to_ocr(monkeypatch):
    source = PlaywrightFindElement(driver=SimpleNamespace(page=object()))
    ocr = _RecordingTextDetection()
    manager = StrategyManager(element_source=source, text_detection=ocr, image_detection=None)

    assert source.can_locate('role=button[name="Save"]') is True
    assert source.can_locate('uiautomator=new UiSelector().text("Save")') is False

    seen: list[str] = []
    monkeypatch.setattr(
        "optics_framework.engines.drivers.playwright_locator.find",
        lambda driver, element, **kwargs: (seen.append(element), None)[1],
    )

    matches = manager.locate('role=button[name="Missing"]')
    with pytest.raises(OpticsError) as caught:
        next(matches)
    assert caught.value.code == Code.E0201
    assert seen == ['role=button[name="Missing"]']
    assert ocr.calls == []


def test_keyword_outcome_labels_platform_strategy():
    with keyword_outcome.capture() as out:
        keyword_outcome.looked(PlatformStrategy(_CustomElementSource()), True)
    assert out.strategy == "Platform"


class _SessionDeadError(RuntimeError):
    """Sentinel error simulating a terminated driver session."""


def test_check_platform_elements_reraises_dead_session_error():
    class _DeadSessionDriver(_CustomNativeDriver):
        LOCATOR_PREFIXES = ("deadcheck=",)

        @classmethod
        def is_dead_session_error(cls, exc: BaseException) -> bool:
            return isinstance(exc, _SessionDeadError)

        def locate_platform(self, element: str, index: int = 0) -> Any:
            raise _SessionDeadError("session terminated")

    driver = _DeadSessionDriver()
    with pytest.raises(OpticsError) as caught:
        driver.check_platform_elements(["deadcheck=submit"])
    assert caught.value.code == Code.E0106


def test_driver_platform_source_visibility_assertion_checks_actual_capability():
    class _VisiblePlatformDriver(_CustomNativeDriver):
        LOCATOR_PREFIXES = ("vischeck=",)

        def __init__(self) -> None:
            super().__init__()
            self.visibility_calls: list[tuple[list[str], bool]] = []

        def check_platform_elements(self, elements: list[str], visible: bool = False) -> list[bool]:
            self.visibility_calls.append((list(elements), visible))
            return [True for _ in elements]

    driver = _VisiblePlatformDriver()
    verifier = _make_verifier(driver, _ScreenshotOnlySource(driver))

    assert verifier.assert_visibility("vischeck=submit", timeout_str="1", fail=False) is True
    assert driver.visibility_calls == [(["vischeck=submit"], True)]


def test_driver_without_visibility_override_still_rejects_visibility_assertion():
    driver = _CustomNativeDriver()
    verifier = _make_verifier(driver, _ScreenshotOnlySource(driver))

    with pytest.raises(OpticsError) as caught:
        verifier.assert_visibility("customid=submit_btn", timeout_str="1", fail=True)
    assert caught.value.code == Code.E0201


def test_source_without_visibility_support_still_rejects_visibility_assertion():
    source = _CustomElementSource()
    manager = StrategyManager(element_source=source, text_detection=None, image_detection=None)

    with pytest.raises(OpticsError) as caught:
        manager.assert_visibility(["widgetid=banner"], "Platform", timeout=1)
    assert caught.value.code == Code.E0201
