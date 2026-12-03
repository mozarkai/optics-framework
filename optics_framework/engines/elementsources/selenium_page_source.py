from collections import deque
from types import SimpleNamespace
from typing import Optional, Any, Tuple, List, Dict
from lxml import etree  # type: ignore
from selenium.common.exceptions import WebDriverException
from optics_framework.common.elementsource_interface import ElementSourceInterface
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.session_liveness import raise_if_session_dead
from optics_framework.common import utils
from optics_framework.engines.drivers import selenium_locator
from optics_framework.engines.drivers.web_frames import FRAME_PREFIX, FRAME_SEPARATOR, FrameView, ShownFrame
from optics_framework.engines.elementsources.playwright_page_source import (
    BOUNDS_JS,
    IFRAME_LOCATOR_JS,
    SUGGEST_LOCATORS_JS,
    WebDomInspector,
    html_with_frames,
    rect_on_page,
)

# html_with_frames keys each document by its frame; a frame here is the path of iframe elements down to it.
_TOP = SimpleNamespace(main_frame=())
_IFRAME_LOCATOR = f"return ({IFRAME_LOCATOR_JS})(arguments[0]);"

_INNER_TEXT_JS = (
    "const el = document.evaluate(arguments[0], document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null)"
    ".singleNodeValue; return el ? el.innerText : null;"
)


def page_source_with_frames(driver: Any) -> Tuple[str, Any, List[Tuple[ShownFrame, Any]]]:
    """The page's HTML with each shown frame's body in an ``<optics-frame>``, its parsed top document, and the frames.

    Read from the top document; the driver goes back into the frame of the last match afterwards.
    """
    with selenium_locator.in_top_document(driver) as webdriver:
        html = webdriver.page_source
        tree = etree.HTML(html)
        frames = read_frames(webdriver) if tree is not None else []
    return (html_with_frames(_TOP, tree, frames) if frames else html), tree, frames


def read_frames(webdriver: Any) -> List[Tuple[ShownFrame, Any]]:
    """Each frame whose iframe renders, parents first, with its parsed document; one that goes away is left out.

    The driver starts in the top document and ends in whichever frame was read last.
    """
    read: List[Tuple[ShownFrame, Any]] = []
    pending = deque(_shown_children(webdriver, (), FrameView()))
    while pending:
        shown = pending.popleft()
        if not selenium_locator.enter(webdriver, shown.frame):
            continue
        try:
            tree = etree.HTML(webdriver.page_source)
        except WebDriverException as e:
            raise_if_session_dead(e)
            internal_logger.debug("[SeleniumPageSource] Skipping a frame that went away: %s", e)
            continue
        if tree is not None:
            read.append((shown, tree))
            pending.extend(_shown_children(webdriver, shown.frame, shown.view))
    return read


def _shown_children(webdriver: Any, path: Tuple[Any, ...], view: FrameView) -> List[ShownFrame]:
    """The frames of the document the driver is in whose iframe renders, keyed by their path from the top."""
    return [
        ShownFrame((*path, frame), path, box["index"], box["count"], box["attrs"], view.child(box))
        for frame, box in selenium_locator.child_frames(webdriver)
        if box
    ]


class SeleniumPageSource(ElementSourceInterface, WebDomInspector):
    """
    Selenium Page Source Handler Class

    This class is responsible for retrieving and interacting with the page source
    using Selenium WebDriver.
    """

    REQUIRED_DRIVER_TYPE = "selenium"

    driver: Optional[Any]
    tree: Optional[Any]
    root: Optional[Any]

    def __init__(self, driver: Optional[Any] = None):
        """
        Initialize the Selenium Page Source Handler Class.
        Args:
            driver: The Selenium driver instance (should be passed explicitly).
        """
        self.driver = driver
        self.tree = None
        self.root = None
        self._frames: List[Tuple[ShownFrame, Any]] = []
        self._shown: Optional[ShownFrame] = None  # the frame being inspected; None for the top document

    def _require_webdriver(self) -> Any:
        if self.driver is None:
            internal_logger.error("Selenium driver is not initialized for SeleniumPageSource.")
            raise RuntimeError("Selenium driver is not initialized for SeleniumPageSource.")
        return self.driver.require_webdriver()

    def capture(self):
        """
        Capture the current screen state.
        """
        msg = 'Selenium Page Source does not support capturing the screen state.'
        internal_logger.exception(msg)
        raise NotImplementedError(msg)

    def get_page_source(self) -> Tuple[str, str]:
        """
        Get the page source of the current page.
        Returns:
            Tuple[str, str]: The raw page source and timestamp.
        """
        time_stamp = utils.get_timestamp()
        self._require_webdriver()
        page_source, self.tree, self._frames = page_source_with_frames(self.driver)
        self.root = self.tree
        internal_logger.debug('Page source fetched at: %s', time_stamp)
        return str(page_source), str(time_stamp)

    def get_interactive_elements(self, filter_config: Optional[List[str]] = None, compact: bool = False) -> List[Dict]:
        """The page's elements as Optics screen elements; see ``PlaywrightPageSource.get_interactive_elements``.

        Each frame that shows adds its own rows, placed on the page and located through ``frame=`` steps.
        """
        self.get_page_source()
        top = self.tree
        with selenium_locator.in_top_document(self.driver) as webdriver:
            entries = self._web_interactive_elements(filter_config, compact)
            prefixes: Dict[Any, str] = {(): ""}
            try:
                for shown, tree in self._frames:
                    prefix = self._frame_prefix(webdriver, shown, prefixes)
                    if prefix is None or not selenium_locator.enter(webdriver, shown.frame):
                        continue  # its rows would pass for top-document rows
                    prefixes[shown.frame] = prefix
                    self.tree, self._shown = tree, shown
                    entries += self._frame_elements(prefix, filter_config, compact)
            finally:
                self.tree, self._shown = top, None
        return entries

    def _frame_elements(self, prefix: str, filter_config: Optional[List[str]], compact: bool) -> List[Dict]:
        """The rows of the frame the driver is in, each loc and xpath behind its frame steps."""
        entries = self._web_interactive_elements(filter_config, compact)
        for entry in entries:
            if entry.get("loc"):
                entry["loc"] = prefix + entry["loc"]
            # An xpath is only unique in its own document; callers compare rows by it and act on it without a loc.
            if entry.get("xpath"):
                entry["xpath"] = f"{prefix}xpath={entry['xpath']}"
        return entries

    def _frame_prefix(self, webdriver: Any, shown: ShownFrame, prefixes: Dict[Any, str]) -> Optional[str]:
        """``frame=<iframe locator> >> `` steps from the top document to ``shown``, or ``None`` when they cannot be
        built: its parent got none, or its iframe has gone. The locator is worked out on that iframe element itself."""
        if shown.parent not in prefixes or not selenium_locator.enter(webdriver, shown.parent):
            return None
        locator = self._run_script(_IFRAME_LOCATOR, shown.frame[-1])
        if not isinstance(locator, str):
            return None
        return f"{prefixes[shown.parent]}{FRAME_PREFIX}{locator}{FRAME_SEPARATOR}"

    def _inspect_nodes(
        self, xpaths: List[Optional[str]], locate: List[Optional[str]]
    ) -> Tuple[Optional[List[Optional[Dict[str, Any]]]], List[Optional[str]]]:
        rects = self._run_batch(BOUNDS_JS, xpaths)
        if rects is not None and self._shown is not None:
            rects = [rect_on_page(self._shown.view, rect) if rect else rect for rect in rects]
        locators = self._run_batch(SUGGEST_LOCATORS_JS, locate) if rects is not None and any(locate) else None
        return rects, locators or [None] * len(xpaths)

    def _try_inner_text(self, node: etree.Element) -> Tuple[Optional[str], Optional[str]]:
        """The browser's innerText, which leaves out script source and CSS-hidden text."""
        xpath = self._build_simple_xpath(node)
        text = self._run_script(_INNER_TEXT_JS, xpath) if xpath else None
        return (text.strip(), "innerText") if isinstance(text, str) and text.strip() else (None, None)

    def _run_batch(self, script: str, xpaths: List[Optional[str]]) -> Optional[List[Any]]:
        """``script``'s answer per xpath in one round trip, or ``None`` when the call or its payload fails."""
        result = self._run_script(f"return ({script})(arguments[0]);", xpaths)
        return result if isinstance(result, list) and len(result) == len(xpaths) else None

    def _run_script(self, script: str, argument: Any) -> Any:
        try:
            return self._require_webdriver().execute_script(script, argument)
        except WebDriverException as e:
            raise_if_session_dead(e)
            internal_logger.debug("[SeleniumPageSource] Page script failed: %s", e)
            return None

    def locate(self, element: str, index: Optional[int] = None) -> Any:
        self._require_webdriver()
        return selenium_locator.find(self.driver, element, index or 0)

    def get_element_bboxes(
        self, elements: list
    ) -> List[Optional[Tuple[Tuple[int, int], Tuple[int, int]]]]:
        """Return bounding boxes for each element using WebElement location and size."""

        def locate_safe(element: str) -> Any:
            try:
                return self.locate(element)
            except Exception:
                return None

        return selenium_locator.bboxes(locate_safe, elements)

    def get_bbox_for_element(
        self, element: Any
    ) -> Optional[Tuple[Tuple[int, int], Tuple[int, int]]]:
        """Return the bounding box of an already-located WebElement on the page."""
        return selenium_locator.bbox(element)

    def locate_using_index(self) -> None:
        msg = 'Selenium Page Source does not support locating elements using index.'
        internal_logger.error(msg)
        raise NotImplementedError(msg)

    def assert_elements(self, elements: list, timeout: int = 30, rule: str = 'any') -> None:
        self._require_webdriver()
        selenium_locator.wait_for(self.driver, elements, timeout, rule)

    def assert_elements_visible(self, elements: list, timeout: int = 30, rule: str = 'any') -> None:
        self._require_webdriver()
        selenium_locator.wait_for(self.driver, elements, timeout, rule, visible=True)

    def check_elements(self, elements: list[str], visible: bool = False) -> list[bool]:
        self._require_webdriver()
        return selenium_locator.check(self.driver, elements, visible)
