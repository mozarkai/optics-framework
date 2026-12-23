from copy import deepcopy
from functools import cached_property
from pathlib import Path

from lxml import etree, html  # type: ignore[import-untyped]

from optics_framework.common import utils
from optics_framework.common.models import PopupAction, PopupDetect
from optics_framework.common.popup_screen import BlankScreen, taps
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
    """A Playwright DOM snapshot. Tap targets use the existing Playwright locator path."""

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
        return self._texts_in(self.root) if self.readable else []

    def ways_out(self) -> list[PopupAction]:
        """The controls first, one named only by its ``aria-label``, such as a close icon, by that; then the other short texts."""
        if not self.readable:
            return []
        dialogs = self.root.xpath(f"//*[@{_VISIBLE} = '1'][{_DIALOG}]") if self.dialog is not None else []
        scope = dialogs[-1] if dialogs else self.root
        labels, icons = [], {}
        for control in scope.xpath(f".//*[@{_VISIBLE} = '1'][{_CONTROL}]"):
            shown = " ".join((control.get("value") or "" if control.tag == "input" else "".join(control.itertext())).split())
            if shown:
                labels.append(shown)
            elif name := control.get("aria-label"):
                icons[f"//*[@aria-label={utils.xpath_literal(name)}]"] = None
        return [
            *taps(labels), *(PopupAction(type="tap", target=xpath) for xpath in icons),
            *taps(text for text in self._texts_in(scope) if text not in labels), PopupAction(type="key", target="Escape"),
        ]

    @staticmethod
    def _texts_in(scope) -> list[str]:
        # The browser snapshot emptied each text node that is not rendered.
        return [text for node in scope.xpath(".//body//text() | self::*[not(self::html)]//text()") if (text := " ".join(node.split()))]
