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

from optics_framework.engines.drivers.web_visibility import VISIBILITY_RULE_JS

# ES5 for webOS 4 (Chrome 53) and Tizen 5.5 (Chrome 69). Each node is [tag, attributes, box, focused, content], its
# content the text and child nodes in document order. A node that is not drawn keeps its tag and attributes, since
# XPath still counts it in the app, but has no text or box; so does one outside the screen, a transparent one, and one
# that a box around it clips away, by the rule Assert Visibility uses (visible-rects.js). A node with no area is not
# clipped by that rule, which would hide its overflowing text. An svg is left out with its subtree: Chromedriver's XPath
# cannot name an SVG element by its tag, so no path through one would find its node in the app.
# Whitespace collapses as XPath's normalize-space() collapses it, so a text read here matches the same text in the app.
SNAPSHOT_JS = VISIBILITY_RULE_JS + r"""
var page = opticsPage();
var SKIP = {HEAD: 1, SCRIPT: 1, STYLE: 1, NOSCRIPT: 1, TEMPLATE: 1, LINK: 1, META: 1, svg: 1};
var XML_NAME = /^[A-Za-z_][\w.-]*$/, MAX_VALUE = 200, ELEMENT = 1, TEXT = 3;
var ADDED = {bounds: 1, focused: 1, checked: 1};
// A TV app marks a remote's cursor with data-focused (as TvWebApp reads it), else the DOM's own focus. With nothing
// focused the body is the active element, which a remote's cursor never is.
var flagged = document.querySelectorAll('[data-focused]:not([data-focused="false"])');
var active = null;
for (var f = flagged.length - 1; !active && f >= 0; f--) {
  if (flagged[f].getClientRects().length && getComputedStyle(flagged[f]).visibility === 'visible') active = flagged[f];
}
if (!active && document.activeElement !== document.body) active = document.activeElement;
function keeps(el) { return !SKIP[el.tagName] && XML_NAME.test(el.tagName); }
function attributes(el) {
  var out = {};
  for (var i = 0; i < el.attributes.length; i++) {
    var name = el.attributes[i].name, value = el.attributes[i].value;
    if (name !== 'style' && !ADDED[name] && name.indexOf('xml') !== 0 && XML_NAME.test(name) && value.length <= MAX_VALUE) out[name] = value;
  }
  return out;
}
function hidden(el, style, r) {
  if (r.right <= 0 || r.bottom <= 0 || r.left >= innerWidth || r.top >= innerHeight || style.opacity === '0') return true;
  if (!r.width || !r.height) return false;
  var part = opticsClipByAncestors(el, style.position, [r.top, r.left, r.bottom, r.right], page);
  // What the boxes leave must also be on screen, as opticsVisibleRect has it.
  return !part || !opticsShows([Math.max(part[0], 0), Math.max(part[1], 0), Math.min(part[2], innerHeight), Math.min(part[3], innerWidth)]);
}
function snap(el, unlaid) {
  var style = getComputedStyle(el);
  unlaid = unlaid || !el.getClientRects().length && style.display !== 'contents';
  var shown = !unlaid && style.visibility === 'visible';
  var content = [], r = shown ? el.getBoundingClientRect() : null;
  if (r && hidden(el, style, r)) { shown = false; r = null; }
  for (var node = el.firstChild; node; node = node.nextSibling) {
    if (node.nodeType === TEXT && shown) content.push(node.nodeValue.replace(/[ \t\r\n]+/g, ' '));
    else if (node.nodeType === ELEMENT && keeps(node)) content.push(snap(node, unlaid));
  }
  var box = r && r.width && r.height ? [Math.round(r.left), Math.round(r.top), Math.round(r.right), Math.round(r.bottom)] : null;
  var attrs = attributes(el);
  if (el.tagName === 'INPUT' && (el.type === 'checkbox' || el.type === 'radio')) attrs.checked = el.checked ? 'true' : 'false';
  return [el.tagName.toLowerCase(), attrs, box, !!active && el === active, content];
}
return JSON.stringify(snap(document.documentElement, false));
"""

FOCUSED = "true"
_NOT_XML_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _xml_text(value: str) -> str:
    return _NOT_XML_CHARS.sub("", value)


def _element(node: list[Any]) -> Any:
    tag, attributes, box, focused, content = node
    element = etree.Element(tag)
    # A value XML cannot hold as it is would name a node the app does not have, so it is left out, not altered.
    for name, value in attributes.items():
        if _xml_text(value) == value:
            element.set(name, value)
    if box:
        element.set("bounds", "[{},{}][{},{}]".format(*box))
    if focused:
        element.set("focused", FOCUSED)
    for part in content:
        if isinstance(part, str):
            _add_text(element, _xml_text(part))
        else:
            element.append(_element(part))
    return element


def _add_text(element: Any, text: str) -> None:
    """Text after a child is that child's tail, so it keeps its place in the node's text."""
    if len(element):
        element[-1].tail = (element[-1].tail or "") + text
    else:
        element.text = (element.text or "") + text


def page_source(execute_script: Callable[..., Any]) -> str:
    """The page's DOM as an XML string."""
    return etree.tostring(_element(json.loads(execute_script(SNAPSHOT_JS))), encoding="unicode")
