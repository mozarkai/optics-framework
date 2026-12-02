import itertools
import re
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, List, Dict, Tuple, Optional, cast
from fuzzywuzzy import fuzz
from lxml import etree
from optics_framework.common.logging_config import internal_logger
from optics_framework.common import utils
from optics_framework.common.error import Code, ElementNotFound, OpticsError
from optics_framework.common.page_masking import masked_appium_source
from optics_framework.common.xpath_index import XPathIndex
## Removed import of get_appium_driver (no longer needed)


# XPath attribute sets for get_xpath (mobile-centric with web-friendly aliases)
# A resource id goes first: an accessibility description can hold a reading, an id never does.
XPATH_UNIQUE_ATTRIBUTES = [
    "resource-id", "accessibility-id", "name", "id", "content-desc",
]
# What an element shows; an iOS name or Android description equal to one of these is that text, not an identifier.
SHOWN_ATTRIBUTES = ("text", "label", "value")
NAME_ATTRIBUTES = ("name", "content-desc")
XPATH_MAYBE_UNIQUE_ATTRIBUTES = ["label", "text", "value"]
# An input's text/value is what was typed into it, so its locator names it by its hint instead.
XPATH_INPUT_MAYBE_UNIQUE_ATTRIBUTES = ["label", "hint", "placeholderValue"]

# What names a TV page node that has no text of its own.
DOM_LABEL_ATTRIBUTES = ("aria-label", "placeholder", "title", "alt")
# A TV page is a DOM (tv_page_source); its own words are its text nodes, which no phone hierarchy has.
DOM_ROOT = "html"
DOM_TEXT = "dom-text"
DOM_STRATEGIES = (*DOM_LABEL_ATTRIBUTES, DOM_TEXT)
_XPATH_SPACE = re.compile(r"[ \t\r\n]+")
# What a TV page node affords, read from its HTML.
DOM_TAP_TAGS = frozenset({"a", "button", "select", "summary", "option"})
DOM_TAP_ROLES = frozenset({"button", "link", "tab", "menuitem", "option", "gridcell", "treeitem"})
DOM_TAP_INPUT_TYPES = frozenset({"button", "submit", "reset", "image"})
DOM_TOGGLE_ROLES = frozenset({"checkbox", "radio", "switch", "menuitemcheckbox", "menuitemradio"})
DOM_TOGGLE_INPUT_TYPES = frozenset({"checkbox", "radio"})
DOM_EDITABLE_VALUES = frozenset({"", "true", "plaintext-only"})
DOM_IMAGE_TAG = "img"
# Tags that read as part of the text around them; any other child breaks it, as a nested list does.
DOM_INLINE_TAGS = frozenset({
    "a", "abbr", "b", "bdi", "bdo", "cite", "code", "data", "dfn", "em", "font", "i", "kbd", "label", "mark", "q", "s",
    "samp", "small", "span", "strong", "sub", "sup", "time", "u", "var",
})
_SIGNED_BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")

# The only attributes get_xpath ever probes, so the only ones worth indexing.
XPATH_INDEXED_ATTRIBUTES = (*XPATH_UNIQUE_ATTRIBUTES, *XPATH_MAYBE_UNIQUE_ATTRIBUTES, "hint", "placeholderValue")
_OBFUSCATED_ID_RE = re.compile(r"\d+_resource_name_obfuscated")

# Class-name fragments for the compact extractor. iOS has no clickable/checkable/
# scrollable attributes, so its XCUIElementType* nodes are classified by name.
# "XCUIElementTypeKey" is deliberately a fragment: it prefix-matches the keyboard
# container too, which drops out as an unlabelled node with actionable descendants.
TAP_CLASS_FRAGMENTS = (
    "Button", "SeekBar", "Slider", "XCUIElementTypeCell", "XCUIElementTypeSwitch",
    "XCUIElementTypeStepper", "XCUIElementTypeLink", "XCUIElementTypeTab", "XCUIElementTypeMenuItem",
    "XCUIElementTypeKey",
)
TOGGLE_CLASS_FRAGMENTS = ("Switch", "CheckBox", "RadioButton", "ToggleButton")
DESKTOP_CONTAINER_TAGS = frozenset({"window", "dialog"})
# A window or page title names the document, not a part of the screen.
AREA_STOP_TAGS = frozenset({"window", "application", "web_area"})
AREA_MAX_CHARS = 40
INPUT_CLASS_FRAGMENTS = (
    "EditText", "TextField", "SecureTextField", "AutoCompleteTextView", "SearchField", "XCUIElementTypeTextView",
    "text_field", "text_area",
)
# A field's text (Android) and value (iOS) hold what was typed, not its name.
FIELD_NAME_ATTRS = ("hint", "content-desc", "label", "name", "placeholderValue")
SCROLL_CLASS_FRAGMENTS = (
    "XCUIElementTypeScrollView", "XCUIElementTypeTable", "XCUIElementTypeCollectionView",
    "XCUIElementTypePickerWheel",
)
COMPACT_LABEL_MAX_CHARS = 120


def _is_desktop_node(node) -> bool:
    """The Xa11y driver's Page source has an ``application`` root; iOS and Android have their own root tags."""
    return node.getroottree().getroot().tag == "application"


def _obfuscated_id(rid: str) -> bool:
    return bool(_OBFUSCATED_ID_RE.fullmatch(rid.rsplit(":id/", 1)[-1]))


def _shown(node) -> set[str]:
    """What ``node`` shows; with no text of its own, its description is that text, as a screen reader reads it."""
    shown = {text for a in SHOWN_ATTRIBUTES if (text := (node.attrib.get(a) or "").strip())}
    return shown or {text for text in [(node.attrib.get("content-desc") or "").strip()] if text}


def _shown_raw(node, shown: set[str]) -> set[str]:
    """Raw attribute values carrying ``shown``, matching ``get_xpath``'s unstripped quotes."""
    return {raw for a in TEXT_ATTRIBUTES if (raw := node.attrib.get(a)) and raw.strip() in shown}


def _identifiers(node) -> list[str]:
    """The attributes that name ``node`` apart from what it shows. A desktop name stays one: a Linux id is a path the
    session makes up, so it is no better than the text."""
    shown = set() if _is_desktop_node(node) else _shown(node)
    return [
        a for a in XPATH_UNIQUE_ATTRIBUTES
        if (value := node.attrib.get(a))
        and not (a in NAME_ATTRIBUTES and value.strip() in shown)
        and not (a == "resource-id" and _obfuscated_id(value))
    ]


LABEL_MAX_LEVELS = 3
LABEL_MAX_CHARS = 40
READING_UNIT_MAX_CHARS = 10
# What a reading is written with besides its digits; the rest of its text (a unit, AM) must stay the same.
READING_MARKS = "0123456789.,:-"
TEXT_ATTRIBUTES = ("text", "name", "label", "value", "content-desc")
_QUOTED_LITERAL_RE = re.compile(r'"[^"]*"|\'[^\']*\'')
_SIBLING_PLACE_RE = re.compile(r"\[\s*\d+\s*\]")
_MATCH_PLACE_RE = re.compile(r"\(//(?P<step>[^/()]+)\)\[\d+\]")
_EXACT_ONLY_XPATH_RE = re.compile(r"::|\btranslate\s*\(|\[[^\[\]]*@[^\[\]]*\](?:\[[^\[\]]*\])*/")


def _is_exact_only_xpath(xpath: str) -> bool:
    """True for relational/anchored/function-predicate XPaths that must miss rather than fuzzy-match an anchor."""
    return bool(_EXACT_ONLY_XPATH_RE.search(_QUOTED_LITERAL_RE.sub('""', xpath)))


def _finds_only(node, xpath: str) -> bool:
    try:
        return node.getroottree().xpath(xpath) == [node]
    except etree.XPathError:
        return False


def _reading_attribute(node, shown: set[str], xpath: str) -> str | None:
    """Shown attribute holding a digit, preferring one quoted in ``xpath``."""
    candidates = [
        a for a in TEXT_ATTRIBUTES
        if (raw := node.attrib.get(a)) and raw.strip() in shown and any(c.isdigit() for c in raw)
    ]
    return next((a for a in candidates if f"@{a}=" in xpath), candidates[0] if candidates else None)


def _quotes_shown(node, xpath: str) -> set[str] | None:
    """Alphanumeric texts ``node`` shows when ``xpath`` quotes one of them on a phone or TV, else None."""
    if _is_desktop_node(node):
        return None
    shown = {text for text in _shown(node) if any(c.isalnum() for c in text)}
    quoted = shown | {raw for raw in _shown_raw(node, shown) if any(c.isalnum() for c in raw)}
    return shown if any(utils.xpath_literal(text) in xpath for text in quoted) else None


def _by_place(node, xpath: str) -> bool:
    """True when a phone or TV element's ``xpath`` picks it by its place among elements it shares a locator with."""
    return not _is_desktop_node(node) and bool(_SIBLING_PLACE_RE.search(_QUOTED_LITERAL_RE.sub('""', xpath)))


def _unplaced_step(xpath: str, by_place: bool, shape: str) -> str | None:
    """For a non-reading that ``xpath`` picks by place, ``(//step)[n]``, its ``step``."""
    if by_place and not shape and (unplaced := _MATCH_PLACE_RE.fullmatch(xpath)):
        return unplaced["step"]
    return None


def _owns(node, own: str | None) -> list[str]:
    """Steps that name ``node`` itself: each identifier, then ``own``."""
    owns = [f"{node.tag}[@{attr}={utils.xpath_literal(node.attrib[attr])}]" for attr in _identifiers(node)]
    return [*owns, own] if own else owns


def _reading_unit(text: str) -> str | None:
    """The single non-numeric unit word of a reading ("" for a bare number), or None when not a reading."""
    if "\n" in text or "\r" in text:
        return None
    words = "".join(" " if c in READING_MARKS else c for c in text).split()
    unit = "".join(words)
    return unit if len(words) <= 1 and len(unit) <= READING_UNIT_MAX_CHARS else None


def _reading_shape(node, shown: set[str], xpath: str) -> str:
    """A predicate for any text of the same shape as ``node``'s reading: it holds a digit and keeps its other text.
    Empty when the text is not a reading: no digit, multiline, or more than one word besides the number."""
    attr = _reading_attribute(node, shown, xpath)
    if not attr:
        return ""
    raw = node.attrib.get(attr, "")
    unit = _reading_unit(raw.strip())
    if unit is None:
        return ""
    spaces = " " + "".join(dict.fromkeys(c for c in raw if c.isspace() and c != " "))
    kept = f"translate(@{attr},'{READING_MARKS}{spaces}','')"
    return f"[translate(@{attr},'0123456789','')!=@{attr} and {kept}={utils.xpath_literal(unit)}]"


def _singleton_text_attrs(root) -> dict[tuple[str, str], Any]:
    """``(attr, raw) -> node`` for values occurring on exactly one node in ``root``, else None."""
    owner: dict[tuple[str, str], Any] = {}
    for element in root.iter():
        if not isinstance(element.tag, str) or "{" in element.tag:
            continue
        for attr in TEXT_ATTRIBUTES:
            raw = element.attrib.get(attr)
            if raw:
                key = (attr, raw)
                owner[key] = None if key in owner else element
    return owner


def _unique_static_labels(root) -> dict[Any, list[tuple[str, str]]]:
    """Per element, its unique ``(attr, raw)`` static labels (one attribute per shown text, built once per tree)."""
    by_node: dict[Any, list[tuple[str, str]]] = {}
    seen_text: dict[Any, set[str]] = {}
    for (attr, raw), element in _singleton_text_attrs(root).items():
        if element is None:
            continue
        text = raw.strip()
        if not _static_label(text) or text not in _shown(element):
            continue
        if text not in seen_text.setdefault(element, set()):
            seen_text[element].add(text)
            by_node.setdefault(element, []).append((attr, raw))
    return by_node


def _descendants_within(ancestor, excluded, max_depth: int) -> Iterator[tuple[Any, int]]:
    """Descendants of ``ancestor`` up to ``max_depth`` hops down, skipping ``excluded`` and its subtree."""
    stack: list[tuple[Any, int]] = [(child, 1) for child in reversed(list(ancestor))]
    while stack:
        element, depth = stack.pop()
        if element is excluded:
            continue
        yield element, depth
        if depth < max_depth:
            stack.extend((child, depth + 1) for child in reversed(list(element)))


def _labels(ancestor, node, index: "XPathUniquenessIndex", shown: set[str]) -> Iterator[tuple[str, int]]:
    """Unique short one-line texts with no digit, at most ``LABEL_MAX_LEVELS`` inside ``ancestor`` and not inside
    ``node``, each with its levels up to ``ancestor``."""
    if index.unique_labels is None:
        index.unique_labels = _unique_static_labels(node.getroottree().getroot())
    for element, levels in _descendants_within(ancestor, node, LABEL_MAX_LEVELS):
        for attr, raw in index.unique_labels.get(element, ()):
            if raw.strip() not in shown:
                yield f"//*[@{attr}={utils.xpath_literal(raw)}]", levels


def _indexed_step(node: etree.Element, index: "XPathUniquenessIndex") -> str:
    """``/tag`` or ``/tag[n]`` for ``node`` among its same-tag siblings."""
    position = index.sibling_position(node)
    return f"/{node.tag}" if position is None else f"/{node.tag}[{position}]"


def _relative_path(ancestor, node, index: "XPathUniquenessIndex", shape: str, numbered: bool) -> str:
    """Steps from ``ancestor`` down to ``node``; with ``numbered``, each step carries its 1-based place before ``shape``."""
    chain = [node, *itertools.takewhile(lambda e: e is not ancestor, node.iterancestors())][::-1]
    steps = []
    for element in chain:
        pos = index.sibling_position(element) if numbered else None
        place = f"[{pos}]" if pos is not None else ""
        steps.append(f"{element.tag}{place}{shape if element is node else ''}")
    return "/".join(steps)


def _ancestor_path(ancestor, node, index: "XPathUniquenessIndex", shape: str) -> tuple[str, bool] | None:
    """Shortest path from ``ancestor`` to ``node`` alone: unnumbered first, else numbered."""
    for numbered in (False, True):
        path = _relative_path(ancestor, node, index, shape, numbered)
        try:
            if ancestor.xpath(path) == [node]:
                return path, numbered
        except etree.XPathError:
            return None
    return None


def _first_labelled_candidate(
    ancestor, node, index: "XPathUniquenessIndex", shown: set[str], path: str,
) -> str | None:
    for label_xpath, levels in _labels(ancestor, node, index, shown):
        candidate = f"{label_xpath}/ancestor::*[{levels}]/{path}"
        if _finds_only(node, candidate):
            return candidate
    return None


def _crosses_like_siblings(ancestor, node, index: "XPathUniquenessIndex") -> bool:
    """True when an element between ``node`` and ``ancestor`` has siblings of its tag, such as list rows: a path
    through it is unique only while no row like it is added."""
    between = itertools.takewhile(lambda e: e is not ancestor, node.iterancestors())
    return any(index.sibling_position(e) is not None for e in between)


def _in_row(ancestor, node, index: "XPathUniquenessIndex", own: str | None) -> bool:
    """True when ``ancestor`` is inside the row ``node`` belongs to: it holds no other element ``own`` names, and no
    element between them repeats beside like siblings."""
    if own is not None and len(ancestor.xpath(f".//{own}")) != 1:
        return False
    return not _crosses_like_siblings(ancestor, node, index)


def _ancestors_within(
    node, index: "XPathUniquenessIndex", steady: bool, limit: int | None = None, own: str | None = None,
) -> Iterator[Any]:
    """``node``'s ancestors, nearest first; with ``steady``, only those inside its row (see ``_in_row``)."""
    ancestors = itertools.islice(node.iterancestors(), limit)
    return itertools.takewhile(lambda a: not steady or _in_row(a, node, index, own), ancestors)


def _label_xpath(
    node, index: "XPathUniquenessIndex", shown: set[str], shape: str, *, steady: bool = False, own: str | None = None,
) -> tuple[str, bool] | None:
    """``(candidate, numbered)`` from a static label beside ``node``; prefers an unnumbered path. With ``steady``,
    only from a label inside the row ``node`` belongs to."""
    fallback: str | None = None
    for ancestor in _ancestors_within(node, index, steady, LABEL_MAX_LEVELS, own):
        found = _ancestor_path(ancestor, node, index, shape)
        if found is None or (found[1] and fallback is not None):
            continue
        candidate = _first_labelled_candidate(ancestor, node, index, shown, found[0])
        if not candidate:
            continue
        if not found[1]:
            return candidate, False
        fallback = candidate
    return (fallback, True) if fallback else None


def _static_label(text: str) -> bool:
    return (
        2 < len(text) <= LABEL_MAX_CHARS and "\n" not in text
        and any(c.isalpha() for c in text) and not any(c.isdigit() for c in text)
    )


def _is_dom_node(node) -> bool:
    return node.getroottree().getroot().tag == DOM_ROOT


def dom_strategies(root) -> tuple[str, ...]:
    """The strategies a TV page adds after the native ones; a phone's hierarchy has none."""
    return DOM_STRATEGIES if root is not None and root.tag == DOM_ROOT else ()


def _inline_text(node) -> str:
    parts = [node.text or ""]
    for child in node:
        parts += [_inline_text(child) if child.tag in DOM_INLINE_TAGS else " ", child.tail or ""]
    return "".join(parts)


def _inline_wrapper(node) -> bool:
    """A label split across inline children (<span>Watch </span><span>now!</span>) is its parent's words; one child
    alone already carries the whole label."""
    return bool(node.get("bounds")) and len(node) > 1 and all(child.tag in DOM_INLINE_TAGS for child in node)


def dom_words(node) -> str:
    """A TV page node's words when it holds text of its own, read in place with any span inside it."""
    own = (node.text or "") + "".join(child.tail or "" for child in node)
    if not own.strip() and not _inline_wrapper(node):
        return ""
    return _XPATH_SPACE.sub(" ", _inline_text(node)).strip()


def _root_of(tree):
    return tree.getroot() if hasattr(tree, "getroot") else tree


def strategy_values(tree, strategy: str) -> list:
    """Every (node, value) ``strategy`` can match, in document order. A TV page offers only what is on screen: a
    hidden node keeps its attributes for XPath to count, not to be found by."""
    if strategy == DOM_TEXT:
        return [(node, words) for node in tree.xpath("//*") if (words := dom_words(node))]
    nodes = tree.xpath(f"//*[@{strategy}]")
    if _root_of(tree).tag == DOM_ROOT:
        nodes = [node for node in nodes if node.get("bounds")]
    return [(node, node.attrib[strategy].strip()) for node in nodes]


def _suffix_match(strategy: str, value: str, element: str) -> bool:
    """An Android id matches by its name alone (pkg:id/name); a TV page's words and labels match whole."""
    return strategy not in DOM_STRATEGIES and "/" in value and value.rsplit("/", 1)[-1] == element


class XPathUniquenessIndex(XPathIndex):
    """The shared XPath index over the attributes ``get_xpath`` probes."""

    __slots__ = ("unique_labels",)

    def __init__(self, root: Any):
        super().__init__(root, XPATH_INDEXED_ATTRIBUTES)
        self.unique_labels: dict[Any, list[tuple[str, str]]] | None = None


_LOCATOR_ATTRIBUTES = ("resource-id", "text", "content-desc", "name", "value", "label", "hint")
_ANCHOR_ATTRIBUTES = ("resource-id", "name", "label")


def _xpath_step(element) -> tuple[str, bool]:
    """One XPath step for ``element`` and whether it is anchored enough to stop climbing."""
    attributes = [f"@{a}={utils.xpath_literal(element.attrib[a])}" for a in _LOCATOR_ATTRIBUTES if element.attrib.get(a)]
    if attributes:
        return f"{element.tag}[{' and '.join(attributes)}]", any(a in element.attrib for a in _ANCHOR_ATTRIBUTES)
    parent = element.getparent()
    siblings = parent.findall(element.tag) if parent is not None else []
    return f"{element.tag}[{siblings.index(element) + 1 if len(siblings) > 1 else 1}]", False


def _element_xpath(element) -> str:
    """An XPath that climbs from ``element`` to its nearest anchored ancestor."""
    steps = []
    while element is not None:
        step, anchored = _xpath_step(element)
        steps.insert(0, step)
        if anchored:
            break
        element = element.getparent()
    return "//" + "/".join(steps)


_UNSET = object()


class UIHelper:
    def __init__(self, appium_driver):
        """
        Initialize UIHelper with Appium object (not just WebDriver).
        """
        self.driver = appium_driver
        self._thread_state = threading.local()
        self._latest_snapshot = (None, None)
        self._held = threading.local()

    @contextmanager
    def one_read(self):
        """Every ``get_page_source`` inside the block, on this thread, returns the block's first read.

        A text lookup resolves the name, its view XPath and that XPath's match, each of which used to fetch the
        page source again; one read keeps them on the same screen and saves the driver round trips. Blocks nest;
        the read is dropped when the outermost one ends, so a poll that enters the block again reads afresh.
        """
        depth = getattr(self._held, "depth", 0)
        self._held.depth = depth + 1
        try:
            yield
        finally:
            self._held.depth = depth
            if depth == 0:
                self._held.read = None

    def _state(self) -> threading.local:
        local = self.__dict__.get("_thread_state")
        if local is None:
            local = self.__dict__.setdefault("_thread_state", threading.local())
        return local

    def _latest_pair(self) -> tuple[Any, Any]:
        return self.__dict__.get("_latest_snapshot", (None, None))

    def _publish_parsed(self, tree, root) -> None:
        state = self._state()
        state.tree = tree
        state.root = root
        self.__dict__["_latest_snapshot"] = (tree, root)

    @property
    def tree(self):
        value = getattr(self._state(), "tree", _UNSET)
        return self._latest_pair()[0] if value is _UNSET else value

    @tree.setter
    def tree(self, value) -> None:
        self._state().tree = value
        _, root = self._latest_pair()
        self.__dict__["_latest_snapshot"] = (value, root)

    @property
    def root(self):
        value = getattr(self._state(), "root", _UNSET)
        return self._latest_pair()[1] if value is _UNSET else value

    @root.setter
    def root(self, value) -> None:
        self._state().root = value
        tree, _ = self._latest_pair()
        self.__dict__["_latest_snapshot"] = (tree, value)

    @property
    def prev_hash(self):
        value = getattr(self._state(), "prev_hash", _UNSET)
        return None if value is _UNSET else value

    @prev_hash.setter
    def prev_hash(self, value) -> None:
        self._state().prev_hash = value

    def get_page_source(self):
        """
        Fetch the current UI tree (page source) from the Appium driver.
        """
        page_source, time_stamp, _ = self.read()
        return page_source, time_stamp

    def read(self):
        """``(page_source, time_stamp, tree)`` from one read, kept together whatever another thread reads meanwhile."""
        held = getattr(self._held, "read", None)
        if held is not None:
            page_source, time_stamp, tree = held
        else:
            time_stamp = utils.get_timestamp()
            tree, page_source = self._parsed(self.driver.page_source())
            if getattr(self._held, "depth", 0):
                self._held.read = (page_source, time_stamp, tree)
            internal_logger.debug(f"Page source fetched at: {time_stamp}")
        self._publish_parsed(tree, tree.getroot())
        return page_source, time_stamp, tree

    def _parsed(self, page_source: str) -> Tuple[Any, str]:
        """The tree and the text of a page source as every Appium source reads it: a web page as HTML, a password field masked."""
        tree, page_source = masked_appium_source(self.driver, page_source)
        if tree is None:
            raise OpticsError(Code.E0403, message="The page source is empty.")
        return tree, page_source

    # fetching page source and handling UI tree
    def get_distinct_page_source(self):
        """
        Fetch the current UI tree (page source) from the Appium driver continuously.
        Update instance's root and tree attributes when there's a change in page UI.
        """
        time_stamp = utils.get_timestamp()
        page_source = self.driver.page_source()
        new_hash = utils.compute_hash(page_source)

        if self.prev_hash == new_hash:
            internal_logger.debug(
                "\nPage source unchanged. Skipping further processing.\n"
            )
            return None, time_stamp

        self.prev_hash = new_hash
        tree, page_source = self._parsed(page_source)
        self._publish_parsed(tree, tree.getroot())
        internal_logger.debug(f"Page source fetched at: {time_stamp}")
        return page_source, time_stamp

    def find_xpath_from_text(self, text):
        """
        Find the XPath of an element based on the text content.

        Args:
            text (str): The text content to search for in the UI tree.

        Returns:
            str: The XPath of the element containing the
            text content, or None if not found.
        """
        locators = self.get_locator_and_strategy(text)
        if locators:
            strategy = locators["strategy"]
            locator = locators["locator"]
            xpath = self.get_view_locator(strategy=strategy, locator=locator)
            return xpath
        return None

    def _xpath_match_steps(self, xpath: str, strict: bool) -> list[tuple[str, Callable[[str], str | None]]]:
        steps = [("exact", self.find_exact)]
        if _is_exact_only_xpath(xpath):
            return steps
        steps.append(("relative", self.find_relative))
        if not strict:
            steps.extend([("partial", self.find_partial), ("attribute", self.find_attribute_match)])
        return steps

    @staticmethod
    def _try_xpath_match(name: str, matcher: Callable[[str], str | None], xpath: str) -> str | None:
        try:
            found = matcher(xpath)
            if found:
                internal_logger.debug(f"Xpath found using {name} match")
                return found
        except Exception as e:
            internal_logger.debug(f"Error in {name} match for XPath '{xpath}': {e}")
        return None

    def find_xpath(self, xpath, strict: bool = False):
        """
        Process the given XPath and return the exact path from the UI tree after applying various matching strategies.
        """
        internal_logger.debug(f"Finding Xpath {xpath}...")
        _, time_stamp = (
            self.get_page_source()
        )  # Fetch UI tree when processing the XPath
        try:
            for name, matcher in self._xpath_match_steps(xpath, strict):
                found_xpath = self._try_xpath_match(name, matcher, xpath)
                if found_xpath:
                    return found_xpath, time_stamp
            internal_logger.debug(
                f"No match found for XPath '{xpath}' after applying all strategies."
            )
            return None, None
        except Exception as e:
            internal_logger.debug(
                f"Unexpected error in find_xpath for XPath '{xpath}': {str(e)}"
            )
            return None, None

    def find_exact(self, xpath):
        """Attempts an exact match for the given XPath."""
        try:
            elements = self.root.xpath(xpath)
            if elements:
                internal_logger.debug(f"Exact XPath: {xpath}")
                return xpath
        except Exception as e:
            internal_logger.debug(f"Exact match error: {e}")
        return None

    def find_relative(self, xpath):
        """Attempts to match a simplified, relative XPath."""
        relative_xpath = self.make_relative(xpath)
        internal_logger.debug(f"Relative XPath: {relative_xpath}")
        try:
            elements = self.root.xpath(relative_xpath)
            if elements:
                internal_logger.debug(
                    f"Relative match found, element type: {type(elements[0])}"
                )
                # Use ElementTree.getpath()
                return self.simplify_xpath(elements[0])
        except Exception as e:
            internal_logger.debug(f"Relative match error: {e}")
        return None

    def make_relative(self, xpath):
        """
        Simplifies the XPath by removing intermediate elements,
        supports both Android and iOS, and avoids redundant `//`.
        """
        parts = xpath.split("/")
        simplified = []

        for part in parts:
            # Skip empty parts (caused by leading or redundant slashes)
            if not part:
                continue

            # Add `//` only if the part starts with specific prefixes and doesn't already have `//`
            if part.startswith(("android.widget", "XCUIElementType")):
                if simplified and simplified[-1].startswith("//"):
                    simplified.append(part)
                else:
                    simplified.append("//" + part)
            else:
                simplified.append(part)

        # Join the parts back into a single simplified XPath
        return "/".join(simplified)

    def make_partial_match(self, xpath):
        """
        Converts the XPath for partial matching using `contains()` for specified attributes,
        while ignoring common stop words.
        """
        # List of attributes to support for partial matching
        attributes = ["content-desc", "resource-id", "name", "value", "label", "text"]

        # List of common stop words to ignore
        stop_words = {"a", "an", "the", "for", "in", "on", "with", "of", "and", "or"}

        # Loop through each supported attribute and process it
        for attribute in attributes:
            attr_placeholder = f"@{attribute}="
            if attr_placeholder in xpath:
                # Extract the attribute value
                attr_value = self.extract_attribute(xpath, attribute)
                if attr_value:
                    # Split the attribute value into terms
                    terms = attr_value.split()
                    # Filter out stop words
                    filtered_terms = [
                        term for term in terms if term.lower() not in stop_words
                    ]
                    if filtered_terms:
                        # Construct conditions using `contains()` for each filtered term
                        conditions = " or ".join(
                            [
                                f"contains(@{attribute}, {utils.xpath_literal(term)})"
                                for term in filtered_terms
                            ]
                        )
                        # Replace the exact match in the XPath with the partial match conditions
                        for quote in "\"'":
                            xpath = xpath.replace(f"@{attribute}={quote}{attr_value}{quote}", f"({conditions})")

        return xpath

    def find_partial(self, xpath):
        """Attempts partial matching using `contains()` in XPath."""
        partial_xpath = self.make_partial_match(xpath)
        internal_logger.debug(f"Partial XPath: {partial_xpath}")
        try:
            elements = self.root.xpath(partial_xpath)
            if elements:
                internal_logger.debug(
                    f"Partial match found, element type: {type(elements[0])}"
                )
                # Use ElementTree.getpath()
                return self.simplify_xpath(elements[0])
        except Exception as e:
            internal_logger.debug(f"Partial match error: {e}")
        return None

    def fuzzy_match_prefix(self, prefix1, prefix2):
        """Performs a fuzzy comparison of two prefixes."""
        return fuzz.ratio(prefix1, prefix2) >= 80

    def find_attribute_match(self, xpath):
        """Attempts matching by focusing on resource-id (fuzzy for prefix, exact or fuzzy for suffix)."""
        input_attributes = {
            attr: value
            for attr in ("resource-id", "content-desc", "text", "value", "name", "label")
            if (value := self.extract_attribute(xpath, attr))
        }
        if not input_attributes:
            return None

        best_match = None
        best_fuzzy_score = 0

        if not hasattr(self, "root") or self.root is None:
            internal_logger.error("Root element is not initialized.")
            return None

        for element in self.root.findall(".//*"):
            if element is None:
                continue
            score = self._element_match(element, input_attributes)
            if score is True:
                return self.simplify_xpath(element)
            if score > best_fuzzy_score:
                best_fuzzy_score = score
                best_match = element

        if best_fuzzy_score >= 70:
            internal_logger.debug(
                f"Fuzzy match found with score {best_fuzzy_score}, element: {best_match}"
            )
            return self.simplify_xpath(best_match)

        internal_logger.debug("No match found using attribute matching.")
        return None

    def _element_match(self, element, input_attributes):
        """True when one attribute matches, else the best suffix score among the attributes."""
        best = 0
        for attr, input_value in input_attributes.items():
            elem_value = element.get(attr)
            if not elem_value:
                continue
            match = self._attribute_match(attr, input_value, elem_value)
            if match is True:
                return True
            if match is not None and match > best:
                best = match
        return best

    def _attribute_match(self, attr, input_value, elem_value):
        """True for a match to take at once, the suffix score when only the prefixes are close, else None."""
        if input_value == elem_value:
            internal_logger.debug(f"Exact match found for {attr}: {elem_value}")
            return True
        input_prefix, input_suffix = self.split_element(input_value)
        elem_prefix, elem_suffix = self.split_element(elem_value)
        if not self.fuzzy_match_prefix(input_prefix, elem_prefix):
            return None
        if input_suffix == elem_suffix:
            internal_logger.debug(f"Attribute match found for {attr} with exact suffix match: {elem_value}")
            return True
        return fuzz.ratio(input_suffix or "", elem_suffix or "")

    def split_element(self, element):
        """Splits an element into prefix and suffix."""
        return element.rsplit(":", 1) if ":" in element else (element, "")

    def extract_attribute(self, xpath, attribute):
        """Extracts the value of a given attribute from the XPath."""
        marker = f"@{attribute}="
        try:
            start = xpath.index(marker) + len(marker)
            quote = xpath[start]
            if quote not in "\"'":
                return None
            return xpath[start + 1:xpath.index(quote, start + 1)]
        except (ValueError, IndexError):
            return None

    def simplify_xpath(self, element):
        """An XPath for ``element`` from its class, its id and its first description or text."""
        attributes = self.extract_key_attributes(element)
        parts = [f"//{attributes['class']}"]
        parts += [f"[@{attr}={utils.xpath_literal(attributes[attr])}]" for attr in ("resource-id", "name") if attr in attributes]
        described = next((attr for attr in ("content-desc", "label", "text", "value") if attr in attributes), None)
        if described:
            parts.append(f"[contains(@{described}, {utils.xpath_literal(attributes[described])})]")
        simplified_xpath = "".join(parts)
        internal_logger.debug(f"Simplified XPath: {simplified_xpath}")
        return simplified_xpath

    def extract_key_attributes(self, element):
        """
        Extracts the key attributes from an element for both Android and iOS.

        Android attributes:
            - resource-id
            - content-desc
            - text
            - class (widget class)

        iOS attributes:
            - name
            - value
            - label
            - class (XCUIElementType)

        :param element: XML element from the UI tree.
        :return: Dictionary containing extracted attributes.
        """
        attributes = {
            "resource-id": element.attrib.get("resource-id", ""),  # Android
            "content-desc": element.attrib.get("content-desc", ""),  # Android
            "text": element.attrib.get("text", ""),  # Android
            "name": element.attrib.get("name", ""),  # iOS
            "value": element.attrib.get("value", ""),  # iOS
            "label": element.attrib.get("label", ""),  # iOS
            "class": element.tag,  # Widget class (e.g., android.widget.Button or XCUIElementTypeButton)
        }

        # Remove empty attributes for cleaner output
        attributes = {k: v for k, v in attributes.items() if v}
        return attributes

    def _find_exact_or_suffix_match(
        self, element: str, strategies: List[str], time_stamp: str
    ) -> Optional[Dict]:
        """First pass: return match dict for exact or suffix match, or None."""
        for strategy_name in strategies:
            for elem, value in strategy_values(self.tree, strategy_name):
                if not value:
                    continue
                if value == element:
                    internal_logger.debug("Exact match found.")
                    internal_logger.debug(f"Match found using '{strategy_name}' strategy: '{value}'")
                    return {
                        "strategy": strategy_name,
                        "locator": value,
                        "attributes": elem.attrib,
                        "timestamp": time_stamp,
                    }
                if _suffix_match(strategy_name, value, element):
                    internal_logger.debug("Exact suffix match found.")
                    internal_logger.debug(f"Match found using '{strategy_name}' strategy: '{value}'")
                    return {
                        "strategy": strategy_name,
                        "locator": value,
                        "attributes": elem.attrib,
                        "timestamp": time_stamp,
                    }
        return None

    def get_locator_and_strategy(self, element, strict: bool = False):
        """
        Determines the best strategy and locator for the given element identifier.

        strict=True stops after exact/suffix matching -- no fuzzy fallback.
        """
        _, time_stamp = self.get_page_source()

        strategies = ["text", "resource-id", "content-desc", "name", "value", "label", "hint", *dom_strategies(self.root)]

        exact = self._find_exact_or_suffix_match(element, strategies, time_stamp)
        if exact is not None:
            return exact

        if strict:
            internal_logger.debug(f"Strict matching enabled; no exact match found for '{element}'.")
            return None

        return self._find_best_fuzzy_candidate(element, strategies, time_stamp)

    @staticmethod
    def _fuzzy_ratio(value: str, element: str) -> int:
        try:
            return fuzz.ratio(value.lower().strip(), element.lower().strip())
        except Exception:
            return 0

    def _find_best_fuzzy_candidate(self, element, strategies, time_stamp):
        """Second pass: collect fuzzy candidates and return the best-scoring one, if any."""
        best_candidate = None
        best_score = 0
        for strategy_name in strategies:
            for elem, value in strategy_values(self.tree, strategy_name):
                if not value:
                    continue
                score = self._fuzzy_ratio(value, element)
                if score > best_score:
                    best_score = score
                    best_candidate = (strategy_name, value, elem.attrib)

        if not best_candidate or best_score < 80:
            internal_logger.debug(
                f"No matching element found in any of the locator strategies for '{element}'."
            )
            return None

        strategy_name, value, attributes = best_candidate
        internal_logger.debug(
            f"Fuzzy match selected (score={best_score}) using '{strategy_name}': '{value}'"
        )
        return {
            "strategy": strategy_name,
            "locator": value,
            "attributes": attributes,
            "timestamp": time_stamp,
        }

    def get_view_locator(self, strategy, locator):
        """The full XPath of the first element whose ``strategy`` attribute equals ``locator``, as Appium accepts it."""
        try:
            self.get_page_source()
            if strategy == "xpath":
                return locator
            if strategy not in (*_LOCATOR_ATTRIBUTES, *dom_strategies(self.root)):
                internal_logger.debug(f"Unsupported strategy: {strategy}")
                return None
            elements = self._nodes_with(strategy, locator)
            if not elements:
                internal_logger.debug(f"No element found for '{locator}' in the UI tree.")
                return None
            if self._on_dom():
                return self.tree.getpath(elements[0])
            final_xpath, _ = self.find_xpath(_element_xpath(elements[0]))
            return final_xpath
        except Exception as e:
            internal_logger.debug(f"Error getting view locator from tree: {e}")
            return None

    def get_locator_and_strategy_using_index(
        self, element, index, strategy=None, strict: bool = False
    ) -> dict:
        """
        Perform a linear search across all strategies (resource-id, text, content-desc, etc.) in the UI tree,
        match against the input, and index the found matches.

        Args:
            element (str): The element identifier to search for.
            index (int): zero indexing
            strategy (str): supported attributes in string, 'resource-id', 'text', 'content-desc', 'name', 'value', 'label', 'hint'
            strict (bool): if True, only exact/suffix matches are considered -- no partial/fuzzy fallback.

        Returns:
            list: A list of dictionaries, each containing the strategy, value, and index of the match.
        """
        self.get_page_source()
        tree = self.tree

        # Collect all elements in positional order
        all_strategies = [
            "resource-id",
            "text",
            "content-desc",
            "name",
            "value",
            "label",
            "hint",
            *dom_strategies(self.root),
        ]  # Supported attributes
        all_elements = []

        strategies = [strategy] if strategy else all_strategies

        # If a specific strategy is provided, ensure it's valid
        if strategy and strategy not in strategies:
            raise ValueError(
                f"Invalid strategy '{strategy}'. Supported strategies: {strategies}"
            )

        for strategy in strategies:
            for elem, attr_value in strategy_values(tree, strategy):
                bounds = elem.attrib.get("bounds", "")  # Parse bounds if available
                position = self.parse_bounds(bounds)
                all_elements.append(
                    {"strategy": strategy, "value": attr_value, "position": position, "node": elem}
                )

        matches = self._index_matches(tree, all_elements, element, strict)

        # Log matches
        internal_logger.debug(
            f"Found {len(matches)} matches for '{element}': {matches}"
        )

        if not matches:
            raise ElementNotFound(element)
        if index >= len(matches):
            raise OpticsError(Code.E0201, message=f"'{element}' matched {len(matches)} element(s); index {index} is out of range.")

        desired_match = matches[index]
        internal_logger.debug(
            f"Found the matches for {element} and returning {index} index match: {desired_match} "
        )

        strategy = desired_match["strategy"]
        locator = desired_match["value"]
        same_value = [tree.getpath(n) for n in self._nodes_with(strategy, locator)]
        node_path = tree.getpath(desired_match["node"])
        occurrence = same_value.index(node_path) + 1 if node_path in same_value else 1

        internal_logger.debug(f"Returning strategy: {strategy}, locator: {locator}")
        return {"strategy": strategy, "locator": locator, "count": len(matches), "occurrence": occurrence}

    @staticmethod
    def _index_matches(tree, all_elements: list, element: str, strict: bool) -> list:
        """Exact (or ``pkg/name`` suffix) matches, else fuzzy ones, one per node."""
        exact_matches = []
        fuzzy_matches = []
        for idx, elem in enumerate(all_elements):
            val = elem.get("value", "")
            match = {
                "index": idx,
                "strategy": elem["strategy"],
                "value": val,
                "position": elem["position"],
                "node": elem["node"],
            }
            if val == element or _suffix_match(elem["strategy"], val, element):
                exact_matches.append(match)
            elif not strict and utils.compare_text(val, element):
                fuzzy_matches.append(match)
        # A node matched through two attributes (text and content-desc) is one element.
        unique: dict = {}
        for match in exact_matches or fuzzy_matches:
            unique.setdefault(tree.getpath(match["node"]), match)
        return list(unique.values())

    def parse_bounds(self, bounds):
        """
        Parse the 'bounds' attribute to extract position information.
        Args:
            bounds (str): Bounds string in the format "[x1,y1][x2,y2]".
        Returns:
            dict: A dictionary with coordinates {x1, y1, x2, y2}.
        """
        try:
            numbers = re.findall(r"-?\d+", bounds)  # A TV node partly off screen has a negative edge
            if len(numbers) == 4:
                x1, y1, x2, y2 = map(int, numbers)
                return {"x1": x1, "y1": y1, "x2": x2, "y2": y2}
            else:
                raise ValueError(f"Unexpected bounds format: {bounds}")
        except Exception as e:
            internal_logger.debug(f"Error parsing bounds: {bounds} - {e}")
            return {"x1": 0, "y1": 0, "x2": 0, "y2": 0}

    def get_bounding_box_for_text(self, attributes):
        """
        Extract the bounding box for a text element using its attributes.

        Args:
            attributes (dict): The attributes of the element containing 'bounds'.

        Returns:
            tuple: Bounding box coordinates in the form of (top_left, bottom_right).
        """
        if attributes and "bounds" in attributes:
            # Parse the bounds attribute to get coordinates
            bounds = attributes["bounds"]
            bounds = bounds.strip("[]").split("][")
            top_left = tuple(map(int, bounds[0].split(",")))
            bottom_right = tuple(map(int, bounds[1].split(",")))

            internal_logger.debug(f"Bounding box extracted: {top_left}, {bottom_right}")
            return (top_left, bottom_right)
        else:
            internal_logger.debug(f"Bounds not available in attributes: {attributes}")

    def get_bounding_box_for_xpath(self, xpath):
        # refresh page source tree and root
        self.get_page_source()
        if not xpath:
            internal_logger.debug("Invalid Xpath, bounding box cannot be fetched.")
            return None

        # Get the element attributes based on the xpath
        attributes = self.get_element_attributes_by_xpath(xpath)
        internal_logger.debug(attributes)

        try:
            if attributes:
                # Check if bounds key exists
                if "bounds" in attributes:
                    # Parse the bounds attribute to get coordinates
                    bounds = attributes["bounds"]
                    bounds = bounds.strip("[]").split("][")
                    top_left = tuple(map(int, bounds[0].split(",")))
                    bottom_right = tuple(map(int, bounds[1].split(",")))

                    internal_logger.debug(
                        f"Bounding box for element with xpath '{xpath}': {top_left}, {bottom_right}"
                    )
                    return (top_left, bottom_right)

                # If bounds key is not available, calculate using x, y, width, and height
                elif all(k in attributes for k in ["x", "y", "width", "height"]):
                    x = int(attributes["x"])
                    y = int(attributes["y"])
                    width = int(attributes["width"])
                    height = int(attributes["height"])

                    top_left = (x, y)
                    bottom_right = (x + width, y + height)

                    internal_logger.debug(
                        f"Bounding box calculated for element with xpath '{xpath}': {top_left}, {bottom_right}"
                    )
                    return (top_left, bottom_right)

                else:
                    internal_logger.debug(
                        f"Required attributes (x, y, width, height) not found in element attributes: {attributes}"
                    )
                    return None  # Graceful exit if required keys are missing
            else:
                internal_logger.debug(
                    f"Element with xpath '{xpath}' not found or attributes unavailable."
                )
                return None  # Graceful exit if attributes are missing

        except Exception as e:
            internal_logger.debug(
                f"Error calculating bounding box for xpath '{xpath}': {str(e)}"
            )
            return None  # Graceful exit on unexpected errors

    def get_element_attributes_by_xpath(self, xpath):
        """
        Find an element by its XPath in the Appium UI tree and retrieve its attributes.

        Args:
            xpath (str): The XPath to search for in the page source.

        Returns:
            dict: Dictionary containing the element's attributes, or None if not found.
        """

        tree = self.tree

        # Find the element using the provided XPath
        try:
            elements = tree.xpath(xpath)
            if elements:
                # If an element is found, return its attributes as a dictionary
                return dict(elements[0].attrib)
            else:
                internal_logger.debug(f"No element found with XPath: {xpath}")
                return None
        except etree.XPathSyntaxError as e:
            internal_logger.debug(f"Invalid XPath syntax: {xpath} - Error: {str(e)}")

    # Compact interactive-element extraction (get_interactive_elements(compact=True)).
    @staticmethod
    def _class_of(node: etree.Element) -> str:
        # A TV node's class attribute is CSS, not a widget class.
        if _is_dom_node(node):
            return node.tag
        return node.attrib.get("class") or node.tag or ""

    @staticmethod
    def _dom_actions(node: etree.Element) -> List[str]:
        """Interactions a TV page node affords, read from its tag, type and role."""
        role = node.get("role", "")
        input_type = node.get("type", "text").lower() if node.tag == "input" else ""
        if input_type in DOM_TOGGLE_INPUT_TYPES or role in DOM_TOGGLE_ROLES:
            return ["toggle"]
        typed = node.tag == "input" and input_type not in DOM_TAP_INPUT_TYPES and input_type != "hidden"
        if typed or node.tag == "textarea" or node.get("contenteditable") in DOM_EDITABLE_VALUES:
            return ["input"]
        # A TV app's tiles are divs a remote focuses, which carry a tabindex.
        if node.tag in DOM_TAP_TAGS or input_type in DOM_TAP_INPUT_TYPES or role in DOM_TAP_ROLES or "tabindex" in node.attrib:
            return ["tap"]
        return []

    def _element_actions(self, node: etree.Element) -> List[str]:
        """Interactions a node affords: tap/long/toggle/input/scroll (empty => none)."""
        if _is_dom_node(node):
            return self._dom_actions(node)
        attrs, cls = node.attrib, self._class_of(node)
        actions: List[str] = []
        if attrs.get("clickable") == "true" or any(f in cls for f in TAP_CLASS_FRAGMENTS):
            actions.append("tap")
        if attrs.get("long-clickable") == "true":
            actions.append("long")
        if attrs.get("checkable") == "true" or any(f in cls for f in TOGGLE_CLASS_FRAGMENTS):
            actions.append("toggle")
        if self._is_input(node):
            actions.append("input")
        if attrs.get("scrollable") == "true" or any(f in cls for f in SCROLL_CLASS_FRAGMENTS):
            actions.append("scroll")
        return actions

    def _is_actionable(self, node: etree.Element) -> bool:
        attrs = node.attrib
        if attrs.get("enabled") == "false" or attrs.get("visible") == "false":
            return False
        return bool(self._extract_bounds(node)) and bool(self._element_actions(node))

    @classmethod
    def _own_label(cls, node: etree.Element, described: bool = True) -> str:
        # label before name on iOS, where `label` is the human text and `name` an accessibility id; on a desktop
        # `label` is the description ("Double tap to open chat"), so `name` comes first.
        # A desktop field shows its value; its name ("Text Editor") is the caption the row keeps as its hint.
        if _is_dom_node(node):
            return cls._dom_words(node)[0]
        if _is_desktop_node(node):
            names: tuple[str, ...] = ("name", "label") if described else ("name",)
        else:
            names = ("label", "name")
        keys = ("value", "text", "content-desc", *names, "hint") if node.attrib.get("editable") == "true" else (
            "text", "content-desc", *names, "value", "hint")
        for key in keys:
            val = (node.attrib.get(key) or "").strip()
            if val:
                return val
        return ""

    def _folded_label(self, node: etree.Element) -> str:
        # Own label, else descendant text; stops at nested actionable subtrees so a row
        # keeps its own label and does not swallow a control it contains.
        # A desktop description ("Perform press to open note") names a row only when it has no text of its own.
        own = self._own_label(node, described=False)
        if own:
            return own[:COMPACT_LABEL_MAX_CHARS]
        parts: List[str] = []

        def walk(current: etree.Element, is_root: bool) -> None:
            if not is_root and self._is_actionable(current):
                return
            text = self._own_label(current, described=False)
            if text:
                parts.append(text)
            for child in current:
                walk(child, False)

        walk(node, True)
        return (" ".join(dict.fromkeys(parts)) or self._own_label(node))[:COMPACT_LABEL_MAX_CHARS]

    def _folds_text(self, node: etree.Element) -> bool:
        # A button's child texts are its name, so they fold into its label. A scroll container holds many items, and a
        # desktop window is clickable but holds the whole app, so folding there would hide every text on the screen.
        return node.tag not in DESKTOP_CONTAINER_TAGS and self._is_actionable(node) and self._element_actions(node) != ["scroll"]

    def _has_folding_ancestor(self, node: etree.Element) -> bool:
        parent = node.getparent()
        while parent is not None:
            if self._folds_text(parent):
                return True
            parent = parent.getparent()
        return False

    def _compact_entry(self, node: etree.Element, label: str, actions: List[str], bounds: Dict) -> Dict:
        extra = {"class": self._class_of(node)}
        rid = node.attrib.get("resource-id")
        if rid and not _obfuscated_id(rid):
            extra["resource-id"] = rid
        elif node.attrib.get("id"):
            extra["id"] = node.attrib["id"]
        if self._is_password(node):
            extra["password"] = True
        if "input" in actions:
            hint = next((v for a in FIELD_NAME_ATTRS if (v := (node.attrib.get(a) or "").strip())), "")
            if hint:
                extra["hint"] = hint
        area = self._area_of(node)
        if area:
            extra["area"] = area
        entry = {"text": label, "bounds": bounds, "act": actions, "extra": extra}
        ticked = self._ticked(node)
        # A menu item says only when it is ticked: most are not tickable, and each would read as unchecked.
        if "toggle" in actions and (ticked == "true" or (ticked == "false" and "menu" not in extra["class"].lower())):
            entry["checked"] = ticked == "true"
        return entry

    @staticmethod
    def _ticked(node: etree.Element) -> Optional[str]:
        """Android says checked="true"; an iOS switch holds 1 or 0 in its value; a TV page's value is what a form submits."""
        if _is_dom_node(node):
            return node.get("checked") or node.get("aria-checked")
        return node.attrib.get("checked") or {"1": "true", "0": "false"}.get(node.attrib.get("value") or "")

    @staticmethod
    def _is_password(node: etree.Element) -> bool:
        if _is_dom_node(node):
            return node.get("type", "").lower() == "password"
        return node.attrib.get("password") == "true"

    def _area_of(self, node: etree.Element) -> str:
        """The name of the nearest named group around ``node``, which tells rows with the same label apart."""
        for parent in node.iterancestors():
            if parent.tag in AREA_STOP_TAGS:
                return ""
            # A web group names itself in its description (aria-label); a control's description says how to use it.
            name = "" if self._is_actionable(parent) else self._own_label(parent)
            if name:
                return name[:AREA_MAX_CHARS]
        return ""

    def _has_actionable_descendant(self, node: etree.Element) -> bool:
        return any(c is not node and self._is_actionable(c) for c in node.iter())

    def _inside_switch(self, node: etree.Element) -> bool:
        """Whether a node is a part of a switch row; an iOS switch row holds its label and the switch itself."""
        return any("Switch" in self._class_of(parent) and self._is_actionable(parent) for parent in node.iterancestors())

    def _compact_entry_for(self, node: etree.Element) -> Optional[Dict]:
        # One compact entry for a node, or None to drop it.
        bounds = self._extract_bounds(node)
        if not bounds or node.attrib.get("visible") == "false" or self._inside_switch(node):
            return None
        actions = self._element_actions(node) if node.attrib.get("enabled") != "false" else []
        if actions == ["scroll"]:
            return self._compact_entry(node, self._own_label(node), actions, bounds)
        if actions:
            label = self._folded_label(node)
            # An empty-labelled wrapper around another actionable element (an iOS Cell
            # around its Button) is noise; the inner element carries the label.
            if label or not self._has_actionable_descendant(node):
                return self._compact_entry(node, label, actions, bounds)
            return None
        label = self._own_label(node)
        if label and len(node) == 0 and not self._has_folding_ancestor(node):
            return self._compact_entry(node, label, [], bounds)
        return None

    def _extract_compact_interactives(self, root: etree.Element) -> list[dict]:
        # Actionable elements (folded labels) + standalone visible text; drops the rest.
        index = XPathUniquenessIndex(root)
        entries = []
        for node in root.iter():
            entry = self._compact_entry_for(node)
            if entry is not None:
                loc = self.get_xpath(node, index)
                entry["loc"] = loc
                locators = self._value_free_locators(node, index, loc)
                if locators:
                    entry["locators"] = locators
                entries.append(entry)
        return entries

    def get_interactive_elements(
        self, filter_config: Optional[List[str]] = None, compact: bool = False
    ) -> List[Dict]:
        """
        Cross-platform element extraction supporting both Android and iOS.

        Args:
            filter_config: Optional list of filter types. Valid values:
                - "all": Show all elements (default when None or empty)
                - "interactive": Only interactive elements
                - "buttons": Only button elements
                - "inputs": Only input/text field elements
                - "images": Only image elements
                - "text": Only text elements
                Can be combined: ["buttons", "inputs"]
            compact: When True, ignore filter_config and return only actionable elements
                (with descendant labels folded in) plus standalone visible text (act: []).
        """
        page_source, _ = self.get_page_source()
        root = self._parsed(page_source)[0].getroot()
        if compact:
            return self._extract_compact_interactives(root)
        elements = root.xpath(".//*")
        # One index for the whole tree: every node's XPath is derived from the same
        # document, so the uniqueness probes are shared rather than rescanned per node.
        index = XPathUniquenessIndex(root)
        results = []

        for node in elements:
            bounds = self._extract_bounds(node)
            if not bounds:
                continue

            # Check if element should be included based on filter_config
            if not self._should_include_element(node, filter_config):
                continue

            text, used_key = self._dom_words(node) if _is_dom_node(node) else ("", None)
            if not text:
                text, used_key = self._extract_display_text(node.attrib)
            if not text:
                text, used_key = node.tag, None

            xpath = self.get_xpath(node, index)
            extra = self._build_extra_metadata(node.attrib, used_key, node.tag)
            row = {"text": text, "bounds": bounds, "xpath": xpath, "extra": extra}
            locators = self._value_free_locators(node, index, xpath)
            if locators:
                row["locators"] = locators
            results.append(row)

        return results

    @staticmethod
    def _dom_words(node: etree.Element) -> Tuple[str, Optional[str]]:
        """A TV page node's words, else the attribute that names it."""
        words = dom_words(node)
        if words:
            return words, None
        for attr in DOM_LABEL_ATTRIBUTES:
            value = (node.get(attr) or "").strip()
            if value:
                return value, attr
        return "", None

    def _extract_bounds(self, node: etree.Element) -> Optional[Dict[str, int]]:
        """
        Supports:
        - Android: bounds="[x1,y1][x2,y2]"
        - iOS (XCUI): x=".." y=".." width=".." height=".."
        Returns dict with x1,y1,x2,y2 or None if cannot parse.
        """
        attrs = node.attrib or {}

        # Android style
        bounds_str = attrs.get("bounds", "")
        if bounds_str:
            match = _SIGNED_BOUNDS_RE.findall(bounds_str)
            if match:
                x1, y1, x2, y2 = map(int, match[0])
                return {"x1": x1, "y1": y1, "x2": x2, "y2": y2}

        # iOS style (XCUIElementType*)
        # Attributes are strings; make sure they are digits/valid ints.
        x = attrs.get("x")
        y = attrs.get("y")
        w = attrs.get("width")
        h = attrs.get("height")

        def _to_int(v: Optional[str]) -> Optional[int]:
            if v is None:
                return None
            try:
                # iOS sometimes shows floats; cast safely
                return int(float(v))
            except ValueError:
                return None

        xi, yi, wi, hi = map(_to_int, (x, y, w, h))
        if None not in (xi, yi, wi, hi):
            # Guard against zero/negative sizes
            if wi > 0 and hi > 0:
                return {"x1": xi, "y1": yi, "x2": xi + wi, "y2": yi + hi}

        return None

    def _extract_display_text(self, attrs: dict) -> Tuple[Optional[str], Optional[str]]:
        """
        Cross-platform text picking order:
          - Android: text, content-desc, resource-id tail
          - iOS: name, label, value
          - an editable desktop field: value first, as it holds what was typed
        We'll unify and return the first non-empty.
        """
        # Normalize occasional empty strings like "" or " "
        def norm(v: Optional[str]) -> Optional[str]:
            if v is None:
                return None
            s = v.strip()
            return s if s else None

        text_candidates = [
            ("text", norm(attrs.get("text"))),                 # Android
            ("content-desc", norm(attrs.get("content-desc"))), # Android
            ("name", norm(attrs.get("name"))),                 # iOS
            ("label", norm(attrs.get("label"))),               # iOS
            ("value", norm(attrs.get("value"))),               # iOS
            (
                "resource-id",
                norm(attrs.get("resource-id", "").split("/")[-1])
                if attrs.get("resource-id") and not _obfuscated_id(attrs["resource-id"]) else None,  # Android
            ),
        ]
        if attrs.get("editable") == "true":
            text_candidates.sort(key=lambda candidate: candidate[0] != "value")
        for key, val in text_candidates:
            if val:
                return val, key
        return None, None

    def _build_extra_metadata(
        self, attrs: dict, used_key: Optional[str], tag: str
    ) -> dict:
        extra = {
            k: v
            for k, v in attrs.items()
            if k != used_key and v and (isinstance(v, str) and v.lower() != "false" or not isinstance(v, str))
        }
        # Keep a few common fields explicitly
        extra["class"] = attrs.get("class")  # Android
        extra["resource-id"] = attrs.get("resource-id")  # Android
        extra["visible"] = attrs.get("visible")  # iOS
        extra["enabled"] = attrs.get("enabled")  # both
        extra["tag"] = tag  # e.g., XCUIElementTypeButton or android.widget.Button
        return extra

    def _xpath_from_single_attr(
        self, node: etree.Element, attr_name: str, tag_for_xpath: str
    ) -> Optional[Tuple[str, Tuple[Tuple[str, str], ...]]]:
        """Return the ``//tag[@attr=value]`` probe and the conditions it encodes."""
        val = node.attrib.get(attr_name)
        if not val:
            return None
        lit = utils.xpath_literal(val)
        return f"//{tag_for_xpath}[@{attr_name}={lit}]", ((attr_name, val),)

    def _xpath_from_attr_pair(
        self, node: etree.Element, attr_pair: Tuple[str, str], tag_for_xpath: str
    ) -> Optional[Tuple[str, Tuple[Tuple[str, str], ...]]]:
        """Return the two-attribute probe and the conditions it encodes."""
        a1, a2 = attr_pair
        v1, v2 = node.attrib.get(a1), node.attrib.get(a2)
        if not v1 or not v2:
            return None
        lit1, lit2 = utils.xpath_literal(v1), utils.xpath_literal(v2)
        return f"//{tag_for_xpath}[@{a1}={lit1} and @{a2}={lit2}]", ((a1, v1), (a2, v2))

    def _xpath_try_attributes_for_unique(
        self,
        node: etree.Element,
        index: XPathUniquenessIndex,
        attrs: List[str | Tuple[str, str]],
    ) -> Tuple[Optional[str], bool]:
        tag_for_xpath = node.tag or "*"
        is_pairs = bool(attrs and isinstance(attrs[0], tuple))
        semi_unique_xpath: Optional[str] = None

        for entry in attrs:
            if is_pairs:
                probe = self._xpath_from_attr_pair(node, cast(Tuple[str, str], entry), tag_for_xpath)
            else:
                probe = self._xpath_from_single_attr(node, cast(str, entry), tag_for_xpath)
            if not probe:
                continue
            xpath, conditions = probe
            matches = index.matches(tag_for_xpath, conditions)
            if len(matches) == 1:
                return xpath, True
            if semi_unique_xpath is None and matches:
                # Position the node among its peers, as `(xpath)[n]` is 1-based.
                semi_unique_xpath = f"({xpath})[{index.position_of(matches, node) + 1}]"

        if semi_unique_xpath:
            return semi_unique_xpath, False
        return None, False

    def _xpath_try_node_name(
        self, node: etree.Element, index: XPathUniquenessIndex
    ) -> Tuple[Optional[str], bool]:
        tag = node.tag or "*"
        if len(index.matches(tag, ())) != 1:
            return None, False
        return (f"/{tag}" if node.getparent() is None else f"//{tag}"), True

    def _xpath_attribute_pairs_permutations(
        self, attributes: List[str]
    ) -> List[Tuple[str, str]]:
        return [(v1, v2) for i, v1 in enumerate(attributes) for v2 in attributes[i + 1 :]]

    def _xpath_cases(self, node: etree.Element) -> list[Any]:
        """The attribute groups to probe in order: identifiers, a name that is the element's text, pairs, the rest."""
        identifiers = _identifiers(node)
        shown_names = [a for a in NAME_ATTRIBUTES if node.attrib.get(a) and a not in identifiers]
        maybe = XPATH_INPUT_MAYBE_UNIQUE_ATTRIBUTES if "input" in self._element_actions(node) else XPATH_MAYBE_UNIQUE_ATTRIBUTES
        pairs = self._xpath_attribute_pairs_permutations([*identifiers, *shown_names, *maybe])
        return [*(attrs for attrs in (identifiers, shown_names, pairs, maybe) if attrs), []]

    def _xpath_try_cases_for_unique(
        self, node: etree.Element, index: XPathUniquenessIndex
    ) -> str | None:
        semi_unique: str | None = None
        for attrs in self._xpath_cases(node):
            if len(attrs) == 0:
                xpath, is_unique = self._xpath_try_node_name(node, index)
            else:
                xpath, is_unique = self._xpath_try_attributes_for_unique(node, index, attrs)
            if is_unique and xpath:
                return xpath
            if semi_unique is None and xpath:
                semi_unique = xpath
        return semi_unique

    def _value_free_locators(self, node: etree.Element, index: XPathUniquenessIndex, xpath: str) -> list[str]:
        """Locators that still find a phone or TV element after the text it shows changes (a speed, a price) or after
        a like element is added beside it (a list row). One that needs no sibling position goes before ``xpath``: the
        element under the nearest ancestor that names itself apart, or a path from a label beside it; for a row that
        ``xpath`` picks by place, only from within that row. A path by structure goes after ``xpath``."""
        quoted = _quotes_shown(node, xpath)
        by_place = _by_place(node, xpath)
        if not quoted and not by_place:
            return []
        shown = quoted or _shown(node)
        shape = _reading_shape(node, shown, xpath) if quoted else ""
        first, labelled = self._named_first(node, index, xpath, shown, shape, by_place)
        if first:
            return [first, xpath]
        return self._after_xpath(node, index, xpath, shown, labelled) if quoted else []

    def _named_first(
        self, node: etree.Element, index: XPathUniquenessIndex, xpath: str, shown: set[str], shape: str, by_place: bool,
    ) -> tuple[str | None, tuple[str, bool] | None]:
        """A locator to put before ``xpath``, if any, and the label path found on the way."""
        own = _unplaced_step(xpath, by_place, shape)
        if scoped := self._scoped_xpath(node, index, _owns(node, own), shown, steady=by_place, own=own):
            return scoped, None
        last_step = own[own.find("["):] if own and "[" in own else shape
        labelled = _label_xpath(node, index, shown, last_step, steady=by_place, own=own)
        if labelled and not labelled[1] and (by_place or shape):
            return labelled[0], labelled
        return None, labelled

    def _after_xpath(
        self, node: etree.Element, index: XPathUniquenessIndex, xpath: str, shown: set[str],
        labelled: tuple[str, bool] | None,
    ) -> list[str]:
        fallback = (labelled[0] if labelled else None) or self._positional_xpath(node, index, shown)
        return [xpath, fallback] if fallback else []

    def _scoped_xpath(
        self, node: etree.Element, index: XPathUniquenessIndex, owns: list[str], shown: set[str], *, steady: bool,
        own: str | None,
    ) -> str | None:
        """One of ``owns`` under the nearest ancestor that names itself apart; with ``steady``, an ancestor inside
        the row ``node`` belongs to."""
        for step in owns:
            for ancestor in _ancestors_within(node, index, steady, own=own):
                anchor = self._anchor(ancestor, index, shown)
                if anchor and _finds_only(node, f"{anchor}//{step}"):
                    return f"{anchor}//{step}"
        return None

    def _positional_xpath(self, node: etree.Element, index: XPathUniquenessIndex, shown: set[str]) -> str | None:
        steps = ""
        for child, ancestor in zip((node, *node.iterancestors()), node.iterancestors()):
            steps = _indexed_step(child, index) + steps
            anchor = self._anchor(ancestor, index, shown, allow_tag=True)
            if anchor and _finds_only(node, anchor + steps):
                return anchor + steps
        return None

    def _anchor(
        self, node: etree.Element, index: XPathUniquenessIndex, shown: set[str], *, allow_tag: bool = False,
    ) -> str | None:
        """A unique XPath for ``node`` from one of its attributes (none holding any of ``shown``), or its unique tag
        when ``allow_tag`` is true."""
        tag = node.tag or "*"
        for attr in dict.fromkeys((*_identifiers(node), *NAME_ATTRIBUTES, *SHOWN_ATTRIBUTES)):
            probe = self._xpath_from_single_attr(node, attr, tag)
            if not probe:
                continue
            xpath, conditions = probe
            (_, value), = conditions
            if not any(text in value for text in shown) and len(index.matches(tag, conditions)) == 1:
                return xpath
        if not allow_tag:
            return None
        xpath, unique = self._xpath_try_node_name(node, index)
        return xpath if unique else None

    def _xpath_build_hierarchical(
        self, node: etree.Element, index: XPathUniquenessIndex
    ) -> str:
        if not node.tag:
            return ""
        parent = node.getparent()
        segment = _indexed_step(node, index)
        if parent is not None and hasattr(parent, "tag"):
            return f"{self.get_xpath(parent, index)}{segment}"
        return segment

    def get_xpath(
        self, node: etree.Element, index: Optional[XPathUniquenessIndex] = None
    ) -> str:
        """
        Generate an optimal XPath for a given node using attribute-based
        uniqueness checks and semi-unique indexing, falling back to a
        hierarchical path when required. Mirrors the behavior of the
        provided getOptimalXPath logic.

        ``index`` lets a caller labelling many nodes of one tree share a single
        uniqueness index; it is built for this document when omitted. Results are
        memoised on the index because the hierarchical fallback re-derives every
        ancestor's XPath on the way up.
        """
        if node is None or not hasattr(node, "tag"):
            return ""
        if index is None:
            index = XPathUniquenessIndex(node.getroottree().getroot())
        cached = index.xpath_cache.get(node)
        if cached is not None:
            return cached
        candidate = self._xpath_try_cases_for_unique(node, index)
        if not candidate:
            candidate = self._xpath_build_hierarchical(node, index) or self._build_structural_xpath(node)
        index.xpath_cache[node] = candidate
        return candidate

    def nth_view_locator(self, strategy: str, locator: str, occurrence: int) -> str:
        node = self._nodes_with(strategy, locator)[occurrence - 1]
        if self._on_dom():
            return self.tree.getpath(node)
        raw = node.attrib[strategy]
        raw_occurrence = self.tree.xpath(f"//*[@{strategy}=$value]", value=raw).index(node) + 1
        return f"(//*[@{strategy}={utils.xpath_literal(raw)}])[{raw_occurrence}]"

    def _nodes_with(self, strategy: str, locator: str) -> list:
        """The nodes ``strategy`` finds for ``locator``. A TV page's are told apart by position: the app still counts
        the nodes the snapshot leaves out (the head, an svg, a hidden menu), so an nth match or a shared name there
        can be another node."""
        target = locator.strip()
        return [node for node, value in strategy_values(self.tree, strategy) if value == target]

    def _on_dom(self) -> bool:
        return self.root is not None and self.root.tag == DOM_ROOT

    def _build_attribute_condition(self, attr: str, val: str) -> str:
        """
        Return the appropriate condition expression for the attribute match.
        - Exact match for iOS name/label (typically normalized and unique)
        - Exact match for Android resource-id when namespaced
        - Contains match for content-like attributes (Android text/desc, iOS value)
        """
        val = val.strip()
        lit = utils.xpath_literal(val)

        # Android id exact match when namespaced
        if attr == "resource-id" and "/" in val:
            return f"@{attr}={lit}"

        # iOS: be strict for 'name'/'label'
        if attr in ("name", "label"):
            return f"@{attr}={lit}"

        # Keep contains() for content-ish attributes (Android text/desc, iOS value)
        return f"contains(@{attr}, {lit})"

    def _build_structural_xpath(self, node: etree.Element) -> str:
        """
        Fallback method to build full XPath based on element structure.
        Works for both Android and iOS trees.
        - Android: stops at hierarchy root
        - iOS: walks to XCUIElementTypeApplication root
        """
        path = []
        cur = node
        while cur is not None:
            parent = cur.getparent()
            if parent is None:
                # reached document root
                path.append(cur.tag)
                break
            siblings = [sib for sib in parent if sib.tag == cur.tag]
            index = siblings.index(cur) + 1 if len(siblings) > 1 else 1
            path.append(f"{cur.tag}[{index}]")
            cur = parent
        return "/" + "/".join(reversed(path))

    def _should_include_element(self, node: etree.Element, filter_config: Optional[List[str]]) -> bool:
        """
        Determine if an element should be included based on filter_config.

        Args:
            node: The XML element node
            filter_config: Optional list of filter types

        Returns:
            True if element should be included, False otherwise
        """
        # Default behavior: show all elements when filter_config is None or empty
        if not filter_config or len(filter_config) == 0:
            return True

        # If "all" is in filter_config, show all elements
        if "all" in filter_config:
            return True

        # Check each filter type - return early if any match
        if "interactive" in filter_config and self._is_probably_interactive(node):
            return True

        if "buttons" in filter_config and self._is_button(node):
            return True

        if "inputs" in filter_config and self._is_input(node):
            return True

        if "images" in filter_config and self._is_image(node):
            return True

        if "text" in filter_config and self._is_text(node):
            return True

        return False

    @staticmethod
    def _has_tag(node: etree.Element, fragment: str, role: str) -> bool:
        """A phone class holds ``fragment`` (android.widget.Button, XCUIElementTypeButton); a desktop tag is the ``role``."""
        tag = node.tag or ""
        return fragment in tag or tag == role

    def _is_button(self, node: etree.Element) -> bool:
        return self._has_tag(node, "Button", "button")

    def _is_input(self, node: etree.Element) -> bool:
        """A field the user types into, shared by the compact list and the filters: an editable flag decides, else an input class."""
        if _is_dom_node(node):
            return "input" in self._dom_actions(node)
        editable = node.attrib.get("editable")
        if editable is not None:
            return editable == "true"
        return any(f in self._class_of(node) for f in INPUT_CLASS_FRAGMENTS)

    def _is_image(self, node: etree.Element) -> bool:
        if _is_dom_node(node):
            return node.tag == DOM_IMAGE_TAG
        return self._has_tag(node, "Image", "image")

    def _is_text(self, node: etree.Element) -> bool:
        """Check if element is a text element (non-input)."""
        tag = node.tag or ""
        # Android: TextView (non-editable)
        # iOS: XCUIElementTypeStaticText
        # Exclude inputs
        if self._is_input(node):
            return False
        if _is_dom_node(node):
            return bool(dom_words(node)) and not self._dom_actions(node)
        return "StaticText" in tag or tag == "static_text" or ("TextView" in tag and "EditText" not in tag)

    def _is_probably_interactive(self, node: etree.Element) -> bool:
        """
        Check if element is probably interactive (clickable, enabled, etc.).
        """
        if _is_dom_node(node):
            return bool(self._dom_actions(node))
        attrs = node.attrib or {}
        tag = node.tag or ""

        # Quick heuristics
        if attrs.get("clickable") == "true":
            return True
        if attrs.get("enabled") == "true" and attrs.get("visible", "true") != "false":
            if tag.startswith(("XCUIElementTypeButton", "android.widget.Button")):
                return True
            if "ImageView" in tag or "XCUIElementTypeImage" in tag:
                # Often icon buttons; your call whether to include
                return True
        return False
