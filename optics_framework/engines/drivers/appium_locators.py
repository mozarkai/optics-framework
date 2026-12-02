"""Android UiAutomator and iOS predicate locators for the Appium driver.

Importing the driver registers both. A test writes the Appium strategy name, a
colon, and the selector:

``-android uiautomator:new UiSelector().text("Login")``
``-ios predicate string:name == "Login"``

Only an element source that sets ``EXECUTES_NATIVE_LOCATORS`` runs them.
``AppiumFindElement`` does; a page-source lookup cannot evaluate either syntax.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from appium.webdriver.common.appiumby import AppiumBy

from optics_framework.common.locator_registry import register_locator_strategy
from optics_framework.engines.drivers.appium_platforms import ANDROID, IOS

# Before XPath (1), so the platform's own selector is the first strategy that can run it.
_NATIVE_PRIORITY = 0

ANDROID_UIAUTOMATOR_TYPE = "UiAutomator"
IOS_PREDICATE_TYPE = "IOSPredicate"
ANDROID_UIAUTOMATOR_PREFIX = "-android uiautomator:"
IOS_PREDICATE_PREFIX = "-ios predicate string:"


@dataclass(frozen=True)
class _NativeLocator:
    name: str
    element_type: str
    platform: str
    prefix: str
    by: str


_LOCATORS = (
    _NativeLocator(
        "android-uiautomator", ANDROID_UIAUTOMATOR_TYPE, ANDROID,
        ANDROID_UIAUTOMATOR_PREFIX, AppiumBy.ANDROID_UIAUTOMATOR,
    ),
    _NativeLocator(
        "ios-predicate", IOS_PREDICATE_TYPE, IOS,
        IOS_PREDICATE_PREFIX, AppiumBy.IOS_PREDICATE,
    ),
)


def split_native_locator(element: object, platform: str | None = None) -> tuple[str, str] | None:
    """``(by, value)`` when ``element`` uses a platform strategy, else None.

    ``platform`` limits the result to the locators that platform runs. None
    returns a match for any of them, which is how the element type is chosen
    before a session exists. The value may be empty when the colon has nothing
    after it; the caller decides that is not a selector.
    """
    if not isinstance(element, str):
        return None
    stripped = element.strip()
    folded = stripped.lower()
    for spec in _LOCATORS:
        if platform not in (None, spec.platform) or not folded.startswith(spec.prefix):
            continue
        return spec.by, stripped[len(spec.prefix):].strip()
    return None


def _matches_prefix(prefix: str) -> Callable[[str], bool]:
    def matches(element: str) -> bool:
        return isinstance(element, str) and element.strip().lower().startswith(prefix)
    return matches


def _accepts_platform(platform: str) -> Callable[[Any], bool]:
    def accepts(source: Any) -> bool:
        # ``is True``: a mock answers every attribute with something truthy.
        if getattr(source, "EXECUTES_NATIVE_LOCATORS", False) is not True:
            return False
        native = getattr(getattr(source, "driver", None), "native_ui_platform", None)
        return callable(native) and native() == platform
    return accepts


def register_appium_locators() -> None:
    """Publish the Android and iOS locators. A second call replaces them in place."""
    for spec in _LOCATORS:
        register_locator_strategy(
            name=spec.name,
            element_type=spec.element_type,
            priority=_NATIVE_PRIORITY,
            matches=_matches_prefix(spec.prefix),
            accepts=_accepts_platform(spec.platform),
        )


register_appium_locators()
