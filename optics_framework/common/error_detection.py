"""Shared on-screen error-detection primitives.

Used by both the CLI/TestRunner path (`_capture_end_of_run_artifacts`) and the
library `Optics` class (`capture_and_detect`) so the matching logic lives in
one place.
"""
import re
import xml.etree.ElementTree as ET  # nosec B405
from typing import Any, Dict, Iterable, Iterator, List, Optional

from optics_framework.common.logging_config import internal_logger
from optics_framework.common.text_match import holds_words

try:
    from bs4 import BeautifulSoup as _BeautifulSoup
    _BS4_AVAILABLE = True
except ImportError:
    _BeautifulSoup = None  # type: ignore[assignment,misc]
    _BS4_AVAILABLE = False

# The JUnit test case and run result that report the errors found on the final screen.
ON_SCREEN_ERROR_CASE = "on-screen-error-detection"
ON_SCREEN_ERROR_CHECK_INCOMPLETE_CASE = "on-screen-error-check-incomplete"


def is_incomplete_error_check_case(name: str) -> bool:
    """True for the synthetic test case emitted when a final-screen check could not finish."""
    return name == ON_SCREEN_ERROR_CHECK_INCOMPLETE_CASE or name.startswith(
        f"{ON_SCREEN_ERROR_CHECK_INCOMPLETE_CASE} "
    )

# Attributes in mobile XML (Appium/XCUITest) that carry user-visible text.
# NOTE: kept platform-neutral on purpose — these names are common across
# Android (uiautomator) and iOS (XCUITest) page sources. Add new on-screen-text
# attributes here as other element sources are supported.
MOBILE_TEXT_ATTRS = ("text", "content-desc", "label", "value", "hint", "name")

# Regex fallback for when the XML is malformed and ElementTree can't parse it.
# The leading ``(?<![\w-])`` ensures we only match a *whole* attribute name and
# never a suffix of a longer one — e.g. ``data-text``, ``aria-label`` and
# ``tab-name`` must NOT match ``text``/``label``/``name``.
_MOBILE_TEXT_ATTRS_RE = re.compile(
    r'(?<![\w-])(?:text|content-desc|label|value|hint|name)="([^"]*)"'
)


_BLOCK_END = "\x1e"
_INLINE_TAGS = frozenset(
    "a abbr b bdi bdo br cite code data del dfn em font i ins kbd mark q s samp small span strong sub sup time tt u var wbr".split()
)
# A list box shows its options; what is chosen in a closed <select> is not in its markup.
_NOT_SHOWN = "head, noscript, datalist, [hidden], select:not([multiple], [size]) option, select[size='1']:not([multiple]) option"
_DECLARED = re.compile(r"(?:^|;)\s*(display|visibility)\s*:\s*([\w-]+)\s*(!\s*important)?", re.IGNORECASE)


def _lines(texts: Iterable[str]) -> str:
    return "\n".join(filter(None, (" ".join(text.split()) for text in texts)))


def _html_text(page_source: str) -> str:
    if not _BS4_AVAILABLE or _BeautifulSoup is None:
        internal_logger.warning(
            "beautifulsoup4 is not installed; cannot extract visible text "
            "from HTML page source. Install the 'beautifulsoup4' package to "
            "enable HTML error detection."
        )
        return ""
    # Only guard against malformed-markup parse failures here — the import
    # is handled at module load, so this never masks an ImportError.
    try:
        soup = _BeautifulSoup(page_source, "lxml")
    except (ValueError, TypeError) as exc:
        internal_logger.warning("Failed to parse HTML page source: %s", exc)
        return ""
    _drop_hidden(soup)
    for node in soup.find_all(lambda tag: tag.name not in _INLINE_TAGS):
        node.insert_before(_BLOCK_END)
        node.insert_after(_BLOCK_END)
    for node in soup.find_all("br"):
        node.insert_after(" ")
    return _lines(soup.get_text().split(_BLOCK_END))


def _own_style(element: Any) -> Dict[str, str]:
    """The ``display`` and ``visibility`` that the element's own style ends up with: the last of each, an important one first."""
    declared = sorted(_DECLARED.findall(element.get("style", "")), key=lambda declaration: bool(declaration[2]))
    return {name.lower(): value.lower() for name, value, _ in declared}


def _drop_hidden(soup: Any) -> None:
    for node in soup.select(_NOT_SHOWN):
        node.extract()
    for node in soup.find_all(style=True):
        if _own_style(node).get("display") == "none":
            node.extract()
    for node in soup.find_all(style=True):
        if _own_style(node).get("visibility") not in ("hidden", "collapse"):
            continue
        for text in node.find_all(string=True):
            # An element inside can set its own visibility.
            if text.find_parent(lambda parent: "visibility" in _own_style(parent)) is node:
                text.extract()


def shown_nodes(root: Any) -> Iterator[Any]:
    """The mobile nodes that show, in order. One that does not say follows the node around it; one that says so answers for
    itself, because an iOS container that is not visible can hold an element that is."""
    waiting = [(root, True)]
    while waiting:
        node, shown = waiting.pop()
        said = [value for value in (node.get("displayed"), node.get("visible")) if value]
        shown = "false" not in said if said else shown
        if shown:
            yield node
        waiting.extend((child, shown) for child in reversed(node))


def extract_visible_text(page_source: str) -> str:
    """The text a page source shows, one line for each separate text, so words of two labels never read as one phrase.

    HTML gives its blocks, without what the markup itself hides; a stylesheet's hiding is known only to the browser
    (``ElementSourceInterface.get_shown_text``). It gives ``""`` when bs4 is unavailable or parsing fails: raw HTML
    would match on class names such as ``class="error"``.

    Mobile XML gives the attributes that carry on-screen text, without nodes marked as not shown. Malformed XML is read
    with a regex.
    """
    if page_source.lstrip().lower().startswith(("<html", "<!doctype")):
        return _html_text(page_source)
    try:
        root = ET.fromstring(page_source)  # nosec B314
    except ET.ParseError:
        return _lines(_MOBILE_TEXT_ATTRS_RE.findall(page_source))
    return _lines(node.get(attr) or "" for node in shown_nodes(root) for attr in MOBILE_TEXT_ATTRS)


def describe_detected_error(error: Dict) -> str:
    """One detected error as ``code | severity | match_string | description``, leaving out empty parts; the device that shows it comes first."""
    parts = (error.get("device", ""), error["error_code"], error.get("severity", ""), error.get("match_string", ""), error.get("description", ""))
    return " | ".join(filter(None, parts))


def screen_error_reason(errors: List[Dict]) -> str:
    """The errors as a test case's failure reason: ``code: description``, or the matched text without a description."""
    return "; ".join(
        ": ".join(filter(None, (error.get("device"), error["error_code"], error.get("description") or error.get("match_string"))))
        for error in errors
    )


def _whole_numbers(text: str) -> str:
    """``text`` with each number in one piece, so ``500`` is not a word of ``1,500`` or ``500.00``."""
    return re.sub(r"(?<=\d)[.,:](?=\d)", "_", text)


def detect_errors_in_text(
    searchable: str,
    error_definitions: Dict[str, Dict[str, str] | List[Dict[str, str]]],
    context_label: Optional[str] = None,
    test_case: Optional[str] = None,
) -> List[Dict]:
    """OR-match each error definition's ``match_string`` OR ``error_code`` against each line of ``searchable``.

    A line holds a match string when its words are there whole and side by side, in any case, so ``E12`` is not in
    ``DE12`` and ``404`` is not in ``1,404``. Neither is a regular expression or a glob pattern. A code that is only
    a number is looked for by itself only when it has no match string: on a screen it reads like any other number.

    Returns a list of matched dicts of shape
    ``{error_code, matched_on, match_string, description, severity, ...}``.
    When ``context_label`` is provided, each entry also carries
    ``detected_at=context_label``; when ``test_case`` is provided, the entry
    carries ``test_case=...``. These two keys are the only ones that vary
    between callers; the core fields are always present.

    ``matched_on`` is ``"match_string"`` when the ``match_string`` column
    triggered the match, or ``"code"`` when only the ``error_code`` was present.
    A code with several definitions gives one entry per match string found, or
    one entry, with its first definition, for the code alone.
    """
    lines = [_whole_numbers(line) for line in searchable.splitlines()]

    def shows(wanted: str) -> bool:
        return any(holds_words(line, _whole_numbers(wanted)) for line in lines)

    found: List[tuple[str, str, Dict[str, str]]] = []
    for code, definitions in error_definitions.items():
        if isinstance(definitions, dict):
            definitions = [definitions]
        with_text = [meta for meta in definitions if meta.get("match_string")]
        by_text = [meta for meta in with_text if shows(meta["match_string"])]
        if by_text:
            found.extend((code, "match_string", meta) for meta in by_text)
        elif definitions and not (with_text and code.isdigit()) and shows(code):
            found.append((code, "code", definitions[0]))
    matched: List[Dict] = []
    for code, matched_on, meta in found:
        entry: Dict = {"error_code": code, "matched_on": matched_on, **meta}
        if context_label:
            entry["detected_at"] = context_label
        if test_case:
            entry["test_case"] = test_case
        matched.append(entry)
    return matched
