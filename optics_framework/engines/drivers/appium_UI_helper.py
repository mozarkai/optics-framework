import re
from collections.abc import Callable
from functools import partial
from typing import Any, List, Dict, Tuple, Optional, cast
from lxml import etree
from rapidfuzz import fuzz
from optics_framework.common.logging_config import execution_logger, internal_logger
from optics_framework.common import utils
from optics_framework.common.error import Code, ElementNotFound, OpticsError
from optics_framework.common.text_match import close_label, holds_phrase, same_label
from optics_framework.common.xpath_index import XPathIndex
## Removed import of get_appium_driver (no longer needed)


# XPath attribute sets for get_xpath (mobile-centric with web-friendly aliases)
XPATH_UNIQUE_ATTRIBUTES = [
    "name", "content-desc", "id", "resource-id", "accessibility-id",
]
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


_QUOTED_LITERAL_RE = re.compile(r'"[^"]*"|\'[^\']*\'')


_POSITION_RE = re.compile(r"\[\s*\d|\b(?:last|position)\s*\(")


def _is_positional(xpath: str) -> bool:
    """True when the XPath picks by position, as ``(//x[@text="a"])[2]`` or ``[position()=2]``: the attribute step would drop it."""
    return bool(_POSITION_RE.search(_QUOTED_LITERAL_RE.sub('""', xpath)))


def _same_app(package: str, other: str) -> bool:
    """The same package, a build of it that adds one last part (``com.app.debug``), or one that scores 80 (``.uat``, ``.sit``)."""
    extends = package.rsplit(".", 1)[0] == other or other.rsplit(".", 1)[0] == package
    return package == other or extends or round(fuzz.ratio(package, other)) >= 80


def _same_attribute(attr: str, have: str, wanted: str) -> bool:
    """A label that reads the same once normalized, or a resource-id with the same name in the same app or a build of it."""
    if attr != "resource-id":
        return same_label(have, wanted)
    package, _, name = wanted.rpartition(":")
    have_package, _, have_name = have.rpartition(":")
    return name == have_name and _same_app(package, have_package)


def _close_attribute(attr: str, have: str, wanted: str) -> bool:
    return attr != "resource-id" and utils.close_text(have, wanted)


_NEAR_RULES: tuple[Callable[[str, str], bool], ...] = (same_label, close_label, holds_phrase)


def _press_rules(element: str, strict: bool) -> list[Callable[[str, str], bool]]:
    """The rungs a press tries in order, each given a strategy and a value: ``element`` as written (or a ``pkg/name``
    suffix), then, unless ``strict``, each of ``_NEAR_RULES``."""
    exact: list[Callable[[str, str], bool]] = [lambda strategy, value: value == element or _suffix_match(strategy, value, element)]
    return exact if strict else exact + [lambda _, value, rule=rule: rule(value, element) for rule in _NEAR_RULES]


def _warn_replaced(element: str, locator: str) -> None:
    execution_logger.warning(f"'{element}' is not on the screen as written; using '{locator}'.")


def _holds(attr: str, have: str, wanted: str) -> bool:
    """A resource-id holds ``wanted`` anywhere, as ``btn_login`` in ``btn_login2``; a label holds a phrase of its words."""
    return wanted in have if attr == "resource-id" else holds_phrase(have, wanted, ignore_case=False)


_OPTICS_NS = "urn:optics"


class XPathUniquenessIndex(XPathIndex):
    """The shared XPath index over the attributes ``get_xpath`` probes."""

    __slots__ = ()

    def __init__(self, root: Any):
        super().__init__(root, XPATH_INDEXED_ATTRIBUTES)


_LOCATOR_ATTRIBUTES = ("resource-id", "text", "content-desc", "name", "value", "label")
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


class UIHelper:
    def __init__(self, appium_driver):
        """
        Initialize UIHelper with Appium object (not just WebDriver).
        """
        self.driver = appium_driver
        self.tree = None
        self.root = None
        self.prev_hash = None

    def get_page_source(self):
        """
        Fetch the current UI tree (page source) from the Appium driver.
        """
        time_stamp = utils.get_timestamp()
        page_source = self.driver.page_source()
        self.tree = etree.ElementTree(etree.fromstring(page_source.encode("utf-8")))
        self.root = self.tree.getroot()
        internal_logger.debug(f"Page source fetched at: {time_stamp}")
        return page_source, time_stamp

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
        self.tree = etree.ElementTree(etree.fromstring(page_source.encode("utf-8")))
        self.root = self.tree.getroot()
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
        steps = [("exact", self.find_exact), ("relative", self.find_relative)]
        if strict:
            return steps
        loosened = (("normalized", _same_attribute), ("typo", _close_attribute), ("partial", _holds))
        steps += [(name, partial(self._find_loosened, test=test)) for name, test in loosened]
        if not _is_positional(xpath):
            steps.append(("attribute", self.find_attribute_match))
        return steps

    @staticmethod
    def _try_xpath_match(name: str, matcher: Callable[[str], str | None], xpath: str) -> str | None:
        try:
            found = matcher(xpath)
        except Exception as e:
            internal_logger.debug(f"Error in {name} match for XPath '{xpath}': {e}")
            return None
        if found and name != "exact":
            execution_logger.warning(f"XPath '{xpath}' is not on the screen as written; using '{found}' ({name} match).")
        return found or None

    def find_xpath(self, xpath, strict: bool = False):
        internal_logger.debug(f"Finding Xpath {xpath}...")
        _, time_stamp = (
            self.get_page_source()
        )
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

    def _find_loosened(self, xpath: str, test: Callable[[str, str, str], bool]) -> str | None:
        """The XPath with each ``@attr="value"`` it names loosened to ``test(attr, have, value)``. The test runs inside the
        XPath, so ``or`` and a position such as ``[2]`` keep their meaning."""
        loose = xpath
        for attribute in ("content-desc", "resource-id", "name", "value", "label", "text"):
            value = self.extract_attribute(xpath, attribute)
            if not value:
                continue
            for quote in "\"'":
                loose = loose.replace(f"@{attribute}={quote}{value}{quote}", f"o:test(@{attribute}, {quote}{value}{quote}, '{attribute}')")
        if loose == xpath:
            return None
        found = self.root.xpath(loose, namespaces={"o": _OPTICS_NS}, extensions={
            (_OPTICS_NS, "test"): lambda _, values, wanted, attr: any(test(attr, str(have), wanted) for have in values)
        })
        element = next((node for node in found if isinstance(node, etree._Element)), None)
        return None if element is None else self.simplify_xpath(element)

    def find_attribute_match(self, xpath):
        """The first element with an attribute of the XPath that reads the same, a resource-id in another build of the app
        included, else the first with typos."""
        wanted = {
            attr: value
            for attr in ("resource-id", "content-desc", "text", "value", "name", "label")
            if (value := self.extract_attribute(xpath, attr))
        }
        if not wanted or self.root is None:
            return None
        for test in (_same_attribute, _close_attribute):
            for element in self.root.findall(".//*"):
                if any((have := element.get(attr)) and test(attr, have, value) for attr, value in wanted.items()):
                    return self.simplify_xpath(element)
        return None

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
        """An XPath for ``element`` from its class, its id and its first description or text, with its place among the
        elements that XPath finds when another comes first."""
        attributes = self.extract_key_attributes(element)
        parts = [f"//{attributes['class']}"]
        parts += [f"[@{attr}={utils.xpath_literal(attributes[attr])}]" for attr in ("resource-id", "name") if attr in attributes]
        described = next((attr for attr in ("content-desc", "label", "text", "value") if attr in attributes), None)
        if described:
            parts.append(f"[contains(@{described}, {utils.xpath_literal(attributes[described])})]")
        simplified_xpath = "".join(parts)
        found = self.root.xpath(simplified_xpath)
        if element in found[1:]:
            simplified_xpath = f"({simplified_xpath})[{found.index(element) + 1}]"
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

    def _first_match(self, strategies: List[str], time_stamp: str, matches: Callable[[str, str], bool]) -> Optional[Dict]:
        for strategy_name in strategies:
            for elem, value in strategy_values(self.tree, strategy_name):
                if value and matches(strategy_name, value):
                    return {"strategy": strategy_name, "locator": value, "attributes": elem.attrib, "timestamp": time_stamp}
        return None

    def get_locator_and_strategy(self, element, strict: bool = False):
        """The first element whose label is ``element`` as written, else, unless ``strict``, once normalized, with typos, or
        holding ``element`` as a phrase of two or more words."""
        _, time_stamp = self.get_page_source()
        strategies = ["text", "resource-id", "content-desc", "name", "value", "label", *dom_strategies(self.root)]
        for loose, rule in enumerate(_press_rules(element, strict)):
            found = self._first_match(strategies, time_stamp, rule)
            if found is not None:
                if loose:
                    _warn_replaced(element, found["locator"])
                return found
        return None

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
        """Search all (or one) strategies in positional order and return the match at 0-based ``index``.

        ``strategy`` limits the search to one attribute (default searches ``resource-id``, ``text``,
        ``content-desc``, ``name``, ``value``, ``label``, plus DOM strategies on a TV page);
        ``strict=True`` disables the loose fallback and considers only exact or suffix matches.
        """
        self.get_page_source()
        tree = self.tree

        all_strategies = [
            "resource-id",
            "text",
            "content-desc",
            "name",
            "value",
            "label",
            *dom_strategies(self.root),
        ]
        all_elements = []

        strategies = [strategy] if strategy else all_strategies

        if strategy and strategy not in strategies:
            raise ValueError(
                f"Invalid strategy '{strategy}'. Supported strategies: {strategies}"
            )

        for strategy in strategies:
            for elem, attr_value in strategy_values(tree, strategy):
                all_elements.append({"strategy": strategy, "value": attr_value, "node": elem})

        matches = self._index_matches(tree, all_elements, element, strict)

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
        if desired_match["loose"]:
            _warn_replaced(element, locator)
        internal_logger.debug(f"Returning strategy: {strategy}, locator: {locator}")
        return {"strategy": strategy, "locator": locator, "count": len(matches), "occurrence": self._occurrence(tree, desired_match)}

    def _occurrence(self, tree, match: dict) -> int:
        """Which of the nodes holding the match's value the match is, counted from 1."""
        same_value = [tree.getpath(node) for node in self._nodes_with(match["strategy"], match["value"])]
        node_path = tree.getpath(match["node"])
        return same_value.index(node_path) + 1 if node_path in same_value else 1

    @staticmethod
    def _index_matches(tree, all_elements: list, element: str, strict: bool) -> list:
        """One match per node, from the first rung of ``_press_rules`` that matches any."""
        for loose, rule in enumerate(_press_rules(element, strict)):
            # A node matched through two attributes (text and content-desc) is one element.
            unique: dict = {}
            for elem in all_elements:
                if (value := elem.get("value") or "") and rule(elem["strategy"], value):
                    unique.setdefault(
                        tree.getpath(elem["node"]),
                        {"strategy": elem["strategy"], "value": value, "node": elem["node"], "loose": bool(loose)},
                    )
            if unique:
                return list(unique.values())
        return []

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
        keys = ("value", "text", "content-desc", *names) if node.attrib.get("editable") == "true" else (
            "text", "content-desc", *names, "value")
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

    def _extract_compact_interactives(self, root: etree.Element) -> List[Dict]:
        # Actionable elements (folded labels) + standalone visible text; drops the rest.
        index = XPathUniquenessIndex(root)
        entries = []
        for node in root.iter():
            entry = self._compact_entry_for(node)
            if entry is not None:
                entry["loc"] = self.get_xpath(node, index)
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
        root = etree.ElementTree(
            etree.fromstring(page_source.encode("utf-8"))
        ).getroot()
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

            results.append(
                {"text": text, "bounds": bounds, "xpath": xpath, "extra": extra}
            )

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

    def _xpath_try_cases_for_unique(
        self, node: etree.Element, index: XPathUniquenessIndex
    ) -> Optional[str]:
        unique = (
            [a for a in XPATH_UNIQUE_ATTRIBUTES if a != "resource-id"]
            if _obfuscated_id(node.attrib.get("resource-id") or "") else XPATH_UNIQUE_ATTRIBUTES
        )
        maybe = XPATH_INPUT_MAYBE_UNIQUE_ATTRIBUTES if "input" in self._element_actions(node) else XPATH_MAYBE_UNIQUE_ATTRIBUTES
        cases: List[Any] = [
            unique,
            self._xpath_attribute_pairs_permutations([*unique, *maybe]),
            maybe,
            [],
        ]
        semi_unique: Optional[str] = None
        for attrs in cases:
            if len(attrs) == 0:
                xpath, is_unique = self._xpath_try_node_name(node, index)
            else:
                xpath, is_unique = self._xpath_try_attributes_for_unique(node, index, attrs)
            if is_unique and xpath:
                return xpath
            if semi_unique is None and xpath:
                semi_unique = xpath
        return semi_unique

    def _xpath_build_hierarchical(
        self, node: etree.Element, index: XPathUniquenessIndex
    ) -> str:
        tag = node.tag
        if not tag:
            return ""
        parent = node.getparent()
        position = index.sibling_position(node)
        segment = f"/{tag}" if position is None else f"/{tag}[{position}]"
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
        if self._on_dom():
            return self.tree.getpath(self._nodes_with(strategy, locator)[occurrence - 1])
        return f"(//*[@{strategy}={utils.xpath_literal(locator)}])[{occurrence}]"

    def _nodes_with(self, strategy: str, locator: str) -> list:
        """The nodes ``strategy`` finds for ``locator``. A TV page's are told apart by position: the app still counts
        the nodes the snapshot leaves out (the head, an svg, a hidden menu), so an nth match or a shared name there
        can be another node."""
        if self._on_dom():
            return [node for node, value in strategy_values(self.tree, strategy) if value == locator]
        return self.tree.xpath(f"//*[@{strategy}=$value]", value=locator)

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
