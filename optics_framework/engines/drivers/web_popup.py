from copy import deepcopy
from functools import cached_property
from typing import Callable

from lxml import etree, html  # type: ignore[import-untyped]

from optics_framework.common.models import PopupDetect
from optics_framework.common.popup_screen import BlankScreen


_VISIBLE = "data-optics-popup-visible"

# Keep the DOM structure for XPath, but mark what actually rendered before the snapshot left the browser.
# Using a separate document keeps the snapshot inert, including any custom elements on the page.
READ_POPUP_DOM = """marker => {
    const body = document.body;
    if (!body) return null;
    const root = document.documentElement;
    const snapshot = document.implementation.createHTMLDocument().importNode(root, true);
    const snapshotBody = snapshot.querySelector('body');
    snapshot.querySelector('head')?.replaceChildren();
    const elements = [body, ...body.querySelectorAll('*')];
    const copies = [snapshotBody, ...snapshotBody.querySelectorAll('*')];
    const observed = new Map(elements.map((element, index) => [element, copies[index]]));
    const styles = new Map([root, ...elements].map(element => [element, getComputedStyle(element)]));
    const topLayerSelector = CSS.supports('selector(:popover-open)') ? ':modal, :popover-open' : ':modal';
    const clipParent = element => {
        // The top layer escapes ancestor overflow, and fixed content uses its containing block.
        if (element.matches(topLayerSelector)) return null;
        return styles.get(element).position === 'fixed' ? element.offsetParent : element.parentElement;
    };
    const shows = (rect, parent) => {
        let {left, right, top, bottom} = rect;
        for (; parent && left < right && top < bottom; parent = clipParent(parent)) {
            const {display, overflowX, overflowY} = styles.get(parent);
            if (display !== 'contents' && display !== 'inline' && (overflowX !== 'visible' || overflowY !== 'visible')) {
                const clip = parent.getBoundingClientRect();
                if (overflowX !== 'visible') {
                    left = Math.max(left, clip.left);
                    right = Math.min(right, clip.right);
                }
                if (overflowY !== 'visible') {
                    top = Math.max(top, clip.top);
                    bottom = Math.min(bottom, clip.bottom);
                }
            }
        }
        return left < right && top < bottom;
    };
    const transparent = new Set();
    if (styles.get(root).opacity === '0') transparent.add(root);
    const rendered = new Set();
    for (const element of elements) {
        const style = styles.get(element);
        if (style.opacity === '0' || (!element.matches(topLayerSelector) && transparent.has(element.parentElement))) transparent.add(element);
        const visible = !transparent.has(element) && style.visibility === 'visible' && shows(element.getBoundingClientRect(), clipParent(element));
        observed.get(element).setAttribute(marker, visible ? '1' : '0');
        if (visible) rendered.add(element);
    }

    // Range measures text even when its parent has no box, and lets both rule types use the same rendered text.
    const range = document.createRange();
    const nodes = NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT;
    const sourceTree = document.createTreeWalker(body, nodes);
    const copiedTree = snapshot.ownerDocument.createTreeWalker(snapshotBody, nodes);
    const textBlock = element => {
        for (; element; element = element.parentElement) {
            const {display} = styles.get(element);
            if (display !== 'contents' && !display.startsWith('inline')) return element;
        }
        return null;
    };
    const text = [];
    let previousBlock;
    for (let node; (node = sourceTree.nextNode());) {
        const copy = copiedTree.nextNode();
        if (node.nodeType === Node.ELEMENT_NODE) {
            if (node.tagName === 'BR' && !transparent.has(node) && styles.get(node).visibility === 'visible' && node.getClientRects().length) text.push(' ');
            continue;
        }
        const parent = node.parentElement;
        range.selectNodeContents(node);
        const visible = !transparent.has(parent) && styles.get(parent).visibility === 'visible'
            && Array.from(range.getClientRects()).some(rect => shows(rect, parent));
        if (!visible) {
            copy.data = '';
            continue;
        }
        const block = textBlock(parent);
        if (previousBlock && block !== previousBlock) text.push(' ');
        text.push(node.data);
        rendered.add(parent);
        previousBlock = block;
    }
    for (const template of snapshot.querySelectorAll('template')) template.content.replaceChildren();
    let dialog = null;
    for (const element of elements.reverse()) {
        if (!rendered.has(element)) continue;
        rendered.add(element.parentElement);
        if (!transparent.has(element) && element.matches('dialog[open], [role="dialog"], [role="alertdialog"], [aria-modal="true"]')) {
            observed.get(element).setAttribute(marker, '1');
            dialog ??= element;
        }
    }
    const textOf = element => observed.get(element)?.textContent.trim() || '';
    const labels = (dialog?.getAttribute('aria-labelledby') || '').trim().split(/\\s+/);
    const title = dialog?.getAttribute('aria-label')?.trim()
        || labels.map(id => textOf(document.getElementById(id))).filter(Boolean).join(' ')
        || (dialog && Array.from(dialog.querySelectorAll('h1, h2, h3, h4, h5, h6')).map(textOf).find(Boolean));
    return [snapshot.outerHTML, text.join(''), dialog ? textOf(dialog) : null, title || ''];
}"""


def _visible(node) -> bool:
    if isinstance(node, etree._ElementUnicodeResult):
        if node.is_text or node.is_tail:
            return True  # The browser snapshot retained only rendered text nodes.
        node = node.getparent()
    return isinstance(node, etree._Element) and node.get(_VISIBLE) == "1"


class WebPopupScreen(BlankScreen):
    """A rendered-DOM snapshot of a web page. Without ``point_of``, tap targets use the driver's locator path."""

    platform = "web"
    visibility_marker = _VISIBLE

    def __init__(self, source: str, markup: str, text: str, dialog: str | None, title: str,
                 point_of: Callable[[str], tuple[int, int] | None] | None = None):
        self._point_of = point_of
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

    def point_of(self, target: str) -> tuple[int, int] | None:
        return self._point_of(target) if self._point_of else None

    def has_dialog(self) -> bool:
        return self.dialog is not None

    def popup_text(self) -> str:
        return " ".join((self.dialog or "").split())[:200]

    def popup_title(self) -> str:
        return " ".join(self.title.split())[:200] or self.popup_text()
