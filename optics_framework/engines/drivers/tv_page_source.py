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

# ES5 for webOS 4 (Chrome 53) and Tizen 5.5 (Chrome 69). Each node is [tag, attributes, box, focused, content], its
# content the text and child nodes in document order. A node that is not drawn keeps its tag and attributes, since
# XPath still counts it in the app, but has no text or box; so does one outside the screen. An svg is left out with its subtree: Chromedriver's XPath
# cannot name an SVG element by its tag, so no path through one would find its node in the app.
# Whitespace collapses as XPath's normalize-space() collapses it, so a text read here matches the same text in the app.
SNAPSHOT_JS = r"""
var SKIP = {HEAD: 1, SCRIPT: 1, STYLE: 1, NOSCRIPT: 1, TEMPLATE: 1, LINK: 1, META: 1, svg: 1};
var XML_NAME = /^[A-Za-z_][\w.-]*$/, MAX_VALUE = 200, ELEMENT = 1, TEXT = 3;
var ADDED = {bounds: 1, focused: 1, checked: 1};
// A TV app marks a remote's cursor with data-focused (as TvWebApp reads it), else the DOM's own focus. With nothing
// focused the body is the active element, which a remote's cursor never is. Walks open shadow roots and same-origin iframes.
var rootInfos = [{root: document, ox: 0, oy: 0, clip: [0, 0, innerWidth, innerHeight]}];
function collectRoots() {
  var queue = [rootInfos[0]];
  while (queue.length) {
    var item = queue.shift(), els = item.root.querySelectorAll('*');
    for (var i = 0; i < els.length; i++) {
      var el = els[i];
      if (el.shadowRoot) {
        var srInfo = {root: el.shadowRoot, ox: item.ox, oy: item.oy, clip: item.clip};
        rootInfos.push(srInfo);
        queue.push(srInfo);
      }
      if (el.tagName === 'IFRAME') {
        try {
          var fDoc = el.contentDocument;
          if (fDoc && fDoc.documentElement) {
            var win = el.ownerDocument.defaultView || window, st = win.getComputedStyle(el), ir = el.getBoundingClientRect();
            var fox = item.ox + ir.left + (parseFloat(st.borderLeftWidth) || 0) + (parseFloat(st.paddingLeft) || 0);
            var foy = item.oy + ir.top + (parseFloat(st.borderTopWidth) || 0) + (parseFloat(st.paddingTop) || 0);
            var fRight = item.ox + ir.right - (parseFloat(st.borderRightWidth) || 0) - (parseFloat(st.paddingRight) || 0);
            var fBottom = item.oy + ir.bottom - (parseFloat(st.borderBottomWidth) || 0) - (parseFloat(st.paddingBottom) || 0);
            var fClip = [Math.max(item.clip[0], fox), Math.max(item.clip[1], foy), Math.min(item.clip[2], fRight), Math.min(item.clip[3], fBottom)];
            var fInfo = {root: fDoc, ox: fox, oy: foy, clip: fClip};
            rootInfos.push(fInfo);
            queue.push(fInfo);
          }
        } catch (e) {}
      }
    }
  }
}
collectRoots();
function inView(el, info) {
  var fWin = el.ownerDocument.defaultView || window;
  if (!el.getClientRects().length || fWin.getComputedStyle(el).visibility !== 'visible') return false;
  var r = el.getBoundingClientRect(), c = info.clip;
  var left = r.left + info.ox, top = r.top + info.oy, right = r.right + info.ox, bottom = r.bottom + info.oy;
  return right > c[0] && bottom > c[1] && left < c[2] && top < c[3];
}
var active = null, rIdx, f;
for (rIdx = rootInfos.length - 1; !active && rIdx >= 0; rIdx--) {
  var info = rootInfos[rIdx], flagged = info.root.querySelectorAll('[data-focused]:not([data-focused="false"])');
  for (f = flagged.length - 1; !active && f >= 0; f--) {
    if (inView(flagged[f], info)) active = flagged[f];
  }
}
if (!active && document.activeElement !== document.body) {
  var cur = document.activeElement;
  while (cur) {
    if (cur.shadowRoot && cur.shadowRoot.activeElement) { cur = cur.shadowRoot.activeElement; continue; }
    if (cur.tagName === 'IFRAME') {
      try {
        if (cur.contentDocument && cur.contentDocument.activeElement && cur.contentDocument.activeElement !== cur.contentDocument.body) {
          cur = cur.contentDocument.activeElement;
          continue;
        }
      } catch (e) {}
    }
    break;
  }
  active = cur;
}
function keeps(el) { return !SKIP[el.tagName] && XML_NAME.test(el.tagName); }
function attributes(el) {
  var out = {};
  for (var i = 0; i < el.attributes.length; i++) {
    var name = el.attributes[i].name, value = el.attributes[i].value;
    if (name !== 'style' && !ADDED[name] && name.indexOf('xml') !== 0 && XML_NAME.test(name) && value.length <= MAX_VALUE) out[name] = value;
  }
  return out;
}
function snap(el, unlaid, ox, oy, clip) {
  var win = el.ownerDocument.defaultView || window;
  var style = win.getComputedStyle(el);
  unlaid = unlaid || !el.getClientRects().length && style.display !== 'contents';
  var shown = !unlaid && style.visibility === 'visible';
  var content = [], r = shown ? el.getBoundingClientRect() : null;
  var left, top, right, bottom;
  if (r) {
    left = r.left + ox; top = r.top + oy; right = r.right + ox; bottom = r.bottom + oy;
    if (right <= clip[0] || bottom <= clip[1] || left >= clip[2] || top >= clip[3]) { shown = false; r = null; }
  }
  for (var node = el.firstChild; node; node = node.nextSibling) {
    if (node.nodeType === TEXT && shown) content.push(node.nodeValue.replace(/[ \t\r\n]+/g, ' '));
    else if (node.nodeType === ELEMENT && keeps(node)) content.push(snap(node, unlaid, ox, oy, clip));
  }
  if (el.shadowRoot) {
    var shadowContent = [];
    for (var sNode = el.shadowRoot.firstChild; sNode; sNode = sNode.nextSibling) {
      if (sNode.nodeType === TEXT && shown) shadowContent.push(sNode.nodeValue.replace(/[ \t\r\n]+/g, ' '));
      else if (sNode.nodeType === ELEMENT && keeps(sNode)) shadowContent.push(snap(sNode, unlaid, ox, oy, clip));
    }
    content.push(['template', {shadowrootmode: 'open'}, null, false, shadowContent]);
  }
  if (el.tagName === 'IFRAME') {
    try {
      var fDoc = el.contentDocument;
      if (fDoc && fDoc.documentElement) {
        var ir = el.getBoundingClientRect();
        var fox = ox + ir.left + (parseFloat(style.borderLeftWidth) || 0) + (parseFloat(style.paddingLeft) || 0);
        var foy = oy + ir.top + (parseFloat(style.borderTopWidth) || 0) + (parseFloat(style.paddingTop) || 0);
        var fRight = ox + ir.right - (parseFloat(style.borderRightWidth) || 0) - (parseFloat(style.paddingRight) || 0);
        var fBottom = oy + ir.bottom - (parseFloat(style.borderBottomWidth) || 0) - (parseFloat(style.paddingBottom) || 0);
        var fClip = [Math.max(clip[0], fox), Math.max(clip[1], foy), Math.min(clip[2], fRight), Math.min(clip[3], fBottom)];
        var fUnlaid = !shown || fClip[2] <= fClip[0] || fClip[3] <= fClip[1];
        content.push(snap(fDoc.documentElement, fUnlaid, fox, foy, fClip));
      }
    } catch (e) {}
  }
  var box = r && r.width && r.height ? [Math.round(left), Math.round(top), Math.round(right), Math.round(bottom)] : null;
  var attrs = attributes(el);
  if (el.tagName === 'INPUT' && (el.type === 'checkbox' || el.type === 'radio')) attrs.checked = el.checked ? 'true' : 'false';
  return [el.tagName.toLowerCase(), attrs, box, !!active && el === active, content];
}
return JSON.stringify(snap(document.documentElement, false, 0, 0, [0, 0, innerWidth, innerHeight]));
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
