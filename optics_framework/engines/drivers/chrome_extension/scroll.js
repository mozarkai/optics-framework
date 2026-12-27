'use strict';

// The one rule for a Scroll step on a web page, which the Playwright and Selenium drivers read from this file.
// Walking up from the element at the centre of the window, through open shadow roots, slots and same-origin frames, the
// first box that can move that way scrolls if it spans at least half the window along the axis, or if nothing above it
// can move that way; otherwise the scroll goes on up. The window's document comes last when it can move, and a frame's
// document is a box of the page around it. So a pane below a header scrolls, and a code block, text area or chat list
// that passes under the centre leaves the scroll to the page or pane around it.
// The box itself scrolls, by one of its own screens, instead of a wheel turning: a map or canvas at the centre that keeps
// the wheel cannot swallow the scroll, no pointer moves to open a hover menu, and older geckodriver, which lacks wheel
// actions, scrolls too. Scroll events still fire, so lazy loaders load. Returns whether anything moved.
function opticsScroll(direction) {
  const [stepX, stepY] = {down: [0, 1], up: [0, -1], right: [1, 0], left: [-1, 0]}[direction];
  const vertical = stepY !== 0;
  const forward = (vertical ? stepY : stepX) > 0;
  const overflowOf = (el) => {
    const style = el.ownerDocument.defaultView.getComputedStyle(el);
    return vertical ? style.overflowY : style.overflowX;
  };
  const span = (box) => (vertical ? box.clientHeight : box.clientWidth);
  const offset = (box) => (vertical ? box.scrollTop : box.scrollLeft);
  const room = (box) => {
    const end = vertical ? box.scrollHeight - box.clientHeight : box.scrollWidth - box.clientWidth;
    const done = Math.abs(offset(box));
    const rtl = !vertical && box.ownerDocument.defaultView.getComputedStyle(box).direction === 'rtl';
    const ahead = rtl ? !forward : forward;
    return ahead ? end - done : done;
  };
  const moves = (box) => {
    const before = offset(box);
    box.scrollBy({left: stepX * span(box), top: stepY * span(box), behavior: 'instant'});
    return offset(box) !== before;
  };
  const userScrolls = (el) => ['auto', 'scroll', 'overlay'].includes(overflowOf(el)) && room(el) >= 1;
  const scroller = (doc) => doc.scrollingElement || doc.documentElement;
  const documentScrolls = (doc) => {
    const root = overflowOf(doc.documentElement);
    const overflow = root === 'visible' && doc.body ? overflowOf(doc.body) : root;
    return overflow !== 'hidden' && overflow !== 'clip' && room(scroller(doc)) >= 1;
  };
  // nodeType 11 is a shadow root; instanceof ShadowRoot would miss one in a frame, which has its own ShadowRoot.
  const up = (el) => el.assignedSlot || el.parentElement || (el.parentNode?.nodeType === 11 ? el.parentNode.host : null);
  const at = (root, x, y) => {
    let el = root.elementFromPoint(x, y);
    while (el && el.shadowRoot) {
      const inner = el.shadowRoot.elementFromPoint(x, y);
      if (!inner || inner === el) break;
      el = inner;
    }
    return el;
  };

  // The element at the centre in each document, from the window's down into the frame there.
  let x = innerWidth / 2;
  let y = innerHeight / 2;
  let el = at(document, x, y) || document.documentElement;
  const centres = [el];
  while (el.tagName === 'IFRAME' || el.tagName === 'FRAME') {
    const inner = el.contentDocument;
    if (!inner?.documentElement) break;
    const frame = el.getBoundingClientRect();
    x -= frame.left + el.clientLeft;
    y -= frame.top + el.clientTop;
    el = at(inner, x, y) || inner.documentElement;
    centres.push(el);
  }

  // Every box that can move that way, innermost first: the boxes around the centre in a frame, that frame's document,
  // then the boxes around the frame in the page that holds it, and so on up to the window's document.
  const boxes = [];
  for (const centre of centres.reverse()) {
    const doc = centre.ownerDocument;
    const page = scroller(doc);
    for (let box = centre; box; box = up(box)) {
      if (box !== page && userScrolls(box)) boxes.push(box);
    }
    if (documentScrolls(doc)) boxes.push(page);
  }
  const view = vertical ? innerHeight : innerWidth;
  for (const [i, box] of boxes.entries()) {
    if ((span(box) >= view / 2 || i === boxes.length - 1) && moves(box)) return true;
  }
  return false;
}
