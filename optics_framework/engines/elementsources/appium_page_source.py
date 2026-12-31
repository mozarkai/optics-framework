import time
from contextlib import nullcontext
from typing import Optional, Any, Tuple, List
from appium.webdriver.webdriver import WebDriver
from appium.webdriver.common.appiumby import AppiumBy
from selenium.common.exceptions import NoSuchElementException, WebDriverException
from optics_framework.common.logging_config import internal_logger, execution_logger
from optics_framework.common import utils
from optics_framework.common.elementsource_interface import ElementSourceInterface
from optics_framework.common.error import ElementNotFound, OpticsError
from optics_framework.common.session_liveness import raise_if_session_dead
from optics_framework.engines.drivers.appium import in_app_area
from optics_framework.engines.drivers.appium_UI_helper import dom_strategies, strategy_values
from optics_framework.engines.drivers.selenium_locator import webdriver_shown_text
from optics_framework.common.page_masking import masked_appium_source

APPIUM_NOT_INITIALISED_MSG = "Appium driver is not initialized for AppiumPageSource."

class AppiumPageSource(ElementSourceInterface):
    REQUIRED_DRIVER_TYPE = "appium"

    def _require_webdriver(self) -> WebDriver:
        if self.driver is None:
            internal_logger.error(
                APPIUM_NOT_INITIALISED_MSG
            )
            raise RuntimeError(
                APPIUM_NOT_INITIALISED_MSG
            )
        if hasattr(self.driver, "driver"):
            return self.driver.driver
        raise RuntimeError(APPIUM_NOT_INITIALISED_MSG)

    def get_page_source(self) -> Tuple[str, str]:
        ui_helper = self._ui_helper()
        if ui_helper is not None:
            page_source, time_stamp, self.tree = ui_helper.read()
            self.root = self.tree.getroot()
            return str(page_source), str(time_stamp)
        time_stamp = utils.get_timestamp()

        self._require_webdriver()
        self.tree, page_source = masked_appium_source(self.driver, str(utils.appium_page_source(self.driver)))
        if self.tree is not None:
            self.root = self.tree.getroot()
        else:
            self.root = None
        internal_logger.debug('Page source fetched at: %s', time_stamp)
        return str(page_source), str(time_stamp)

    def get_shown_text(self) -> Optional[str]:
        return webdriver_shown_text(self._require_webdriver()) if getattr(self.driver, "is_web_page", lambda: False)() else None

    def _ui_helper(self) -> Optional[Any]:
        return getattr(self.driver, "ui_helper", None)

    def _one_read(self):
        """One page source for a whole lookup, shared with the driver's UIHelper (``UIHelper.one_read``)."""
        ui_helper = self._ui_helper()
        return ui_helper.one_read() if ui_helper is not None else nullcontext()

    def get_interactive_elements(self, filter_config: Optional[List[str]] = None, compact: bool = False):
        if self.driver is not None and hasattr(self.driver, "ui_helper"):
            return self.driver.ui_helper.get_interactive_elements(filter_config, compact=compact)
        internal_logger.error(APPIUM_NOT_INITIALISED_MSG)
        raise RuntimeError(APPIUM_NOT_INITIALISED_MSG)

    def _locate_by_text(self, driver: WebDriver, element: str, _element_type: str, index: Optional[int] = None) -> Any:
        locator = utils.without_prefix(element, "text=")
        strict = utils.strict_element_match(self.driver)
        if index is not None:
            xpath = self.find_xpath_from_text_index(locator, index, strict=strict)
        else:
            xpath = self.find_xpath_from_text(locator, strict=strict)
        if not xpath:
            raise ElementNotFound(element)
        try:
            execution_logger.debug(f"Finding element by text: {locator} with xpath: {xpath}")
            element_obj = driver.find_element(AppiumBy.XPATH, xpath)
            return element_obj
        except NoSuchElementException as e:
            raise ElementNotFound(element, cause=e) from e
        except Exception as e:
            internal_logger.exception("Error finding element by text: %s: %s", xpath, e)
            raise RuntimeError("Error finding element by text.") from e

    def _locate_by_xpath(self, driver: WebDriver, element: str, _element_type: str) -> Any:
        if self.driver is not None and hasattr(self.driver, "ui_helper") and self.driver.ui_helper is not None:
            xpath, _ = self.driver.ui_helper.find_xpath(element, strict=utils.strict_xpath_match(self.driver))
            if not xpath:
                raise ElementNotFound(element)
            try:
                element_obj = driver.find_element(AppiumBy.XPATH, xpath)
                return element_obj
            except NoSuchElementException as e:
                raise ElementNotFound(element, cause=e) from e
            except Exception as e:
                internal_logger.exception("Error finding element by xpath: %s: %s", xpath, e)
                raise RuntimeError("Error finding element by xpath.") from e
        else:
            internal_logger.error(APPIUM_NOT_INITIALISED_MSG)
            raise RuntimeError(APPIUM_NOT_INITIALISED_MSG)

    def can_locate(self, element: str) -> bool:
        element_type = utils.determine_element_type(element)
        if element_type == "XPath":
            return not (utils.is_dom_only_xpath(element) and self.driver is not None and self.driver.native_ui_platform())
        return element_type in ("Text",)

    def locate(self, element: str, index: Optional[int] = None) -> Any:
        """Return the located WebElement handle, or ``None`` for images; ``index`` selects among multiple matches and applies only to text locators."""
        driver = self._require_webdriver()
        element_type = utils.determine_element_type(element)

        if element_type == 'Image':
            internal_logger.debug('Appium Page Source does not support finding images.')
            return None
        with self._one_read():
            if element_type == 'Text':
                return self._locate_by_text(driver, element, element_type, index)
            if element_type == 'XPath':
                return self._locate_by_xpath(driver, utils.without_prefix(element, utils.XPATH_PREFIX), element_type)
        raise RuntimeError("Unknown element type.")

    def count(self, element: str) -> Optional[int]:
        if utils.determine_element_type(element) != "XPath":
            return None
        xpath = utils.without_prefix(element, utils.XPATH_PREFIX)
        return len(self._require_webdriver().find_elements(AppiumBy.XPATH, xpath))

    def get_element_bboxes(
        self, elements: List[str]
    ) -> List[Optional[Tuple[Tuple[int, int], Tuple[int, int]]]]:
        def locate_safe(element: str) -> Any:
            try:
                return self.locate(element)
            except Exception:
                return None

        return utils.bboxes_from_webelements(locate_safe, elements)

    def get_bbox_for_element(
        self, element: Any
    ) -> Optional[Tuple[Tuple[int, int], Tuple[int, int]]]:
        """Bounding box for an Appium WebElement, falling back to Android ``bounds`` or iOS ``rect``."""
        bbox = utils.bbox_from_webelement_like(element)
        if bbox is not None:
            return bbox
        return utils.bbox_from_appium_attribute_fallback(element)

    def assert_elements(self, elements, timeout=30, rule='any'):
        """Wait up to ``timeout`` seconds for ``elements`` under ``rule`` (``"any"`` or ``"all"``); returns ``(True, timestamp)`` or raises ``TimeoutError``."""
        return self._wait_for(elements, timeout, rule, visible=False)

    def assert_elements_visible(self, elements, timeout=30, rule='any'):
        """Like :meth:`assert_elements`, for texts displayed inside the app's area."""
        return self._wait_for(elements, timeout, rule, visible=True)

    def _wait_for(self, elements, timeout, rule, visible: bool):
        self._validate_rule(rule)
        start_time = time.time()
        while time.time() - start_time < timeout:
            if (all if rule == "all" else any)(self.check_elements(elements, visible)):
                return True, utils.get_timestamp()
            time.sleep(0.3)

        internal_logger.warning(f"Timeout reached. Rule: {rule}, Elements: {elements}")
        raise TimeoutError(
            f"Timeout reached: Elements not found based on rule '{rule}': {elements}"
        )

    def check_elements(self, elements: list[str], visible: bool = False) -> list[bool]:
        with self._one_read():
            if visible:
                return [self._is_text_shown(element) for element in elements]
            self.get_page_source()
            strict = utils.strict_element_match(self.driver)
            return [self._in_page_source(element, strict) for element in elements]

    def _is_text_shown(self, element: str) -> bool:
        """An XPath, and a TV app's page, are left to the source that asks the driver for them."""
        if self.driver is None or self.driver.is_web_ui() or utils.determine_element_type(element) != "Text":
            return False
        try:
            located = self.locate(element)
            bbox = self.get_bbox_for_element(located) if located.is_displayed() else None
            return bbox is not None and in_app_area(bbox, self.driver.app_areas())
        except (OpticsError, WebDriverException, RuntimeError) as error:
            raise_if_session_dead(error)
            return False

    def _in_page_source(self, element: str, strict: bool) -> bool:
        element_type = utils.determine_element_type(element)
        if element_type == "Text":
            return bool(self.ui_text_search([utils.without_prefix(element, "text=")], strict=strict))
        if element_type == "XPath" and getattr(self.driver, "ui_helper", None) is not None:
            xpath = utils.without_prefix(element, utils.XPATH_PREFIX)
            return bool(self.driver.ui_helper.find_xpath(xpath, strict=utils.strict_xpath_match(self.driver))[0])
        return False

    def _validate_rule(self, rule):
        if rule not in ["any", "all"]:
            raise ValueError("Invalid rule. Use 'any' or 'all'.")

    def find_xpath_from_text(self, text, strict: bool = False):
        """Resolve ``text`` to an XPath; ``strict=True`` considers only exact or suffix matches (raises ``RuntimeError`` if no locator matches)."""
        if self.driver is not None and hasattr(self.driver, "ui_helper") and self.driver.ui_helper is not None:
            locators = self.driver.ui_helper.get_locator_and_strategy(text, strict=strict)
            if locators:
                strategy = locators['strategy']
                locator = locators['locator']
                xpath = self.driver.ui_helper.get_view_locator(strategy=strategy, locator=locator)
                return xpath
        else:
            internal_logger.error(APPIUM_NOT_INITIALISED_MSG)
            raise RuntimeError(APPIUM_NOT_INITIALISED_MSG)
        raise RuntimeError("Failed to find XPath from text.")

    def find_xpath_from_text_index(self, text, index, strategy=None, strict: bool = False):
        if self.driver is not None and hasattr(self.driver, "ui_helper") and self.driver.ui_helper is not None:
            locators = self.driver.ui_helper.get_locator_and_strategy_using_index(
                text, index, strategy, strict=strict
            )
            if locators:
                strategy = locators['strategy']
                locator = locators['locator']
                utils.warn_if_ambiguous(text, locators.get('count', 1), index)
                if locators.get('occurrence', 1) > 1:
                    return self.driver.ui_helper.nth_view_locator(strategy, locator, locators['occurrence'])
                return self.driver.ui_helper.get_view_locator(strategy=strategy, locator=locator)
            return None
        else:
            internal_logger.error(APPIUM_NOT_INITIALISED_MSG)
            raise RuntimeError(APPIUM_NOT_INITIALISED_MSG)

    def _validate_tree(self):
        if self.tree is None:
            internal_logger.error("Element tree is not initialized. Cannot perform xpath search.")
            raise RuntimeError("Element tree is not initialized.")

    def _search_text_in_attribute(self, text, attrib, strict: bool = False):
        """Searches for text in one locator strategy (an attribute, or a TV node's text) across all elements."""
        for _, attrib_value in strategy_values(self.tree, attrib):
            if attrib_value and utils.compare_text(attrib_value, text, strict=strict):
                internal_logger.debug(f"Match found using {attrib} for '{text}'")
                return True
        return False

    def _search_single_text(self, text, strict: bool = False):
        strategies = ["text", "resource-id", "content-desc", "name", "value", "label", "hint", *dom_strategies(self.root)]
        internal_logger.debug(f'Searching for text: {text}')

        for attrib in strategies:
            if self._search_text_in_attribute(text, attrib, strict):
                return True
        return False

    def ui_text_search(self, texts, rule='any', strict: bool = False):
        """Return whether ``texts`` match in the current UI tree under ``rule`` (``"any"`` or ``"all"``); ``strict=True`` disables the normalized and partial fallback."""
        self._validate_tree()
        found_texts = set()

        for text in texts:
            if self._search_single_text(text, strict):
                found_texts.add(text)
                if rule == 'any':
                    return True

        return len(found_texts) == len(texts) if rule == 'all' else False
