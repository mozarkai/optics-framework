"""Find web elements for the Selenium element sources."""

import time
from collections.abc import Callable
from typing import Any

from selenium.common.exceptions import InvalidSelectorException, StaleElementReferenceException
from selenium.webdriver.common.by import By

from optics_framework.common import poll_wait, utils
from optics_framework.engines.drivers.web_visibility import VISIBLE_FLAGS_JS

_RENDERED = "//*[not(self::script or self::style or self::noscript or self::template)]"
# WebDriver lets send_keys fill a file input it cannot interact with, and Selenium cannot answer a file chooser, so a
# lookup to act on keeps a hidden file input: on a page that opens the chooser from a styled button, it is the only way
# to upload.
_VISIBLE_FLAGS = (
    f"const [els, onScreen, fileInputs] = arguments; return ({VISIBLE_FLAGS_JS})(els, onScreen)"
    ".map((shown, i) => shown || (fileInputs && els[i].matches('input[type=file]')));"
)
_POLL_INTERVAL_S = 0.25

Query = tuple[str, str]


def find(driver: Any, element: str, index: int = 0, *, visible_only: bool = True, on_screen: bool = False, timeout_s: float = 0.0) -> Any:
    """The ``index``-th (visible) match of ``element``, or ``None`` after ``timeout_s``; see ``playwright_locator.find``."""
    webdriver = driver.require_webdriver()
    rungs = _rungs(element, utils.strict_element_match(driver))
    looks = poll_wait.Looks(_POLL_INTERVAL_S, time.monotonic() + timeout_s)
    while True:
        look = _look(webdriver, visible_only, on_screen, file_inputs=not on_screen)
        for rung in rungs:
            matches = look(rung)
            if len(matches) > index:
                return matches[index]
        if looks.over():
            return None


def count(driver: Any, element: str) -> int:
    """How many visible nodes the first rung of ``element`` with a visible match finds."""
    look = _look(driver.require_webdriver(), True, False)
    return next((len(m) for rung in _rungs(element, utils.strict_element_match(driver)) if (m := look(rung))), 0)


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


def _look(webdriver: Any, visible_only: bool, on_screen: bool, file_inputs: bool = False) -> Callable[[tuple[Query, ...]], list[Any]]:
    """One look at the page: a rung's matches, its queries' matches in order, each query asked once per look."""
    found: dict[Query, list[Any]] = {}

    def matches(rung: tuple[Query, ...]) -> list[Any]:
        for query in rung:
            if query not in found:
                found[query] = _matches(webdriver, query, visible_only, on_screen, file_inputs)
        return [match for query in rung for match in found[query]]

    return matches


def _matches(webdriver: Any, query: Query, visible_only: bool, on_screen: bool, file_inputs: bool = False) -> list[Any]:
    try:
        matches = webdriver.find_elements(*query)
        if visible_only and matches:
            flags = webdriver.execute_script(_VISIBLE_FLAGS, matches, on_screen, file_inputs)
            matches = [match for match, shown in zip(matches, flags) if shown]
    except (InvalidSelectorException, StaleElementReferenceException):
        return []
    return matches


def _rungs(element: str, strict: bool) -> list[tuple[Query, ...]]:
    """The lookups ``element`` may mean, most specific first; ``index`` and the count run over one rung's matches."""
    element_type = utils.determine_element_type(element)
    if element_type == "CSS":
        return [((By.CSS_SELECTOR, utils.without_prefix(element, "css=")),)]
    if element_type == "XPath":
        return [((By.XPATH, utils.without_prefix(element, utils.XPATH_PREFIX)),)]
    if element_type != "Text":
        return []
    value = utils.without_prefix(element, "text=")
    literal = utils.xpath_literal(value)
    # A string function given text() reads only the first text node (the whitespace before an icon, or the words
    # before an inline child), so each text node is tested on its own.
    same = f"normalize-space(.)={literal}"
    exact = (By.XPATH, f"{_RENDERED}[text()[{same}]]")
    exact_split = _split_text_query(same, same)
    if strict:
        return [(exact,), (exact, exact_split)]
    contains = (By.XPATH, f"{_RENDERED}[text()[contains(., {literal})]]")
    contains_split = _split_text_query(f"contains(normalize-space(.), {literal})", f"contains(., {literal})")
    by_value = [By.ID, By.NAME, By.CLASS_NAME, By.TAG_NAME, By.LINK_TEXT, By.PARTIAL_LINK_TEXT, By.CSS_SELECTOR, By.XPATH]
    return [(exact,), (contains,), *(((by, value),) for by in by_value), (exact, exact_split), (contains, contains_split)]


def _split_text_query(whole: str, own: str) -> Query:
    """The innermost elements whose whole text meets ``whole`` and no text node of their own meets ``own``.

    Such an element holds a label an inline child splits (``Add to <b>cart</b>``).
    """
    return By.XPATH, f"{_RENDERED}[{whole} and not(*[{whole}]) and not(text()[{own}])]"
