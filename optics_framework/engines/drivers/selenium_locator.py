"""Find web elements for the Selenium element sources."""

import time
from typing import Any

from selenium.common.exceptions import InvalidSelectorException, JavascriptException, StaleElementReferenceException
from selenium.webdriver.common.by import By

from optics_framework.common import poll_wait, utils
from optics_framework.engines.drivers.web_visibility import VISIBLE_FLAGS_JS, VISIBLE_RECTS_JS

_RENDERED = "//*[not(self::script or self::style or self::noscript or self::template)]"
# WebDriver lets send_keys fill a file input it cannot interact with, and Selenium cannot answer a file chooser, so a
# lookup to act on keeps a hidden file input: on a page that opens the chooser from a styled button, it is the only way
# to upload.
_VISIBLE_FLAGS = (
    f"const [els, onScreen, fileInputs] = arguments; return ({VISIBLE_FLAGS_JS})(els, onScreen)"
    ".map((shown, i) => shown || (fileInputs && els[i].matches('input[type=file]')));"
)
_POLL_INTERVAL_S = 0.25
# One in-page pass answering the batched bare-text queries at once: the winner (the first query
# with a match past the wanted index, as _queries orders them) plus each query's visible count.
# Link-text queries are not batched: WebDriver's rendered-text rules (line breaks preserved)
# differ from any in-page normalization, so they keep their per-query probing between phases.
_BATCH_PROBE_JS = (
    "const [specs, onScreen, fileInputs, wanted, visibleOnly] = arguments;"
    "const els = Array.from(document.querySelectorAll('*'));"
    "const indexByElement = new Map(els.map((el, i) => [el, i]));"
    r"""
    // XPath normalize-space: collapse XML whitespace (space/tab/CR/LF only, so a nonbreaking
    // space stays itself) and trim, applied to node text only; the locator literal stays raw,
    // as in the text() queries this replaces.
    const xpathNorm = (s) => String(s).replace(/[ \t\n\r]+/g, ' ').replace(/^ | $/g, '');
    const norm = (s) => (s == null ? '' : String(s).replace(/\s+/g, ' ').trim());
    const rendered = (el) => !['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEMPLATE'].includes(el.tagName);
    const textNodes = (el) => Array.from(el.childNodes).filter((n) => n.nodeType === 3).map((n) => n.textContent);

    const byIndex = (fn) => els.map((el, i) => (fn(el, i) ? i : -1)).filter((i) => i >= 0);
    const isSyntaxError = (e) => e && (e.name === 'SyntaxError' || String(e.name || '').includes('INVALID_EXPRESSION')
        || String(e.message || '').includes('not a valid selector') || String(e.message || '').includes('not a valid XPath'));
    const matchSpec = (spec) => {
        const v = spec.value;
        switch (spec.kind) {
            case 'textExact': return byIndex((el) => rendered(el) && textNodes(el).some((t) => xpathNorm(t) === v));
            case 'textContains': return byIndex((el) => rendered(el) && textNodes(el).some((t) => t.includes(v)));
            case 'id': return byIndex((el) => el.getAttribute('id') === v);
            case 'name': return byIndex((el) => el.getAttribute('name') === v);
            case 'class': return (!v || /\s/.test(v)) ? [] : byIndex((el) => el.classList.contains(v));
            case 'tag': return byIndex((el) => el.tagName.toLowerCase() === String(v).toLowerCase());
            case 'css': {
                let selected;
                try { selected = new Set(document.querySelectorAll(v)); } catch (e) { if (isSyntaxError(e)) return []; throw e; }
                return byIndex((el) => selected.has(el));
            }
            case 'xpath': {
                let snap;
                try { snap = document.evaluate(v, document, null, XPathResult.ORDERED_NODE_SNAPSHOT_TYPE, null); }
                catch (e) { if (isSyntaxError(e)) return []; throw e; }
                const found = [];
                for (let i = 0; i < snap.snapshotLength; i++) {
                    const n = snap.snapshotItem(i);
                    if (n.nodeType !== 1) return [];  // WebDriver rejects non-element results wholesale
                    found.push(indexByElement.get(n));
                }
                return found.filter((i) => i !== undefined);
            }
            default: return [];
        }
    };
    const matchedPerSpec = [];
    let errored = false;
    for (const spec of specs) {
        let matched = [];
        try { matched = matchSpec(spec); } catch (e) { errored = true; }
        matchedPerSpec.push(matched);
    }
    if (errored) return {found: null, counts: [], error: true};
    let rectByIndex = new Map();
    if (visibleOnly) {
        const union = [...new Set(matchedPerSpec.flat())].sort((a, b) => a - b);
        const rects = (""" + VISIBLE_RECTS_JS + r""")(union.map((i) => els[i]), onScreen);
        rectByIndex = new Map(union.map((elIndex, k) => [elIndex, rects[k]]));
    }
    const counts = [];
    let found = null;
    for (const matched of matchedPerSpec) {
        const visible = visibleOnly
            ? matched.filter((i) => rectByIndex.get(i) !== null || (fileInputs && els[i].matches('input[type="file"]')))
            : matched;
        counts.push(visible.length);
        if (found === null && visible.length > wanted) found = els[visible[wanted]];
    }
    return {found: found, counts: counts, error: false};
    """
)
_FALLBACK = object()  # the batched script refused: probe per query, as before


def find(driver: Any, element: str, index: int = 0, *, visible_only: bool = True, on_screen: bool = False, timeout_s: float = 0.0) -> Any:
    """The ``index``-th (visible) match of ``element``, or ``None`` after ``timeout_s``; see ``playwright_locator.find``."""
    webdriver = driver.require_webdriver()
    strict = utils.strict_element_match(driver)
    queries = _queries(element, strict)
    specs = _batched_specs(element, strict)
    looks = poll_wait.Looks(_POLL_INTERVAL_S, time.monotonic() + timeout_s)
    while True:
        found = _batched_find(webdriver, specs, queries, index, visible_only, on_screen)
        if found is not None:
            return found
        if looks.over():
            return None


def _batched_find(webdriver: Any, specs, queries: list, index: int, visible_only: bool, on_screen: bool) -> Any:
    """One poll: batched early queries, then WebDriver link-text queries, then batched CSS/XPath.

    Link text keeps WebDriver's own probing (its rendered-text rules differ from in-page
    normalization). A refused batch script falls back to probing its segment per query.
    """
    if specs is None:
        return _probe_queries(webdriver, queries, index, visible_only, on_screen)
    early, late = specs
    outcome = _batched_once(webdriver, early, index, visible_only, on_screen, not on_screen)
    if outcome is _FALLBACK:
        return _probe_queries(webdriver, queries, index, visible_only, on_screen)
    if outcome["found"] is not None:
        return outcome["found"]
    found = _probe_queries(webdriver, queries[6:8], index, visible_only, on_screen)
    if found is not None or not late:
        return found
    outcome = _batched_once(webdriver, late, index, visible_only, on_screen, not on_screen)
    if outcome is _FALLBACK:
        return _probe_queries(webdriver, queries[8:10], index, visible_only, on_screen)
    return outcome["found"]


def _probe_queries(webdriver: Any, queries: list, index: int, visible_only: bool, on_screen: bool) -> Any:
    for query in queries:
        matches = _matches(webdriver, query, visible_only, on_screen, file_inputs=not on_screen)
        if len(matches) > index:
            return matches[index]
    return None


def count(driver: Any, element: str) -> int:
    """How many visible nodes the first query of ``element`` with a visible match finds."""
    webdriver = driver.require_webdriver()
    queries = _queries(element, utils.strict_element_match(driver))
    specs = _batched_specs(element, utils.strict_element_match(driver))
    if specs is not None:
        counted = _batched_count(webdriver, specs, queries)
        if counted is not _FALLBACK:
            return counted
    return next((len(m) for q in queries if (m := _matches(webdriver, q, True, False))), 0)


def _batched_count(webdriver: Any, specs: tuple[list[dict], list[dict]], queries: list) -> Any:
    """The batched count in query order (link-text kinds probed per query), or ``_FALLBACK``."""
    early, late = specs
    outcome = _batched_once(webdriver, early, 0, True, False, False)
    if outcome is _FALLBACK:
        return _FALLBACK
    counted = next((found for found in outcome["counts"] if found), 0)
    if counted:
        return counted
    for query in queries[6:8]:
        matches = _matches(webdriver, query, True, False)
        if matches:
            return len(matches)
    if not late:
        return 0
    outcome = _batched_once(webdriver, late, 0, True, False, False)
    return _FALLBACK if outcome is _FALLBACK else next((found for found in outcome["counts"] if found), 0)


def _batched_specs(element: str, strict: bool) -> tuple[list[dict], list[dict]] | None:
    """The bare-text queries of ``_queries`` as (early, late) probe specs, or ``None`` outside that path.

    Link-text kinds sit between the phases and keep WebDriver probing (see ``_batched_find``).
    """
    if utils.determine_element_type(element) != "Text":
        return None
    value = utils.without_prefix(element, "text=")
    if strict:
        return ([{"kind": "textExact", "value": value}], [])
    early = [
        {"kind": kind, "value": value}
        for kind in ("textExact", "textContains", "id", "name", "class", "tag")
    ]
    late = [{"kind": kind, "value": value} for kind in ("css", "xpath")]
    return early, late


def _batched_once(webdriver: Any, specs: list[dict], index: int, visible_only: bool, on_screen: bool, file_inputs: bool) -> Any:
    """One batched probe: ``{"found": element-or-None, "counts": [...]}``, or ``_FALLBACK`` when the page refuses the script."""
    try:
        result = webdriver.execute_script(_BATCH_PROBE_JS, specs, on_screen, file_inputs, index, visible_only)
    except (InvalidSelectorException, StaleElementReferenceException, JavascriptException):
        return _FALLBACK
    # A query that could not be evaluated is not a miss: probe per query rather than certify absence.
    return _FALLBACK if not isinstance(result, dict) or result.get("error") else result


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


def _matches(webdriver: Any, query: tuple[str, str], visible_only: bool, on_screen: bool, file_inputs: bool = False) -> list[Any]:
    try:
        matches = webdriver.find_elements(*query)
        if visible_only and matches:
            flags = webdriver.execute_script(_VISIBLE_FLAGS, matches, on_screen, file_inputs)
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
    # A string function given text() reads only the first text node (the whitespace before an icon, or the words
    # before an inline child), so each text node is tested on its own.
    exact = (By.XPATH, f"{_RENDERED}[text()[normalize-space(.)={literal}]]")
    if strict:
        return [exact]
    return [
        exact, (By.XPATH, f"{_RENDERED}[text()[contains(., {literal})]]"),
        (By.ID, value), (By.NAME, value), (By.CLASS_NAME, value), (By.TAG_NAME, value),
        (By.LINK_TEXT, value), (By.PARTIAL_LINK_TEXT, value), (By.CSS_SELECTOR, value), (By.XPATH, value),
    ]
