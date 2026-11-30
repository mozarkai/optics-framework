"""A TV web app's page source: its DOM as well-formed XML, in the shape a phone's hierarchy has.

Chromedriver answers a TV's page source with HTML, which no XML reader accepts (``&&`` in an inline
script, an unclosed ``<meta>``). The snapshot keeps the DOM's own tags and attributes, so an XPath built
from it finds the same node in the app, and adds the ``bounds`` and ``focused`` a phone's nodes carry.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

from lxml import etree  # type: ignore[import-untyped]

# ES5 for webOS 4 (Chrome 53) and Tizen 5.5 (Chrome 69). Each node is [tag, attributes, text, box, focused, children].
# A node that is not drawn keeps its tag and attributes, since XPath still counts it in the app, but has no text or box.
SNAPSHOT_JS = r"""
var SKIP = {HEAD: 1, SCRIPT: 1, STYLE: 1, NOSCRIPT: 1, TEMPLATE: 1, LINK: 1, META: 1, svg: 1};
var XML_NAME = /^[A-Za-z_][\w.-]*$/, MAX_VALUE = 200, MAX_TEXT = 300;
var active = document.activeElement;
function keeps(el) { return !SKIP[el.tagName] && XML_NAME.test(el.tagName); }
function attributes(el) {
  var out = {};
  for (var i = 0; i < el.attributes.length; i++) {
    var name = el.attributes[i].name, value = el.attributes[i].value;
    if (name !== 'style' && name.indexOf('xml') !== 0 && XML_NAME.test(name) && value.length <= MAX_VALUE) out[name] = value;
  }
  return out;
}
function ownText(el) {
  var text = '';
  for (var i = 0; i < el.childNodes.length; i++) if (el.childNodes[i].nodeType === 3) text += el.childNodes[i].nodeValue;
  return text.replace(/\s+/g, ' ').trim().slice(0, MAX_TEXT);
}
function snap(el, hidden) {
  hidden = hidden || !el.getClientRects().length && getComputedStyle(el).display !== 'contents';
  var children = [], r = hidden ? null : el.getBoundingClientRect();
  for (var child = el.firstElementChild; child; child = child.nextElementSibling) if (keeps(child)) children.push(snap(child, hidden));
  var box = r && r.width && r.height ? [Math.round(r.left), Math.round(r.top), Math.round(r.right), Math.round(r.bottom)] : null;
  return [el.tagName.toLowerCase(), attributes(el), hidden ? '' : ownText(el), box, el === active, children];
}
return JSON.stringify(snap(document.documentElement, false));
"""

FOCUSED = "true"
_NOT_XML_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _xml_text(value: str) -> str:
    return _NOT_XML_CHARS.sub("", value)


def _element(node: list[Any]) -> Any:
    tag, attributes, text, box, focused, children = node
    element = etree.Element(tag)
    for name, value in attributes.items():
        element.set(name, _xml_text(value))
    if box:
        element.set("bounds", "[{},{}][{},{}]".format(*box))
    if focused:
        element.set("focused", FOCUSED)
    element.text = _xml_text(text) or None
    element.extend(_element(child) for child in children)
    return element


def page_source(execute_script: Callable[..., Any]) -> str:
    """The page's DOM as an XML string."""
    return etree.tostring(_element(json.loads(execute_script(SNAPSHOT_JS))), encoding="unicode")
