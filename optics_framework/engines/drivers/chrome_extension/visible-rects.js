'use strict';

// The one rule for what a page shows: the Playwright and Selenium drivers read this file, and the extension loads it.
// Per element: rendered, not visibility:hidden and, when onScreen, neither transparent nor clipped by the viewport or
// by a box around it. The boxes around an element are those of the page as drawn: a slotted element is in its slot,
// and a shadow tree is in its host.
// Each is [left, top, right, bottom] of what shows (on screen, the part left after those clips), or null.
function opticsVisibleRects(els, onScreen) {
  const root = document.documentElement;
  const rootStyle = window.getComputedStyle(root);
  // The viewport takes the overflow of the root, and that of the body when the root has none; it is clipped last.
  const bodyScrollsViewport = rootStyle.overflowX === 'visible' && rootStyle.overflowY === 'visible';
  const ofViewport = (node) => node === root || (node === document.body && bodyScrollsViewport);
  const around = (node) => node.assignedSlot || node.parentElement || node.getRootNode().host || null;
  return els.map((el) => {
    const rect = el.getBoundingClientRect();
    if (!rect || rect.width <= 0 || rect.height <= 0) return null;
    const style = window.getComputedStyle(el);
    if (style.visibility === 'hidden') return null;
    let [top, left, bottom, right] = [rect.top, rect.left, rect.bottom, rect.right];
    if (!onScreen) return [left, top, right, bottom];
    if (style.opacity === '0') return null;
    // An absolute or fixed box escapes the overflow of every ancestor below the box it is positioned in.
    const holds = (s, position) => (position === 'absolute' && s.position !== 'static')
      || [s.transform, s.translate, s.rotate, s.scale, s.perspective, s.filter, s.backdropFilter]
        .some((value) => value && value !== 'none')
      || /layout|paint|strict|content/.test(s.contain) || s.contentVisibility === 'auto'
      || /(?:^|[,\s])(transform|translate|rotate|scale|perspective|filter|backdrop-filter|contain)(?:$|[,\s])/.test(s.willChange);
    let position = style.position;
    for (let node = around(el); node; node = around(node)) {
      const nodeStyle = window.getComputedStyle(node);
      // No box, so nothing of it is drawn or clips.
      if (nodeStyle.display === 'contents') continue;
      if (nodeStyle.opacity === '0' || nodeStyle.contentVisibility === 'hidden') return null;
      if ((position === 'absolute' || position === 'fixed') && !holds(nodeStyle, position)) continue;
      position = nodeStyle.position;
      if (nodeStyle.display === 'inline' || ofViewport(node)) continue;
      const clip = node.getBoundingClientRect();
      if (nodeStyle.overflowX !== 'visible') [left, right] = [Math.max(left, clip.left), Math.min(right, clip.right)];
      if (nodeStyle.overflowY !== 'visible') [top, bottom] = [Math.max(top, clip.top), Math.min(bottom, clip.bottom)];
    }
    top = Math.max(top, 0);
    left = Math.max(left, 0);
    bottom = Math.min(bottom, window.innerHeight);
    right = Math.min(right, window.innerWidth);
    return bottom > top && right > left ? [left, top, right, bottom] : null;
  });
}

if (globalThis.chrome?.runtime?.id) {
  globalThis.__opticsVisibleRects = opticsVisibleRects;
}
