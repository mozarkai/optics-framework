"""Flutter widget finders for an Appium session whose automationName is Flutter.

The finder string is the base64 JSON that appium-flutter-driver already accepts as an element id,
so Press Element, Enter Text, Clear Element Text and Get Text keep using the driver methods they use
for a native element.
"""
import base64
import json
from typing import Any, Optional

from appium.webdriver.webelement import WebElement
from selenium.common.exceptions import WebDriverException

from optics_framework.common import utils
from optics_framework.common.elementsource_interface import ElementSourceInterface
from optics_framework.common.error import Code, ElementNotFound, OpticsError
from optics_framework.common.session_liveness import raise_if_session_dead

# One look. The keyword retries until its own deadline, so this does not wait the whole step.
_LOOK_MS = 1000
_KINDS = {
    "key": "ByValueKey",
    "text": "ByText",
    "type": "ByType",
    "semantics": "BySemanticsLabel",
    "tooltip": "ByTooltipMessage",
}
_LOCATOR_HINT = "Write flutter:key=<ValueKey>, flutter:text=, flutter:type=, flutter:semantics= or flutter:tooltip=."
_SESSION_HINT = (
    "On a native session, add another locator for this element, such as its text, an XPath or an image. "
    "Optics tries each locator in order."
)
_DRIVER_HINT = "Install appium-flutter-driver on the Appium server and set automationName to Flutter."


def _serialize(payload: dict) -> str:
    # The driver decodes this exact compact JSON. Spaces would be a different finder.
    encoded = json.dumps(payload, separators=(",", ":")).encode()
    return base64.b64encode(encoded).decode()


def _finder(element: str) -> str:
    body = element.strip()[len(utils.FLUTTER_PREFIX):]
    kind, sep, value = body.partition("=")
    finder_type = _KINDS.get(kind.strip().lower())
    if sep != "=" or finder_type is None or value == "":
        raise OpticsError(Code.E0205, message=f"'{element}' is not a Flutter locator.", hint=_LOCATOR_HINT)
    if finder_type == "ByValueKey":
        payload = {"finderType": finder_type, "keyValueString": value, "keyValueType": "String"}
    elif finder_type == "BySemanticsLabel":
        payload = {"finderType": finder_type, "isRegExp": False, "label": value}
    elif finder_type == "ByType":
        payload = {"finderType": finder_type, "type": value}
    else:
        payload = {"finderType": finder_type, "text": value}
    return _serialize(payload)


class FlutterWidget(WebElement):
    """A widget the Flutter driver addresses by its finder, not by a native element id."""

    @property
    def tag_name(self) -> str:
        # A server round trip would ask for a native tag. iOS would then treat a failure as a missed switch.
        return "FlutterWidget"

    def get_attribute(self, name: str) -> str | None:
        if name in ("text", "value"):
            return self.text
        return None


class AppiumFlutter(ElementSourceInterface):
    REQUIRED_DRIVER_TYPE = "appium"
    FINDS_FLUTTER = True

    def __init__(self, driver: Optional[Any] = None):
        self.driver = driver

    def capture(self) -> None:
        raise NotImplementedError("AppiumFlutter does not capture the screen. Use appium_screenshot.")

    def get_page_source(self):
        raise NotImplementedError("AppiumFlutter does not read the native page source.")

    def get_interactive_elements(self, filter_config=None, compact: bool = False) -> list:
        raise NotImplementedError("AppiumFlutter does not list the native tree.")

    def can_locate(self, element: str) -> bool:
        return element.strip().lower().startswith(utils.FLUTTER_PREFIX)

    def locate(self, element: str, index: Optional[int] = None) -> FlutterWidget:
        return self._find(element, index, visible=False)

    def check_elements(self, elements: list[str], visible: bool = False) -> list[bool]:
        found = []
        for element in elements:
            try:
                self._find(element, None, visible)
            except OpticsError as exc:
                if exc.code in (Code.E0105, Code.E0205):
                    raise
                found.append(False)
            else:
                found.append(True)
        return found

    def assert_elements(self, elements: Any, timeout: int = 30, rule: str = "any"):
        raise NotImplementedError("AppiumFlutter answers a presence check through check_elements.")

    def _find(self, element: str, index: Optional[int], visible: bool) -> FlutterWidget:
        finder = _finder(element)
        if index not in (None, 0):
            raise OpticsError(
                Code.E0105,
                message=f"A Flutter locator finds the first matching widget, so index {index} is not used.",
                hint="Give that widget its own ValueKey, or match it with flutter:text=.",
            )
        if not self._flutter_session():
            raise OpticsError(
                Code.E0201,
                message=f"'{element}' needs an Appium session whose automationName is Flutter.",
                hint=_SESSION_HINT,
            )
        script = "flutter:waitForTappable" if visible else "flutter:waitFor"
        try:
            self._raw().execute_script(script, finder, _LOOK_MS)
        except Exception as exc:
            raise_if_session_dead(exc)
            hint = _DRIVER_HINT if _unknown_command(exc) else None
            raise ElementNotFound(element, cause=exc, hint=hint) from exc
        return FlutterWidget(self._raw(), finder)

    def _raw(self) -> Any:
        driver = self.driver
        if driver is None:
            raise OpticsError(Code.E0101, message="Appium driver is not initialized for AppiumFlutter.")
        inner = getattr(driver, "driver", None)
        return inner if inner is not None else driver

    def _flutter_session(self) -> bool:
        caps: dict[str, Any] = {}
        driver = self.driver
        if driver is not None:
            configured = getattr(driver, "capabilities", None)
            if isinstance(configured, dict):
                caps.update(configured)
            raw = getattr(driver, "driver", None)
            live = getattr(raw, "capabilities", None) if raw is not None else None
            if isinstance(live, dict):
                caps.update(live)
        for key in ("automationName", "appium:automationName"):
            if str(caps.get(key, "")).strip().lower() == "flutter":
                return True
        return False


def _unknown_command(exc: BaseException) -> bool:
    if not isinstance(exc, WebDriverException):
        return False
    detail = str(exc).lower()
    return "not supported" in detail or "unknown command" in detail or "not implemented" in detail
