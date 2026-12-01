"""Flutter widgets in an Appium session of the Flutter Integration driver (``automationName: FlutterIntegration``).

That driver serves the ``-flutter <finder>`` lookups from the app's widget tree and sends every other lookup and
command to UiAutomator2 or XCUITest, so one session reads both trees with no context switch.
"""
from typing import Any

from appium.webdriver.common.appiumby import AppiumBy
from appium.webdriver.webelement import WebElement

from optics_framework.common import utils

AUTOMATION_NAME = "FlutterIntegration"
NOT_A_FLUTTER_SESSION = f"flutter: locators need an Appium session with automationName {AUTOMATION_NAME}"
NOT_A_FLUTTER_SESSION_HINT = (
    f"Set automationName: {AUTOMATION_NAME} on an app built with appium_flutter_server, "
    "or list a text or XPath locator after this one for builds without it."
)
_LOOKUPS = {
    "key": AppiumBy.FLUTTER_INTEGRATION_KEY,
    "text": AppiumBy.FLUTTER_INTEGRATION_TEXT,
    "text-containing": AppiumBy.FLUTTER_INTEGRATION_TEXT_CONTAINING,
    "semantics": AppiumBy.FLUTTER_INTEGRATION_SEMANTICS_LABEL,
    "type": AppiumBy.FLUTTER_INTEGRATION_TYPE,
}


class FlutterWidget(WebElement):
    """A widget the Flutter driver found. It takes typed text itself, so no caption-to-field lookup applies."""


def query(element: str) -> tuple[str, str]:
    """The Appium lookup that a ``flutter:<finder>=<value>`` locator names."""
    finder, value = utils.flutter_finder(element)
    return _LOOKUPS[finder], value


def widget(found: WebElement) -> FlutterWidget:
    return FlutterWidget(found.parent, found.id)


def runs_flutter(capabilities: dict[str, Any]) -> bool:
    # The prefixed name is the one a session request sends, over the options class's own default.
    name = capabilities.get("appium:automationName") or capabilities.get("automationName") or ""
    return str(name).lower() == AUTOMATION_NAME.lower()
