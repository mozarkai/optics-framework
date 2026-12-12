"""Find web elements for the Selenium element sources."""

import time
from typing import Any

from selenium.common.exceptions import InvalidSelectorException, StaleElementReferenceException
from selenium.webdriver.common.by import By

from optics_framework.common import poll_wait, utils
from optics_framework.engines.drivers.web_visibility import VISIBLE_FLAGS_JS

_RENDERED = "//*[not(self::script or self::style or self::noscript or self::template)]"
_ON_SCREEN_FLAGS = f"return ({VISIBLE_FLAGS_JS})(arguments[0], true);"
_POLL_INTERVAL_S = 0.25


def find(
    driver: Any, element: str, index: int = 0, *, visible: bool = False, timeout_s: float = 0.0,
    fallbacks: poll_wait.Fallbacks | None = None,
) -> Any:
    """The ``index``-th match of ``element`` (on screen when ``visible``), or ``None`` after ``timeout_s``.

    With ``fallbacks``, each look tries them after ``element``, in order, and the first one present wins. A later
    locator counts only on the screen, so a hidden node of one (a template, say) does not end the element's wait."""
    webdriver = driver.require_webdriver()
    strict = utils.strict_element_match(driver)
    own = [(element, query, visible) for query in _queries(element, strict)]
    later = [(each, query, True) for each in poll_wait.in_order(element, fallbacks)[1:] for query in _queries(each, strict)]
    looks = poll_wait.Looks(_POLL_INTERVAL_S, time.monotonic() + timeout_s, fallbacks)
    stop_at = None  # the first look tries every query; a later one starts no later locator's query past the deadline
    while True:
        found, match = _first_present(webdriver, own, index)
        if match is None:
            found, match = _first_present(webdriver, looks.tried([], later), index, stop_at)
        stop_at = looks.deadline
        if match is not None:
            poll_wait.found(element, found, fallbacks)
            return match
        if looks.over():
            return None


def _first_present(
    webdriver: Any, queries: list[tuple[str, tuple[str, str], bool]], index: int, stop_at: float | None = None,
) -> tuple[str, Any]:
    """The locator of the first query with an ``index``-th match (on screen where its flag says so), and that match;
    ``None`` for no match. No query starts once ``stop_at`` (``time.monotonic``) has passed."""
    for locator, query, visible in queries:
        if stop_at is not None and time.monotonic() >= stop_at:
            break
        matches = _matches(webdriver, query, visible)
        if len(matches) > index:
            return locator, matches[index]
    return "", None


def count(driver: Any, element: str) -> int:
    """How many nodes the first query of ``element`` that matches anything finds."""
    webdriver = driver.require_webdriver()
    return next((len(m) for q in _queries(element, utils.strict_element_match(driver)) if (m := _matches(webdriver, q, False))), 0)


def check(driver: Any, elements: list[str], visible: bool = False) -> list[bool]:
    """One look, no waiting: whether each element is present, or on screen when ``visible``."""
    return [find(driver, element, visible=visible) is not None for element in elements]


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


def _matches(webdriver: Any, query: tuple[str, str], visible: bool) -> list[Any]:
    try:
        matches = webdriver.find_elements(*query)
        if visible and matches:
            flags = webdriver.execute_script(_ON_SCREEN_FLAGS, matches)
            matches = [match for match, shown in zip(matches, flags) if shown]
    except (InvalidSelectorException, StaleElementReferenceException):
        return []
    return matches


def _queries(element: str, strict: bool) -> list[tuple[str, str]]:
    """The lookups ``element`` may mean, most specific first."""
    element_type = utils.determine_element_type(element)
    if element_type == "CSS":
        return [(By.CSS_SELECTOR, utils.without_prefix(element, "css="))]
    if element_type == "XPath":
        return [(By.XPATH, utils.without_prefix(element, utils.XPATH_PREFIX))]
    if element_type != "Text":
        return []
    value = utils.without_prefix(element, "text=")
    literal = utils.xpath_literal(value)
    exact = (By.XPATH, f"{_RENDERED}[normalize-space(text())={literal}]")
    if strict:
        return [exact]
    return [
        exact, (By.XPATH, f"{_RENDERED}[contains(text(), {literal})]"),
        (By.ID, value), (By.NAME, value), (By.CLASS_NAME, value), (By.TAG_NAME, value),
        (By.LINK_TEXT, value), (By.PARTIAL_LINK_TEXT, value), (By.CSS_SELECTOR, value), (By.XPATH, value),
    ]
