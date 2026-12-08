import time
from typing import Optional, Any, List, Tuple

from optics_framework.common.logging_config import internal_logger
from optics_framework.common.error import ElementNotFound, OpticsError, Code, plain
from optics_framework.common.elementsource_interface import ElementSourceInterface
from optics_framework.common import utils
from optics_framework.engines.drivers import playwright_locator
from optics_framework.common.page_masking import mask_passwords, masked_page
from optics_framework.engines.elementsources.playwright_page_source import PAGE_HTML_JS, html_with_frames, read_frames

# Null inside an iframe, whose viewport coordinates lack the frame's offset on the page.
_RECT_SCRIPT = """els => {
    if (!els.length) return [];
    if (window !== window.top) return null;
    const r = els[0].getBoundingClientRect();
    return [r.x, r.y, r.width, r.height];
}"""


class PlaywrightFindElement(ElementSourceInterface):
    REQUIRED_DRIVER_TYPE = "playwright"
    polls_for_element = True

    def __init__(self, driver: Optional[Any] = None):
        self.driver = driver
        self.page = None

    def _require_page(self):
        if self.driver is None or not hasattr(self.driver, "page"):
            raise OpticsError(
                Code.E0101,
                message="Playwright driver is not initialized for PlaywrightFindElement",
            )
        self.page = self.driver.page
        return self.page

    # --------------------------------------------------
    # Screenshot / page source
    # --------------------------------------------------

    def capture(self) -> None:
        """
        Playwright element source does not capture screenshots.
        """
        internal_logger.exception(
            "PlaywrightFindElement does not support capture()"
        )
        raise NotImplementedError(
            "PlaywrightFindElement does not support capture()"
        )

    def get_page_source(self) -> Tuple[str, str]:
        """
        Returns current DOM HTML and timestamp.
        Returns:
            Tuple[str, str]: (page_source, timestamp)
        """
        page = self._require_page()
        tree, html = masked_page(str(self.driver.run(page.evaluate(PAGE_HTML_JS))))
        timestamp = utils.get_timestamp()
        frames = read_frames(self.driver, page) if tree is not None else []
        for _, document in frames:
            mask_passwords(document)
        return (html_with_frames(page, tree, frames) if frames else html), str(timestamp)

    def get_interactive_elements(self, filter_config: Optional[List[str]] = None) -> List[Any]:
        """
        Not supported (use Playwright native locators instead)

        Args:
            filter_config: Optional list of filter types (not used for this implementation).
        """
        internal_logger.exception(
            "PlaywrightFindElement does not support get_interactive_elements()"
        )
        raise NotImplementedError(
            "PlaywrightFindElement does not support get_interactive_elements()"
        )

    # --------------------------------------------------
    # Element location
    # --------------------------------------------------

    def _strict_element_match(self) -> bool:
        try:
            return bool(self.driver.event_sdk.config_handler.config.strict_element_match)
        except AttributeError:
            return False

    def _element_timeout_s(self) -> float:
        timeout = getattr(self.driver, "element_timeout_s", None)
        return timeout() if callable(timeout) else 0.0

    def locate(self, element: str, index: Optional[int] = None) -> Any:
        """Locate a visible element, waiting up to the driver's element timeout."""
        self._require_page()
        if utils.determine_element_type(element) == "Image":
            return None
        try:
            return playwright_locator.find(
                self.driver,
                element,
                index=int(index or 0),
                exact=self._strict_element_match(),
                timeout_s=self._element_timeout_s(),
                warn_if_ambiguous=True,
            )
        except Exception as e:
            if isinstance(e, OpticsError) and e.code == Code.E0205:
                raise  # the browser refused a written selector: a wrong locator, which a miss would hide
            internal_logger.error(f"Error locating element: {element}", exc_info=True)
            raise ElementNotFound(element, cause=e) from e

    def count(self, element: str) -> Optional[int]:
        self._require_page()
        return playwright_locator.count(self.driver, element, exact=self._strict_element_match())

    def get_element_bboxes(
        self, elements: List[str]
    ) -> List[Optional[Tuple[Tuple[int, int], Tuple[int, int]]]]:
        """Return a bounding box for each element (see get_bbox_for_element)."""
        result: List[Optional[Tuple[Tuple[int, int], Tuple[int, int]]]] = []
        self._require_page()
        for element in elements:
            try:
                handle = playwright_locator.find(self.driver, element, exact=self._strict_element_match())
            except Exception:
                result.append(None)
                continue
            result.append(self.get_bbox_for_element(handle))
        return result

    def get_bbox_for_element(
        self, element: Any
    ) -> Optional[Tuple[Tuple[int, int], Tuple[int, int]]]:
        """Return the bounding box of an already-located Playwright locator, or None."""
        if element is None:
            return None
        try:
            # One round trip; bounding_box() costs several and waits on a missing element.
            rect = self.driver.run(element.evaluate_all(_RECT_SCRIPT))
            if rect is None:
                box = self.driver.run(element.first.bounding_box())
                rect = [box["x"], box["y"], box["width"], box["height"]]
            x, y, width, height = rect
        except (TypeError, ValueError, AttributeError):
            return None
        x1, y1 = int(x), int(y)
        return ((x1, y1), (int(x1 + width), int(y1 + height)))

    # --------------------------------------------------
    # Assertions
    # --------------------------------------------------

    def assert_elements(
        self,
        elements: list[str],
        timeout: int = 10,
        rule: str = "any",
    ):
        return self._poll_until(elements, timeout, rule, playwright_locator.is_present)

    def assert_elements_visible(
        self,
        elements: list[str],
        timeout: int = 10,
        rule: str = "any",
    ):
        return self._poll_until(elements, timeout, rule, playwright_locator.is_visible)

    def check_elements(self, elements: list[str], visible: bool = False) -> list[bool]:
        self._require_page()
        check = playwright_locator.is_visible if visible else playwright_locator.is_present
        exact = self._strict_element_match()
        return [check(self.driver, element, exact=exact) for element in elements]

    def _poll_until(self, elements, timeout, rule, check):
        if rule not in ("any", "all"):
            raise OpticsError(Code.E0403, message="Invalid rule. Use 'any' or 'all'")
        if isinstance(elements, str):
            elements = [elements]
        self._require_page()
        exact = self._strict_element_match()
        deadline = time.monotonic() + float(timeout)
        while True:
            try:
                found = [check(self.driver, element, exact=exact) for element in elements]
            except Exception as e:
                raise OpticsError(
                    Code.E0401, message=f"Error during element assertion: {plain(e)}"
                ) from e
            done = any(found) if rule == "any" else all(found)
            if done:
                return True, utils.get_timestamp()
            if time.monotonic() >= deadline:
                break
            time.sleep(0.3)
        internal_logger.warning(
            "[PlaywrightFindElement] Timeout reached. rule=%s elements=%s", rule, elements
        )
        raise TimeoutError(
            f"Timeout reached: Elements not found based on rule '{rule}': {elements}"
        )
