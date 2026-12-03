"""A web page as the popup guard sees a screen."""

from typing import Callable, List, Optional, Sequence, Tuple, TypedDict

from lxml import etree  # type: ignore[import-untyped]

from optics_framework.common import utils
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.models import PopupDetect

TEXT_LIMIT = 200
_SHOWN = "data-optics-shown"

# page_source keeps what CSS hides, so a closed popup would still match: the copy marks what the page shows.
# The copy lives in a separate document, so the page's custom elements do not run again for it.
SNAPSHOT_JS = f"""
const visibleFlags = {utils.VISIBLE_FLAGS_JS.strip()};
const body = document.body;
if (!body) return null;
const live = [body, ...body.querySelectorAll('*')];
const copy = document.implementation.createHTMLDocument('').importNode(body, true);
const copies = [copy, ...copy.querySelectorAll('*')];
const flags = visibleFlags(live, true);
const shown = new Set(live.filter((el, i) => flags[i]));
live.forEach((el, i) => {{ if (flags[i]) copies[i].setAttribute('{_SHOWN}', ''); }});
const textOf = (root) => {{
    const parts = [];
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT);
    for (let node = walker.currentNode; node; node = walker.nextNode()) {{
        if (node.nodeType === Node.TEXT_NODE) {{
            const parent = node.parentElement;
            if (shown.has(parent) && !parent.matches('script, style, noscript, textarea')) parts.push(node.data);
        }} else if (shown.has(node)) {{
            if (node.matches('input[type="button"], input[type="submit"], input[type="reset"]')) parts.push(node.value);
            if (node.matches('img[alt]')) parts.push(node.alt);
        }}
    }}
    return parts.join(' ').replace(/\\s+/g, ' ').trim();
}};
// A wrapper has no area of its own when all it holds is positioned, so what it holds counts too.
const onScreen = (el) => shown.has(el) || [...el.querySelectorAll('*')].some((child) => shown.has(child));
const dialog = live.filter((el) => el.matches('dialog[open], [role="dialog"], [role="alertdialog"], [aria-modal="true"]')
    && onScreen(el)).pop();
let title = '';
if (dialog) {{
    const labels = (dialog.getAttribute('aria-labelledby') || '').split(/\\s+/)
        .map((id) => document.getElementById(id)).filter(Boolean);
    const heading = [...dialog.querySelectorAll('h1, h2, h3, h4, h5, h6')].find((el) => shown.has(el));
    title = labels.map(textOf).join(' ').trim() || dialog.getAttribute('aria-label') || (heading ? textOf(heading) : '');
}}
return {{markup: copy.outerHTML, text: textOf(body), dialog: dialog ? textOf(dialog) : null, title: title}};
"""

# The middle of an element a press would reach: not disabled, and not under a backdrop or another layer.
# press_coordinates calls click() on what is there, which an SVG icon lacks; the locate ladder clicks that one.
CLICK_POINT_JS = """
const el = arguments[0];
if (el.disabled) return null;
const rect = el.getBoundingClientRect();
const x = Math.floor(rect.left + rect.width / 2);
const y = Math.floor(rect.top + rect.height / 2);
const hit = document.elementFromPoint(x, y);
return hit && el.contains(hit) && typeof hit.click === 'function' ? [x, y] : null;
"""


class Snapshot(TypedDict):
    markup: str
    text: str
    dialog: Optional[str]
    title: str


def _folded(text: str) -> str:
    return " ".join(text.split()).casefold()


class WebPopupScreen:
    """One read of a web page. A rule matches only what the page shows; ``resource_id`` is the HTML ``id``."""

    platform = "web"
    app_id = None
    alerts_outside_source = False

    def __init__(self, raw: str, snapshot: Snapshot, point_of: Callable[[str], Optional[Tuple[int, int]]]):
        self.raw = raw
        self.root = etree.HTML(snapshot["markup"])
        self._text = _folded(snapshot["text"])
        self._dialog = snapshot["dialog"]
        self._title = snapshot["title"]
        self._point_of = point_of
        self.missed = ""

    @property
    def readable(self) -> bool:
        return self.root is not None

    def add_alert(self, text: str, buttons: Sequence[str]) -> None:  # NOSONAR alerts_outside_source is off
        return None

    def matches(self, detect: PopupDetect) -> Optional[List[str]]:
        found: List[str] = []
        self.missed = ""
        if detect.text_contains:
            if not any(_folded(text) in self._text for text in detect.text_contains):
                self.missed = "text_contains"
                return None
            found.append("text_contains")
        if detect.resource_id:
            if not self._shows("//*[@id=$id]", id=detect.resource_id):
                self.missed = "resource_id"
                return None
            found.append("resource_id")
        if detect.xpath:
            if not self._shows(detect.xpath):
                self.missed = "xpath"
                return None
            found.append("xpath")
        return found

    def _shows(self, xpath: str, **variables: str) -> bool:
        """Whether ``xpath`` selects something on screen; one that returns a value is true as XPath reads it."""
        if self.root is None:
            return False
        try:
            result = self.root.xpath(xpath, **variables)
        except etree.XPathError as e:
            internal_logger.debug("Popup guard: xpath %r failed: %s", xpath, e)
            return False
        if not isinstance(result, list):
            return bool(result)
        return any(self._is_shown(node) for node in result)

    @staticmethod
    def _is_shown(node) -> bool:
        """A text or attribute result is shown when the element that holds it is."""
        element = node if isinstance(node, etree._Element) else getattr(node, "getparent", lambda: None)()
        return element is not None and element.get(_SHOWN) is not None

    def has_dialog(self) -> bool:
        return self._dialog is not None

    def kind(self) -> str:
        return "in_app"

    def popup_text(self) -> str:
        return (self._text if self._dialog is None else self._dialog)[:TEXT_LIMIT]

    def popup_title(self) -> str:
        return (self._title or self.popup_text())[:TEXT_LIMIT]

    def point_of(self, target: str) -> Optional[Tuple[int, int]]:
        return self._point_of(target)
