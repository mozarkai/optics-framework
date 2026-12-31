"""Find web elements for the Selenium element sources."""

import time
from typing import Any, NamedTuple, Optional

from selenium.common.exceptions import InvalidSelectorException, StaleElementReferenceException, WebDriverException
from selenium.webdriver.common.by import By

from optics_framework.common import poll_wait, utils
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.session_liveness import raise_if_session_dead
from optics_framework.engines.drivers.web_visibility import SHOWN_TEXT_JS, VISIBLE_FLAGS_JS

_RENDERED = "//*[not(self::script or self::style or self::noscript or self::template)]"
# WebDriver lets send_keys fill a file input it cannot interact with, and Selenium cannot answer a file chooser, so a
# lookup to act on keeps a hidden file input: on a page that opens the chooser from a styled button, it is the only way
# to upload.
_VISIBLE_FLAGS = (
    f"const [els, onScreen, fileInputs] = arguments; return ({VISIBLE_FLAGS_JS})(els, onScreen)"
    ".map((shown, i) => shown || (fileInputs && els[i].matches('input[type=file]')));"
)
_POLL_INTERVAL_S = 0.25
# The texts a partial query found its value in: an element's own text nodes, or a link's rendered text.
_OWN_TEXT_JS = "return arguments[0].map((el) => Array.from(el.childNodes).filter((n) => n.nodeType === Node.TEXT_NODE).map((n) => n.nodeValue));"
_LINK_TEXT_JS = "return arguments[0].map((el) => [el.innerText]);"


class _Query(NamedTuple):
    by: str
    selector: str
    words: str = ""  # a partial query keeps a match only when one of its texts, read by texts_js, holds these words whole
    texts_js: str = ""


def find(driver: Any, element: str, index: int = 0, *, visible_only: bool = True, on_screen: bool = False, timeout_s: float = 0.0) -> Any:
    """The ``index``-th (visible) match of ``element``, or ``None`` after ``timeout_s``; see ``playwright_locator.find``."""
    webdriver = driver.require_webdriver()
    queries = _queries(element, utils.strict_element_match(driver))
    looks = poll_wait.Looks(_POLL_INTERVAL_S, time.monotonic() + timeout_s)
    while True:
        for query in queries:
            matches = _matches(webdriver, query, visible_only, on_screen, file_inputs=not on_screen)
            if len(matches) > index:
                return matches[index]
        if looks.over():
            return None


def count(driver: Any, element: str) -> int:
    """How many visible nodes the first query of ``element`` with a visible match finds."""
    webdriver = driver.require_webdriver()
    return next((len(m) for q in _queries(element, utils.strict_element_match(driver)) if (m := _matches(webdriver, q, True, False))), 0)


def check(driver: Any, elements: list[str], visible: bool = False) -> list[bool]:
    """One look, no waiting: whether each element is present, or on screen when ``visible``."""
    return [find(driver, element, visible_only=visible, on_screen=visible) is not None for element in elements]


def wait_for(driver: Any, elements: list[str], timeout_s: float, rule: str, visible: bool = False) -> None:
    """Return once ``rule`` (``any`` or ``all``) holds for ``elements``; raise ``TimeoutError`` after ``timeout_s``."""
    holds = {"any": any, "all": all}.get(rule)
    if holds is None:
        raise ValueError("Invalid rule. Use 'any' or 'all'.")
    deadline = time.monotonic() + timeout_s
    while not holds(check(driver, elements, visible)):
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timeout reached: rule '{rule}' not met (visible={visible}): {elements}")
        time.sleep(_POLL_INTERVAL_S)


def _matches(webdriver: Any, query: _Query, visible_only: bool, on_screen: bool, file_inputs: bool = False) -> list[Any]:
    try:
        matches = webdriver.find_elements(query.by, query.selector)
        if query.words and matches:
            texts = webdriver.execute_script(query.texts_js, matches)
            matches = [match for match, own in zip(matches, texts) if any(utils.compare_text(text, query.words) for text in own)]
        if visible_only and matches:
            flags = webdriver.execute_script(_VISIBLE_FLAGS, matches, on_screen, file_inputs)
            matches = [match for match, shown in zip(matches, flags) if shown]
    except (InvalidSelectorException, StaleElementReferenceException):
        return []
    return matches


def _queries(element: str, strict: bool) -> list[_Query]:
    """The lookups ``element`` may mean, most specific first."""
    element_type = utils.determine_element_type(element)
    if element_type == "CSS":
        return [_Query(By.CSS_SELECTOR, utils.without_prefix(element, "css="))]
    if element_type == "XPath":
        return [_Query(By.XPATH, utils.without_prefix(element, utils.XPATH_PREFIX))]
    if element_type != "Text":
        return []
    value = utils.without_prefix(element, "text=")
    literal = utils.xpath_literal(value)
    # A string function given text() reads only the first text node (the whitespace before an icon, or the words
    # before an inline child), so each text node is tested on its own.
    exact = _Query(By.XPATH, f"{_RENDERED}[text()[normalize-space(.)={literal}]]")
    if strict:
        return [exact]
    return [
        exact, _Query(By.XPATH, f"{_RENDERED}[text()[contains(., {literal})]]", value, _OWN_TEXT_JS),
        _Query(By.ID, value), _Query(By.NAME, value), _Query(By.CLASS_NAME, value), _Query(By.TAG_NAME, value),
        _Query(By.LINK_TEXT, value), _Query(By.PARTIAL_LINK_TEXT, value, value, _LINK_TEXT_JS),
        _Query(By.CSS_SELECTOR, value), _Query(By.XPATH, value),
    ]


def webdriver_shown_text(webdriver: Any) -> Optional[str]:
    """``SHOWN_TEXT_JS`` through a WebDriver session, or ``None`` from a page or a browser that cannot run it."""
    try:
        return webdriver.execute_script(f"return ({SHOWN_TEXT_JS})();")
    except WebDriverException as e:
        raise_if_session_dead(e)
        internal_logger.debug("The page did not give the text it shows: %s", e)
        return None
