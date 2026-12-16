'use strict';

// The one rule for what a page shows: the Playwright, Selenium and Appium web sources read this file, the popup
// guard clips by it, and the extension loads it. ES5 with no getRootNode, since a TV runs it too: webOS 4 is Chrome 53.
// Per element: rendered, not visibility:hidden and, when onScreen, neither transparent nor clipped by the viewport or
// by a box around it. The boxes around an element are those of the page as drawn: a slotted element is in its slot,
// a shadow tree is in its host, and the top layer is in none.
// Each is [left, top, right, bottom] of what shows (on screen, the part left after those clips), or null.

// An absolute or fixed box escapes the overflow of every ancestor below the box it is positioned in.
function opticsHoldsBox(style, position) {
  return (position === 'absolute' && style.position !== 'static')
    || [style.transform, style.translate, style.rotate, style.scale, style.perspective, style.filter, style.backdropFilter]
      .some(function (value) { return value && value !== 'none'; })
    || /layout|paint|strict|content/.test(style.contain) || style.contentVisibility === 'auto'
    || /(?:^|[,\s])(transform|translate|rotate|scale|perspective|filter|backdrop-filter|contain)(?:$|[,\s])/.test(style.willChange);
}

// What every element of one look shares. The viewport takes the overflow of the root, and that of the body when the
// root has none. A browser that cannot name the top layer has none to escape to.
function opticsPage() {
  var root = document.documentElement;
  var rootStyle = window.getComputedStyle(root);
  var topLayer = null;
  if (CSS.supports('selector(:modal)')) {
    topLayer = CSS.supports('selector(:popover-open)') ? ':modal, :popover-open' : ':modal';
  }
  return {
    root: root,
    bodyScrollsViewport: rootStyle.overflowX === 'visible' && rootStyle.overflowY === 'visible',
    topLayer: topLayer
  };
}

// The box a node is drawn in. Without a parent element a node tops its tree, so its parent node is the document or the
// shadow root it is in.
function opticsAround(node, page) {
  if (page.topLayer && node.nodeType === Node.ELEMENT_NODE && node.matches(page.topLayer)) return null;
  return node.assignedSlot || node.parentElement || (node.parentNode && node.parentNode.host) || null; // NOSONAR ES5: webOS 4 has no optional chaining
}

// box and the result are [top, left, bottom, right]; null when an ancestor hides the node.
function opticsClipByAncestors(node, position, box, page) {
  var part = box.slice();
  for (var around = opticsAround(node, page); around && opticsShows(part); around = opticsAround(around, page)) {
    var style = window.getComputedStyle(around);
    // No box, so nothing of it is drawn or clips.
    if (style.display === 'contents') continue;
    if (style.opacity === '0' || style.contentVisibility === 'hidden') return null;
    if ((position === 'absolute' || position === 'fixed') && !opticsHoldsBox(style, position)) continue;
    position = style.position;
    // The viewport is clipped last.
    if (style.display === 'inline' || around === page.root || (around === document.body && page.bodyScrollsViewport)) continue;
    opticsClipByBox(part, around.getBoundingClientRect(), style);
  }
  return part;
}

// A clip only shrinks a part, so the walk stops once nothing of it shows.
function opticsShows(part) {
  return part[0] < part[2] && part[1] < part[3];
}

// Each axis clips on its own: overflow-x: clip leaves what is above and below.
function opticsClipByBox(part, clip, style) {
  if (style.overflowX !== 'visible') {
    part[1] = Math.max(part[1], clip.left);
    part[3] = Math.min(part[3], clip.right);
  }
  if (style.overflowY !== 'visible') {
    part[0] = Math.max(part[0], clip.top);
    part[2] = Math.min(part[2], clip.bottom);
  }
}

function opticsVisibleRect(el, onScreen, page) {
  var rect = el.getBoundingClientRect();
  if (!rect || rect.width <= 0 || rect.height <= 0) return null;
  var style = window.getComputedStyle(el);
  if (style.visibility === 'hidden') return null;
  // A closed details element hides its content through a slot of its own shadow tree, which the walk up from the
  // element cannot reach, so the content keeps its box. A browser without checkVisibility hides it with display: none.
  if (el.checkVisibility && !el.checkVisibility()) return null;
  if (!onScreen) return [rect.left, rect.top, rect.right, rect.bottom];
  if (style.opacity === '0') return null;
  var clipped = opticsClipByAncestors(el, style.position, [rect.top, rect.left, rect.bottom, rect.right], page);
  if (!clipped) return null;
  var top = Math.max(clipped[0], 0);
  var left = Math.max(clipped[1], 0);
  var bottom = Math.min(clipped[2], window.innerHeight);
  var right = Math.min(clipped[3], window.innerWidth);
  return bottom > top && right > left ? [left, top, right, bottom] : null;
}

function opticsVisibleRects(els, onScreen) {
  var page = opticsPage();
  return els.map(function (el) { return opticsVisibleRect(el, onScreen, page); });
}

if (typeof chrome !== 'undefined' && chrome && chrome.runtime && chrome.runtime.id) { // NOSONAR ES5: webOS 4 has no optional chaining
  window.__opticsVisibleRects = opticsVisibleRects;
}
