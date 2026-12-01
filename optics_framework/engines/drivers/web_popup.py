from typing import Any, Iterator, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

import soupsieve
from bs4 import BeautifulSoup
from lxml import etree  # type: ignore[import-untyped]

from optics_framework.common.logging_config import internal_logger
from optics_framework.common.models import PopupDetect

TEXT_LIMIT = 200

_SKIP_TAGS = frozenset({"script", "style", "noscript", "template", "head", "meta", "link", "title"})
_DIALOG_ROLES = frozenset({"dialog", "alertdialog"})
_HTML_PARSER = etree.HTMLParser(encoding="utf-8")


def app_id_from_url(url: Optional[str]) -> Optional[str]:
    """Return host[:port] of ``url`` with credentials stripped, or None when unavailable."""
    if not url:
        return None
    parsed = urlsplit(url)
    host = parsed.hostname
    if not host:
        return None
    if ":" in host:
        host = f"[{host}]"
    return f"{host}:{parsed.port}" if parsed.port is not None else host


def _is_hidden(node: Any) -> bool:
    """True for non-content tags, hidden/inert elements, and closed <dialog> elements."""
    if not isinstance(node.tag, str):
        return True
    tag = node.tag.lower()
    if tag in _SKIP_TAGS:
        return True
    if node.get("hidden") is not None or node.get("inert") is not None:
        return True
    if (node.get("aria-hidden") or "").strip().lower() == "true":
        return True
    return tag == "dialog" and node.get("open") is None


def _visible_walk(root: Any) -> Iterator[Any]:
    """Yield visible element nodes in document order, skipping hidden subtrees."""
    stack: List[Any] = [root]
    while stack:
        node = stack.pop()
        if _is_hidden(node):
            continue
        yield node
        stack.extend(reversed(list(node)))


def _collect_visible_texts(node: Any, out: List[str]) -> None:
    if _is_hidden(node):
        return
    if node.text:
        cleaned = " ".join(node.text.split())
        if cleaned:
            out.append(cleaned)
    for child in node:
        _collect_visible_texts(child, out)
        if child.tail:
            cleaned = " ".join(child.tail.split())
            if cleaned:
                out.append(cleaned)


def _visible_texts(root: Any) -> List[str]:
    """Collect normalized visible text fragments from ``root`` in document order, preserving repeats."""
    out: List[str] = []
    _collect_visible_texts(root, out)
    return out


def _is_visible_lxml(node: Any) -> bool:
    """True when an lxml node (or text/attribute parent) has no hidden, inert, aria-hidden, or closed <dialog> ancestor."""
    if isinstance(getattr(node, "tag", None), str):
        cur = node
    else:
        parent = getattr(node, "getparent", lambda: None)()
        cur = parent.getparent() if parent is not None and getattr(node, "is_tail", False) else parent
    while cur is not None:
        if _is_hidden(cur):
            return False
        cur = cur.getparent()
    return True


def _is_visible_bs4(tag: Any) -> bool:
    """True when ``tag`` and its ancestors are not hidden, inert, aria-hidden, or a closed <dialog>."""
    cur = tag
    while cur is not None and getattr(cur, "name", None):
        name = cur.name.lower()
        attrs = cur.attrs or {}
        if name in _SKIP_TAGS or "hidden" in attrs or "inert" in attrs:
            return False
        if str(attrs.get("aria-hidden", "")).strip().lower() == "true":
            return False
        if name == "dialog" and "open" not in attrs:
            return False
        cur = cur.parent
    return True


def _is_dialog_node(node: Any) -> bool:
    tag = node.tag.lower()
    if tag == "dialog" and node.get("open") is not None:
        return True
    role = (node.get("role") or "").strip().lower()
    if role in _DIALOG_ROLES:
        return True
    return (node.get("aria-modal") or "").strip().lower() == "true"


class WebPopupScreen:
    """A browser DOM page source (HTML), read once, as the popup guard sees a screen."""

    def __init__(self, raw: Optional[str], *, app_id: Optional[str] = None):
        self.raw = raw or ""
        self._app_id = app_id
        self.root = None
        if raw and raw.strip():
            try:
                self.root = etree.fromstring(raw.encode("utf-8"), parser=_HTML_PARSER)
            except Exception as e:  # noqa: BLE001 - an unreadable source is a screen with nothing on it
                internal_logger.debug("Popup guard: page source is not HTML: %s", e)
        self.nodes = list(_visible_walk(self.root)) if self.root is not None else []
        self._soup: Optional[BeautifulSoup] = None
        self.missed = ""

    @property
    def alerts_outside_source(self) -> bool:
        return False

    @property
    def readable(self) -> bool:
        return self.root is not None

    @property
    def platform(self) -> Optional[str]:
        return "web" if self.readable else None

    @property
    def app_id(self) -> Optional[str]:
        return self._app_id

    @property
    def text(self) -> str:
        if self.root is None:
            return ""
        return " ".join(_visible_texts(self.root))

    def add_alert(self, text: str, buttons: Sequence[str]) -> None:  # NOSONAR browser JS alerts are handled outside DOM
        return None

    def dialog(self) -> Any:
        """The first visible modal/dialog element in document order, or None."""
        return next((node for node in self.nodes if _is_dialog_node(node)), None)

    def has_dialog(self) -> bool:
        return self.dialog() is not None

    def kind(self) -> str:
        return "in_app"

    def popup_text(self) -> str:
        target = self.dialog()
        if target is None:
            return self.text[:TEXT_LIMIT]
        return " ".join(_visible_texts(target))[:TEXT_LIMIT]

    def popup_title(self) -> str:
        target = self.dialog()
        if target is None:
            target = self.root
        if target is None:
            return ""
        return next(iter(_visible_texts(target)), "")[:TEXT_LIMIT]

    def point_of(self, target: str) -> Optional[Tuple[int, int]]:  # NOSONAR browser targets are tapped via the locate ladder
        return None

    def _matches_css(self, selector: str) -> bool:
        if not self.raw:
            return False
        if self._soup is None:
            self._soup = BeautifulSoup(self.raw, "lxml")
        try:
            return any(_is_visible_bs4(el) for el in soupsieve.select(selector, self._soup))
        except soupsieve.SelectorSyntaxError as e:
            internal_logger.debug("Popup guard: css %r is not valid: %s", selector, e)
            return False

    def _matches_xpath(self, expr: str) -> bool:
        if self.root is None:
            return False
        try:
            result = self.root.xpath(expr)
        except etree.XPathError as e:
            internal_logger.debug("Popup guard: xpath %r is not valid: %s", expr, e)
            return False
        if isinstance(result, list):
            return any(_is_visible_lxml(item) for item in result)
        return bool(result)

    def matches(self, detect: PopupDetect) -> Optional[List[str]]:
        """The detect keys that matched when every one given did, else None; ``missed`` names the key that did not."""
        self.missed = ""
        if not self.readable:
            return None
        found: List[str] = []
        if detect.text_contains:
            lowered = self.text.lower()
            if not any(t.lower() in lowered for t in detect.text_contains):
                self.missed = "text_contains"
                return None
            found.append("text_contains")
        if detect.resource_id:
            wanted = detect.resource_id.lstrip("#")
            if not any(n.get("id") == wanted for n in self.nodes):
                self.missed = "resource_id"
                return None
            found.append("resource_id")
        if detect.xpath:
            if not self._matches_xpath(detect.xpath):
                self.missed = "xpath"
                return None
            found.append("xpath")
        if detect.css:
            if not self._matches_css(detect.css):
                self.missed = "css"
                return None
            found.append("css")
        return found
