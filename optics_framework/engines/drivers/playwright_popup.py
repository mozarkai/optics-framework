from collections import Counter
from copy import deepcopy
from functools import cached_property
from pathlib import Path

from lxml import etree, html  # type: ignore[import-untyped]

from optics_framework.common.models import PopupAction, PopupDetect
from optics_framework.common.popup_screen import BlankScreen, WayOut, taps, way
from optics_framework.engines.drivers.web_visibility import VISIBILITY_RULE_JS


_VISIBLE = "data-optics-popup-visible"
_DIALOG = "self::dialog[@open] or @role='dialog' or @role='alertdialog' or @aria-modal='true'"
_CONTROL = "self::button or self::a or @role='button' or self::input[@type='button' or @type='submit']"
_POPUP_DOM_JS = (Path(__file__).resolve().with_name("chrome_extension") / "popup-dom.js").read_text(encoding="utf-8")
READ_POPUP_DOM = f"marker => {{\n{_POPUP_DOM_JS}\n{VISIBILITY_RULE_JS}\nreturn opticsReadPopupDom(marker);\n}}"


def _visible(node) -> bool:
    if isinstance(node, etree._ElementUnicodeResult):
        if node.is_text or node.is_tail:
            return True  # The browser snapshot retained only rendered text nodes.
        node = node.getparent()
    return isinstance(node, etree._Element) and node.get(_VISIBLE) == "1"


class PlaywrightPopupScreen(BlankScreen):
    """A web page's DOM snapshot from ``READ_POPUP_DOM``. Each web driver taps through its own locate path."""

    platform = "web"
    visibility_marker = _VISIBLE

    def __init__(self, source: str, markup: str, text: str, dialog: str | None, title: str):
        self.raw = source
        self.root = etree.HTML(markup, parser=html.HTMLParser())
        self.readable = self.root is not None
        self.text = " ".join(text.split()).casefold()
        self.dialog = dialog
        self.title = title

    def _matches_xpath(self, xpath: str, **params) -> bool:
        try:
            result = self.root.xpath(xpath, **params)
            if isinstance(result, list):
                return any(_visible(node) for node in result)
            return self._rendered_dom.xpath(f"boolean({xpath})", **params)
        except etree.XPathError:
            return False

    @cached_property
    def _rendered_dom(self):
        """Scalar XPath has no result nodes to check, so evaluate it on the rendered part of the DOM."""
        rendered = deepcopy(self.root)
        hidden = rendered.xpath(f"//body//*[not(@{_VISIBLE} = '1')]")
        for node in reversed(hidden):
            node.drop_tag()
        return rendered

    def matches(self, detect: PopupDetect) -> list[str] | None:
        self.missed = ""
        if not self.readable:
            return None
        matched = []
        if detect.text_contains:
            if not any(" ".join(text.split()).casefold() in self.text for text in detect.text_contains):
                self.missed = "text_contains"
                return None
            matched.append("text_contains")
        if detect.resource_id:
            if not self._matches_xpath("//*[@id = $id]", id=detect.resource_id):
                self.missed = "resource_id"
                return None
            matched.append("resource_id")
        if detect.xpath:
            if not self._matches_xpath(detect.xpath):
                self.missed = "xpath"
                return None
            matched.append("xpath")
        return matched

    def has_dialog(self) -> bool:
        return self.dialog is not None

    def popup_text(self) -> str:
        return " ".join((self.dialog or "").split())[:200]

    def popup_title(self) -> str:
        return " ".join(self.title.split())[:200] or self.popup_text()

    def texts(self) -> list[str]:
        return [text for _, text in self._text_nodes(self.root)] if self.readable else []

    @cached_property
    def _places(self) -> dict:
        """The XPath of each element by its place among those of its tag. A browser keeps what <noscript> holds as text, so
        that is left out, and finds an <svg> only by its local name."""
        counts, places = Counter(), {}
        for node in self.root.xpath("//*[not(ancestor::noscript)]"):
            counts[node.tag] += 1
            places[node] = f"(//*[local-name()='{node.tag}'][not(ancestor::noscript)])[{counts[node.tag]}]"
        return places

    def ways_out(self) -> list[WayOut]:
        """The controls first, one named only by its ``aria-label``, such as a close icon, by that; then the other elements with a short text."""
        if not self.readable:
            return []
        dialogs = self.root.xpath(f"//*[@{_VISIBLE} = '1'][{_DIALOG}]") if self.dialog is not None else []
        scope = dialogs[-1] if dialogs else self.root
        controls, icons = [], {}
        for control in scope.xpath(f".//*[@{_VISIBLE} = '1'][{_CONTROL}]"):
            shown = " ".join((control.get("value") or "").split()) if control.tag == "input" else self._shown_in(control)
            if shown:
                controls.append((shown, self._places[control]))
            elif name := control.get("aria-label"):
                icons.setdefault(f"{name} (icon)", self._places[control])
        labels = {shown for shown, _ in controls}
        # A text beside others in its element is offered as the whole of it, which is what a tap on the element hits; not
        # with a control inside, which could get that tap.
        holders = dict.fromkeys(node.getparent() if node.is_text else node.getparent().getparent() for node, _ in self._text_nodes(scope))
        plain = (holder for holder in holders if holder in self._places and not holder.xpath(f".//*[@{_VISIBLE} = '1'][{_CONTROL}]"))
        texts = [(text, self._places[holder]) for holder in plain if (text := self._shown_in(holder)) not in labels]
        return [
            *taps(controls),
            *(WayOut(f"tap {label}", PopupAction(type="tap", target=place)) for label, place in icons.items() if label not in labels),
            *taps(texts), way("key", "Escape"),
        ]

    @staticmethod
    def _shown_in(element) -> str:
        return " ".join("".join(element.itertext()).split())

    @staticmethod
    def _text_nodes(scope) -> list[tuple]:
        # The browser snapshot emptied each text node that is not rendered.
        nodes = scope.xpath(".//body//text() | self::*[not(self::html)]//text()")
        return [(node, text) for node in nodes if (text := " ".join(node.split()))]
