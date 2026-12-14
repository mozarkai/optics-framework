'use strict';

// The one rule for what a page shows: the Playwright and Selenium drivers read this file, and the extension loads it.
// Per element: rendered, not visibility:hidden and, when onScreen, neither transparent nor clipped by the viewport or
// by a box around it. The boxes around an element are those of the page as drawn: a slotted element is in its slot,
// and a shadow tree is in its host.
// Each is [left, top, right, bottom] of what shows (on screen, the part left after those clips), or null.

function opticsAround(node) {
  return node.assignedSlot || node.parentElement || node.getRootNode().host || null;
}

// An absolute or fixed box escapes the overflow of every ancestor below the box it is positioned in.
function opticsHoldsBox(style, position) {
  return (position === 'absolute' && style.position !== 'static')
    || [style.transform, style.translate, style.rotate, style.scale, style.perspective, style.filter, style.backdropFilter]
      .some((value) => value && value !== 'none')
    || /layout|paint|strict|content/.test(style.contain) || style.contentVisibility === 'auto'
    || /(?:^|[,\s])(transform|translate|rotate|scale|perspective|filter|backdrop-filter|contain)(?:$|[,\s])/.test(style.willChange);
}

function opticsClipByAncestors(element, position, box, root, bodyScrollsViewport) {
  let [top, left, bottom, right] = box;
  for (let node = opticsAround(element); node; node = opticsAround(node)) {
    const style = window.getComputedStyle(node);
    // No box, so nothing of it is drawn or clips.
    if (style.display === 'contents') continue;
    if (style.opacity === '0' || style.contentVisibility === 'hidden') return null;
    if ((position === 'absolute' || position === 'fixed') && !opticsHoldsBox(style, position)) continue;
    position = style.position;
    // The viewport takes the overflow of the root, and that of the body when the root has none; it is clipped last.
    if (style.display === 'inline' || node === root || (node === document.body && bodyScrollsViewport)) continue;
    const clip = node.getBoundingClientRect();
    if (style.overflowX !== 'visible') [left, right] = [Math.max(left, clip.left), Math.min(right, clip.right)];
    if (style.overflowY !== 'visible') [top, bottom] = [Math.max(top, clip.top), Math.min(bottom, clip.bottom)];
  }
  return [top, left, bottom, right];
}

function opticsVisibleRect(el, onScreen, root, bodyScrollsViewport) {
  const rect = el.getBoundingClientRect();
  if (!rect || rect.width <= 0 || rect.height <= 0) return null;
  const style = window.getComputedStyle(el);
  if (style.visibility === 'hidden') return null;
  let [top, left, bottom, right] = [rect.top, rect.left, rect.bottom, rect.right];
  if (!onScreen) return [left, top, right, bottom];
  if (style.opacity === '0') return null;
  const clipped = opticsClipByAncestors(el, style.position, [top, left, bottom, right], root, bodyScrollsViewport);
  if (!clipped) return null;
  [top, left, bottom, right] = clipped;
  top = Math.max(top, 0);
  left = Math.max(left, 0);
  bottom = Math.min(bottom, window.innerHeight);
  right = Math.min(right, window.innerWidth);
  return bottom > top && right > left ? [left, top, right, bottom] : null;
}

function opticsVisibleRects(els, onScreen) {
  const root = document.documentElement;
  const rootStyle = window.getComputedStyle(root);
  const bodyScrollsViewport = rootStyle.overflowX === 'visible' && rootStyle.overflowY === 'visible';
  return els.map((el) => opticsVisibleRect(el, onScreen, root, bodyScrollsViewport));
}

if (globalThis.chrome?.runtime?.id) {
  globalThis.__opticsVisibleRects = opticsVisibleRects;
}
