import time
from typing import Optional, Any, List, Tuple, Callable
from appium.webdriver.webdriver import WebDriver
from appium.webdriver.common.appiumby import AppiumBy
from selenium.common.exceptions import WebDriverException
from selenium.common.exceptions import NoSuchElementException
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.error import ElementNotFound, OpticsError, Code, plain
from optics_framework.common.elementsource_interface import ElementSourceInterface
from optics_framework.common import utils
from optics_framework.common.session_liveness import raise_if_session_dead
from optics_framework.engines.drivers.appium import largest_part
from optics_framework.common.page_masking import masked_appium_source


class AppiumFindElement(ElementSourceInterface):
    REQUIRED_DRIVER_TYPE = "appium"

    def _require_driver(self) -> WebDriver:
        if self.driver is None:
            internal_logger.error("Appium driver is not initialized for AppiumFindElement.")
            raise OpticsError(Code.E0101, message="Appium driver is not initialized for AppiumFindElement.")
        if hasattr(self.driver, "driver"):
            return self.driver.driver
        return self.driver

    def get_page_source(self) -> Tuple[str, str]:
        """Return ``(page_source, timestamp)`` for the current screen."""
        self._require_driver()
        self.tree, page_source = masked_appium_source(self.driver, str(utils.appium_page_source(self.driver)))
        timestamp = utils.get_timestamp()
        if self.tree is not None:
            self.root = self.tree.getroot()
        else:
            self.root = None
        return str(page_source), str(timestamp)

    def can_locate(self, element: str) -> bool:
        element_type = utils.determine_element_type(element)
        if element_type == "XPath":
            return not (utils.is_dom_only_xpath(element) and self.driver is not None and self.driver.native_ui_platform())
        return element_type in ("Text", "Class") or (element_type == "CSS" and self._web_page())

    def _web_page(self) -> bool:
        """Whether the session's own context is a web page (a TV app, an iOS browser or web view), so the DOM is what it finds in."""
        return bool(getattr(self.driver, "is_web_page", lambda: False)())

    def _query(self, element: str, element_type: str) -> tuple[str, str]:
        """How the driver looks ``element`` up; on a web page the DOM holds the text."""
        if element_type == "CSS":
            return AppiumBy.CSS_SELECTOR, utils.without_prefix(element, "css=")
        if element_type == "Class":
            return AppiumBy.CLASS_NAME, element
        text = utils.without_prefix(element, "text=")
        if self._web_page():
            return AppiumBy.XPATH, utils.dom_text_xpath(text)
        return AppiumBy.ACCESSIBILITY_ID, text

    def locate(self, element: str, index: Optional[int] = None) -> Any:
        """Return the located WebElement handle, or ``None`` for unsupported element types (such as images); raises when a supported locator misses."""
        driver = self._require_driver()
        element_type = utils.determine_element_type(element)

        if element_type == 'Image':
            return None
        elif element_type == 'XPath':
            return self._locate_xpath(driver, element)
        elif element_type in ('Text', 'Class') or (element_type == 'CSS' and self._web_page()):
            by, value = self._query(element, element_type)
            position = 0 if index is None else index
            try:
                found_element = self._find_nth(driver, by, value, position)
            except NoSuchElementException as e:
                raise ElementNotFound(element, cause=e) from e
            except Exception as e:
                internal_logger.exception(f"Unexpected error finding element {element}: {e}")
                raise ElementNotFound(element, cause=e) from e
            if found_element is None:
                raise ElementNotFound(element)
            return found_element
        return None

    def _locate_xpath(self, driver: Any, element: str) -> Any:
        try:
            found_element = driver.find_element(AppiumBy.XPATH, utils.without_prefix(element, utils.XPATH_PREFIX))
        except (AttributeError, TypeError) as e:
            internal_logger.error('Error finding element: %s', element, exc_info=True)
            raise ElementNotFound(element, cause=e) from e
        return found_element or None

    def count(self, element: str) -> Optional[int]:
        element_type = utils.determine_element_type(element)
        if element_type == "XPath":
            query = (AppiumBy.XPATH, utils.without_prefix(element, utils.XPATH_PREFIX))
        elif self.can_locate(element):
            query = self._query(element, element_type)
        else:
            return None
        return len(self._require_driver().find_elements(*query))

    @staticmethod
    def _find_nth(driver: WebDriver, by: str, value: str, position: int) -> Any:
        """The match at ``position`` or None; the first is fetched alone, as XCUITest resolves every match of a list lookup."""
        if position == 0:
            return driver.find_element(by, value)
        matches = driver.find_elements(by, value)
        return matches[position] if 0 <= position < len(matches) else None

    def get_element_bboxes(
        self, elements: List[str]
    ) -> List[Optional[Tuple[Tuple[int, int], Tuple[int, int]]]]:
        """Bounding boxes in screen points, converting DOM rects on mobile web sessions."""
        return utils.bboxes_from_webelements(self.locate, elements, bbox_fn=self.get_bbox_for_element)

    def get_bbox_for_element(
        self, element: Any
    ) -> Optional[Tuple[Tuple[int, int], Tuple[int, int]]]:
        """Bounding box in screen points, converting DOM rects on mobile web sessions."""
        return appium_element_bbox(self.driver, element)

    def _assert_elements_one_pass(
        self, elements: List[str], found: dict, rule: str, check_fn: Callable[[str], bool]
    ) -> Optional[Tuple[bool, Optional[str]]]:
        """Run one pass over elements using check_fn; return (True, timestamp) if rule is satisfied, else None."""
        for el in elements:
            if not found[el] and check_fn(el):
                found[el] = True
                if rule == "any":
                    return (True, utils.get_timestamp())
        if rule == "all" and all(found.values()):
            return (True, utils.get_timestamp())
        return None

    def _assert_elements_common(
        self, elements: List[str], timeout: int, rule: str,
        check_fn: Callable[[str], bool], error_desc: str, not_found_desc: str,
    ):
        """Shared polling loop for ``assert_elements`` and ``assert_elements_visible``."""
        if rule not in ["any", "all"]:
            raise OpticsError(Code.E0403, message="Invalid rule. Use 'any' or 'all'.")

        start_time = time.time()
        found = dict.fromkeys(elements, False)

        while time.time() - start_time < timeout:
            try:
                result = self._assert_elements_one_pass(elements, found, rule, check_fn)
                if result is not None:
                    return result
            except Exception as e:
                raise OpticsError(Code.E0401, message=f"Error during {error_desc}: {plain(e)}") from e
        internal_logger.warning(f"Timeout reached. Rule: {rule}, Elements: {elements}")
        raise TimeoutError(
            f"Timeout reached: {not_found_desc} based on rule '{rule}': {elements}"
        )

    def assert_elements(self, elements: List[str], timeout: int = 10, rule: str = "any"):
        return self._assert_elements_common(
            elements, timeout, rule, self.locate,
            error_desc="element assertion", not_found_desc="Elements not found",
        )

    def _is_within_screen_bounds(self, located: Any) -> bool:
        """True if ``located``'s bounds intersect the screen; Appium's ``is_displayed()`` stays True when scrolled off-screen."""
        try:
            bbox = self.get_bbox_for_element(located)
            if bbox is None:
                return False
            if self.driver is None:
                return False
            (x1, y1), (x2, y2) = bbox
            return largest_part({"x": x1, "y": y1, "width": x2 - x1, "height": y2 - y1}, self.driver.app_areas()) is not None
        except (OpticsError, WebDriverException) as e:
            raise_if_session_dead(e)
            return False

    def _is_located_and_displayed(self, element: str) -> bool:
        """True only if ``element`` locates, is displayed, and intersects screen bounds (``find_element`` ignores visibility)."""
        try:
            located = self.locate(element)
            return bool(
                located is not None
                and located.is_displayed()
                and self._is_within_screen_bounds(located)
            )
        except (OpticsError, WebDriverException) as e:
            raise_if_session_dead(e)
            return False

    def _is_located(self, element: str) -> bool:
        try:
            return self.locate(element) is not None
        except (OpticsError, WebDriverException) as e:
            raise_if_session_dead(e)
            return False

    def check_elements(self, elements: list[str], visible: bool = False) -> list[bool]:
        check = self._is_located_and_displayed if visible else self._is_located
        return [check(element) for element in elements]

    def assert_elements_visible(self, elements: List[str], timeout: int = 10, rule: str = "any"):
        """Assert that elements are displayed and within screen bounds based on ``rule`` (``"any"`` or ``"all"``); raises ``TimeoutError`` on timeout."""
        return self._assert_elements_common(
            elements, timeout, rule, self._is_located_and_displayed,
            error_desc="element visibility assertion", not_found_desc="Elements not visible",
        )


def _uses_web_screen_coords(driver: Any) -> bool:
    """True on phone/tablet web sessions (e.g. iOS Safari/autoWebview) whose DOM rects are in CSS pixels."""
    return (
        driver is not None
        and bool(getattr(driver, "is_web_page", lambda: False)())
        and not bool(getattr(driver, "is_web_ui", lambda: False)())
        and hasattr(driver, "web_element_screen_rect")
    )


def appium_element_bbox(
    driver: Any, element: Any
) -> Optional[Tuple[Tuple[int, int], Tuple[int, int]]]:
    """Return an Appium element's bounding box in device screen coordinates."""
    if element is None:
        return None
    if _uses_web_screen_coords(driver):
        try:
            rect = driver.web_element_screen_rect(element)
        except (OpticsError, WebDriverException) as e:
            raise_if_session_dead(e)
            return None
        if not isinstance(rect, dict):
            return None
        try:
            x1 = int(rect.get("x", 0))
            y1 = int(rect.get("y", 0))
            w = int(rect.get("width", 0))
            h = int(rect.get("height", 0))
        except (TypeError, ValueError):
            return None
        return ((x1, y1), (x1 + w, y1 + h))
    bbox = utils.bbox_from_webelement_like(element)
    if bbox is not None:
        return bbox
    return utils.bbox_from_appium_attribute_fallback(element)
