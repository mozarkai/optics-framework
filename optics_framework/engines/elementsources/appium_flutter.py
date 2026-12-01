import base64
import json
import re
from typing import Any, Optional
from selenium.common.exceptions import WebDriverException
from optics_framework.common import utils
from optics_framework.common.elementsource_interface import ElementSourceInterface, ScreenPoint
from optics_framework.common.error import Code, ElementNotFound, OpticsError
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.session_liveness import raise_if_session_dead

_FLUTTER_PREFIX = "flutter:"
_LOCATE_TIMEOUT_MS = 500
_CHECK_TIMEOUT_MS = 100
_INTEGRATION_BY = {
    "key": "-flutter key",
    "text": "-flutter text",
    "semantics": "-flutter semantics label",
    "tooltip": "-flutter tooltip",
    "type": "-flutter type",
}
_RENDER_NODE_RE = re.compile(r"^[│├└─\s]*([A-Za-z_]\w*)#[0-9a-fA-F]+\b")
_RENDER_SIZE_RE = re.compile(r"size:\s*Size\(\s*([\d.]+)\s*,\s*([\d.]+)\s*\)")
_RENDER_OFFSET_RE = re.compile(r"offset:\s*Offset\(\s*([\d.]+)\s*,\s*([\d.]+)\s*\)")
_RENDER_TEXT_RE = re.compile(r'(?:text|label):\s*"([^"]*)"')


def parse_flutter_locator(element: str) -> Optional[tuple[str, str]]:
    """Parse an Optics locator into ``(kind, value)`` for Flutter, or ``None`` if not Flutter-compatible."""
    raw = element.strip()
    if not raw:
        return None
    lower = raw.lower()
    explicit_flutter = lower.startswith(_FLUTTER_PREFIX)
    body = raw[len(_FLUTTER_PREFIX):].strip() if explicit_flutter else raw
    body_lower = body.lower()

    for kind in ("key", "semantics", "tooltip", "type"):
        prefix = f"{kind}="
        if body_lower.startswith(prefix):
            value = body[len(prefix):].strip()
            return (kind, value) if value else None

    if explicit_flutter:
        if body_lower.startswith("text="):
            value = body[5:].strip()
            return ("text", value) if value else None
        return ("text", body) if body else None

    if utils.determine_element_type(raw) == "Text":
        value = utils.without_prefix(raw, "text=").strip()
        return ("text", value) if value else None
    return None


def serialize_flutter_finder(kind: str, value: str) -> str:
    """Serialize a Flutter finder into the base64 JSON payload expected by Appium Flutter Driver."""
    if kind == "key":
        payload: dict[str, Any] = {
            "finderType": "ByValueKey",
            "keyValueString": value,
            "keyValueType": "String",
        }
    elif kind == "text":
        payload = {"finderType": "ByText", "text": value}
    elif kind == "semantics":
        payload = {"finderType": "BySemanticsLabel", "label": value, "isRegExp": False}
    elif kind == "tooltip":
        payload = {"finderType": "ByTooltipMessage", "text": value}
    elif kind == "type":
        payload = {"finderType": "ByType", "type": value}
    else:
        raise ValueError(f"Unsupported Flutter finder kind: {kind}")
    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.b64encode(encoded).decode("ascii")


def parse_render_tree(render_tree: Any) -> list[dict[str, Any]]:
    """Extract widget entries from ``flutter:getRenderTree`` output for screen inspection."""
    if not isinstance(render_tree, str) or not render_tree.strip():
        return []
    elements: list[dict[str, Any]] = []
    current: Optional[dict[str, Any]] = None
    offset: Optional[tuple[int, int]] = None
    size: Optional[tuple[int, int]] = None

    def flush() -> None:
        if current is None:
            return
        if offset is not None and size is not None:
            x, y = offset
            w, h = size
            current["bounds"] = f"[{x},{y}][{x + w},{y + h}]"
        if current.get("text") or current.get("bounds"):
            elements.append(current)

    for line in render_tree.splitlines():
        node_match = _RENDER_NODE_RE.match(line)
        if node_match:
            flush()
            current = {"class": node_match.group(1), "actions": ["tap"]}
            offset = None
            size = None
            continue
        if current is None:
            continue
        if text_match := _RENDER_TEXT_RE.search(line):
            current.setdefault("text", text_match.group(1))
        if off_match := _RENDER_OFFSET_RE.search(line):
            offset = (round(float(off_match.group(1))), round(float(off_match.group(2))))
        if size_match := _RENDER_SIZE_RE.search(line):
            size = (round(float(size_match.group(1))), round(float(size_match.group(2))))
    flush()
    return elements


class AppiumFlutter(ElementSourceInterface):
    """Locates Flutter widgets on Android and iOS via Appium Flutter Driver and returns screen coordinates."""

    REQUIRED_DRIVER_TYPE = "appium"
    SUPPLEMENTS_SCREEN_ELEMENTS = True

    def __init__(self, driver: Any = None):
        self.driver = driver

    def capture(self):
        raise NotImplementedError("AppiumFlutter does not capture screenshots.")

    def can_locate(self, element: str) -> bool:
        if self.driver is None:
            return False
        if parse_flutter_locator(element) is None:
            return False
        if utils.determine_element_type(element) == "Flutter":
            return True
        return bool(self.driver.has_flutter_context())

    def locate(self, element: str, index: int | None = None) -> ScreenPoint | None:
        if not self.can_locate(element):
            return None
        parsed = parse_flutter_locator(element)
        if parsed is None:
            return None
        kind, value = parsed
        position = index or 0
        with self.driver.flutter_context() as driver:
            if self._prefers_integration_find(driver) or position > 0:
                point = self._locate_via_integration(driver, element, kind, value, position)
                if point is not None:
                    return point
                if position > 0:
                    raise OpticsError(
                        Code.E0201,
                        message=f"'{element}' index {position} requires multi-match FlutterIntegration support.",
                    )
            return self._locate_via_finder(driver, element, kind, value)

    @staticmethod
    def _prefers_integration_find(driver: Any) -> bool:
        caps = getattr(driver, "capabilities", None) or {}
        return str(caps.get("automationName", "")).strip().lower() == "flutterintegration"

    def _locate_via_integration(
        self, driver: Any, element: str, kind: str, value: str, position: int
    ) -> Optional[ScreenPoint]:
        by = _INTEGRATION_BY.get(kind)
        if by is None:
            return None
        try:
            matches = driver.find_elements(by, value)
        except WebDriverException as e:
            raise_if_session_dead(e)
            return None
        if not matches:
            raise ElementNotFound(element)
        if not 0 <= position < len(matches):
            raise OpticsError(
                Code.E0201,
                message=f"'{element}' matched {len(matches)} Flutter widget(s); index {position} is out of range.",
            )
        target = matches[position]
        rect = getattr(target, "rect", None) or {}
        if not all(k in rect for k in ("x", "y", "width", "height")):
            raise ElementNotFound(element)
        text = getattr(target, "text", None)
        return ScreenPoint(
            round(rect["x"] + rect["width"] / 2),
            round(rect["y"] + rect["height"] / 2),
            text=text if isinstance(text, str) else None,
        )

    def _locate_via_finder(self, driver: Any, element: str, kind: str, value: str) -> ScreenPoint:
        finder = serialize_flutter_finder(kind, value)
        try:
            driver.execute_script("flutter:waitFor", finder, _LOCATE_TIMEOUT_MS)
            center = driver.execute_script("flutter:getCenter", finder)
        except WebDriverException as e:
            raise_if_session_dead(e)
            raise ElementNotFound(element) from e
        if not isinstance(center, dict) or "dx" not in center or "dy" not in center:
            raise ElementNotFound(element)
        text: Optional[str] = None
        try:
            raw_text = driver.execute_script("flutter:getText", finder)
            if isinstance(raw_text, str):
                text = raw_text
        except WebDriverException as e:
            raise_if_session_dead(e)
        return ScreenPoint(round(center["dx"]), round(center["dy"]), text=text)

    def assert_elements(self, elements: Any, timeout: int = 30, rule: str = "any") -> tuple[bool, str]:
        return self._assert_once(elements, rule, visible=False)

    def assert_elements_visible(self, elements: Any, timeout: int = 30, rule: str = "any") -> tuple[bool, str]:
        return self._assert_once(elements, rule, visible=True)

    def _assert_once(self, elements: Any, rule: str, visible: bool) -> tuple[bool, str]:
        if rule not in ("any", "all"):
            raise ValueError("Invalid rule. Use 'any' or 'all'.")
        if not (all if rule == "all" else any)(self.check_elements(elements, visible)):
            raise TimeoutError(f"Flutter elements not found based on rule '{rule}': {elements}")
        return True, utils.get_timestamp()

    def check_elements(self, elements: list[str], visible: bool = False) -> list[bool]:
        parsed_list = [parse_flutter_locator(el) for el in elements]
        if self.driver is None or not self.driver.has_flutter_context():
            return [False] * len(parsed_list)
        try:
            with self.driver.flutter_context() as driver:
                return [self._is_present(driver, item, visible=visible) if item is not None else False for item in parsed_list]
        except OpticsError as e:
            raise_if_session_dead(e)
            internal_logger.debug(f"AppiumFlutter: no Flutter context available: {e}")
        except WebDriverException as e:
            raise_if_session_dead(e)
            internal_logger.debug(f"AppiumFlutter: could not check Flutter elements: {e.msg}")
        return [False] * len(parsed_list)

    def _is_present(self, driver: Any, item: tuple[str, str], *, visible: bool = False) -> bool:
        kind, value = item
        if self._prefers_integration_find(driver):
            by = _INTEGRATION_BY.get(kind)
            if by is not None:
                try:
                    matches = driver.find_elements(by, value)
                except WebDriverException as e:
                    raise_if_session_dead(e)
                    return False
                if not matches:
                    return False
                return any(self._is_integration_element_visible(driver, m) for m in matches) if visible else True
        finder = serialize_flutter_finder(kind, value)
        try:
            driver.execute_script("flutter:waitFor", finder, _CHECK_TIMEOUT_MS)
            if not visible:
                return True
            top_left = driver.execute_script("flutter:getOffset", finder, {"offsetType": "topLeft"})
            bottom_right = driver.execute_script("flutter:getOffset", finder, {"offsetType": "bottomRight"})
            return self._has_positive_bounds(top_left, bottom_right, driver=driver)
        except WebDriverException as e:
            raise_if_session_dead(e)
            return False

    @classmethod
    def _is_integration_element_visible(cls, driver: Any, element: Any) -> bool:
        displayed = getattr(element, "is_displayed", None)
        if callable(displayed) and not displayed():
            return False
        rect = getattr(element, "rect", None) or {}
        x, y = rect.get("x", 0), rect.get("y", 0)
        width, height = rect.get("width", 0), rect.get("height", 0)
        if width <= 0 or height <= 0:
            return False
        return cls._intersects_viewport(x, y, x + width, y + height, driver)

    @classmethod
    def _has_positive_bounds(cls, top_left: Any, bottom_right: Any, *, driver: Any = None) -> bool:
        if not isinstance(top_left, dict) or not isinstance(bottom_right, dict):
            return False
        x1, y1 = top_left.get("dx"), top_left.get("dy")
        x2, y2 = bottom_right.get("dx"), bottom_right.get("dy")
        if not all(isinstance(v, (int, float)) for v in (x1, y1, x2, y2)):
            return False
        if x2 <= x1 or y2 <= y1:
            return False
        return cls._intersects_viewport(x1, y1, x2, y2, driver)

    @staticmethod
    def _intersects_viewport(x1: float, y1: float, x2: float, y2: float, driver: Any) -> bool:
        if x2 <= 0 or y2 <= 0:
            return False
        get_size = getattr(driver, "get_window_size", None)
        if not callable(get_size):
            return True
        try:
            win = get_size()
        except WebDriverException as e:
            raise_if_session_dead(e)
            return True
        if not isinstance(win, dict):
            return True
        win_w, win_h = win.get("width", 0), win.get("height", 0)
        return (win_w <= 0 or x1 < win_w) and (win_h <= 0 or y1 < win_h)

    def get_interactive_elements(self, filter_config: Optional[list[str]] = None, compact: bool = False) -> list[dict[str, Any]]:
        if self.driver is None or not self.driver.has_flutter_context():
            return []
        try:
            with self.driver.flutter_context() as driver:
                tree = driver.execute_script("flutter:getRenderTree")
        except (OpticsError, WebDriverException) as e:
            raise_if_session_dead(e)
            return []
        return parse_render_tree(tree)
