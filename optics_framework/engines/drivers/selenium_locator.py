"""Find web elements for the Selenium element sources."""

import time
from typing import Any

from selenium.common.exceptions import InvalidSelectorException, StaleElementReferenceException
from selenium.webdriver.common.by import By

from optics_framework.common import poll_wait, utils

_RENDERED = "//*[not(self::script or self::style or self::noscript or self::template)]"
_ON_SCREEN_FLAGS = f"return ({utils.VISIBLE_FLAGS_JS})(arguments[0], true);"
_POLL_INTERVAL_S = 0.25

# A document CSS miss can still match in an open shadow root. Use the browser's
# selector engine within each root, and allow combinators to cross to the host.
_SHADOW_MATCHES_JS = r"""
const selector = arguments[0];
const split = (css) => {
    const boundaries = /\\(?:[\da-fA-F]{1,6}(?:\r\n|[ \t\r\n\f])?|[\s\S])|"(?:\\[\s\S]|[^"\\])*"|'(?:\\[\s\S]|[^'\\])*'|\/\*[\s\S]*?\*\/|[\[\](),>+~]|[ \t\r\n\f]+/g;
    const groups = [[]];
    let offset = 0, depth = 0, relation = null;
    const add = (end) => {
        const part = css.slice(offset, end);
        if (!part || !part.replace(/\/\*[\s\S]*?\*\//g, "")) return false;
        groups.at(-1).push({ part, relation });
        return true;
    };
    for (const {0: token, index} of css.matchAll(boundaries)) {
        if (token === '[' || token === '(') depth++;
        else if (token === ']' || token === ')') depth--;
        else if (depth === 0 && /^[,>+~ \t\r\n\f]/.test(token)) {
            const added = add(index);
            offset = index + token.length;
            if (token === ',') {
                groups.push([]);
                relation = null;
            } else if (token.trim()) {
                relation = token;
            } else if (added) {
                relation = ' ';
            }
        }
    }
    add(css.length);
    return groups;
};
const chains = split(selector).filter((group) => group.length > 1);
const parent = (el) => el.parentElement || el.getRootNode().host;
const previous = (el) => el.previousElementSibling;
const matches = (el, chain, index) => {
    const {part, relation} = chain[index];
    if (!el.matches(part)) return false;
    if (index === 0) return true;
    const hop = relation === '+' || relation === '~' ? previous : parent;
    for (let next = hop(el); next; next = hop(next)) {
        if (matches(next, chain, index - 1)) return true;
        if (relation === '+' || relation === '>') break;
    }
    return false;
};
const roots = [document];
const hits = [];
for (const root of roots) {
    const local = root === document ? new Set() : new Set(root.querySelectorAll(selector));
    for (const el of root.querySelectorAll('*')) {
        if (el.shadowRoot) roots.push(el.shadowRoot);
        if (root !== document && (local.has(el) || chains.some((chain) => matches(el, chain, chain.length - 1)))) {
            hits.push(el);
        }
    }
}
return hits;
"""


def find(driver: Any, element: str, index: int = 0, *, visible: bool = False, timeout_s: float = 0.0) -> Any:
    """The ``index``-th match of ``element`` (on screen when ``visible``), or ``None`` after ``timeout_s``."""
    webdriver = driver.require_webdriver()
    element_type = utils.determine_element_type(element)
    queries = _queries(element, _strict_element_match(driver), element_type)
    pierce_shadow = element_type == "CSS"
    looks = poll_wait.Looks(_POLL_INTERVAL_S, time.monotonic() + timeout_s)
    while True:
        for query in queries:
            matches = _matches(webdriver, query, visible, pierce_shadow=pierce_shadow)
            if len(matches) > index:
                return matches[index]
        if looks.over():
            return None


def count(driver: Any, element: str) -> int:
    """How many nodes the first query of ``element`` that matches anything finds."""
    webdriver = driver.require_webdriver()
    element_type = utils.determine_element_type(element)
    for query in _queries(element, _strict_element_match(driver), element_type):
        matches = _matches(webdriver, query, False, pierce_shadow=element_type == "CSS")
        if matches:
            return len(matches)
    return 0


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


def _matches(webdriver: Any, query: tuple[str, str], visible: bool, *, pierce_shadow: bool) -> list[Any]:
    try:
        matches = webdriver.find_elements(*query)
        if not matches and pierce_shadow:
            matches = webdriver.execute_script(_SHADOW_MATCHES_JS, query[1])
        if visible and matches:
            flags = webdriver.execute_script(_ON_SCREEN_FLAGS, matches)
            matches = [match for match, shown in zip(matches, flags) if shown]
    except (InvalidSelectorException, StaleElementReferenceException):
        return []
    return matches


def _strict_element_match(driver: Any) -> bool:
    try:
        return bool(driver.event_sdk.config_handler.config.strict_element_match)
    except AttributeError:
        return False


def _queries(element: str, strict: bool, element_type: str) -> list[tuple[str, str]]:
    """The lookups ``element`` may mean, most specific first."""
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
