'use strict';

// Keep the DOM structure for XPath, but mark what actually rendered before the snapshot leaves the browser.
// Using a separate document keeps the snapshot inert, including any custom elements on the page.

function opticsTopLayer() {
  return CSS.supports('selector(:popover-open)') ? ':modal, :popover-open' : ':modal';
}

// The top layer escapes ancestor overflow, and fixed content uses its containing block.
function opticsPopupClipParent(element, styles) {
  if (element.matches(opticsTopLayer())) return null;
  return styles.get(element).position === 'fixed' ? element.offsetParent : element.parentElement;
}

function opticsPopupShows(rect, parent, styles) {
  let { left, right, top, bottom } = rect;
  for (; parent && left < right && top < bottom; parent = opticsPopupClipParent(parent, styles)) {
    const { display, overflowX, overflowY } = styles.get(parent);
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
}

function opticsPopupMarkRendered(elements, styles, observed, marker) {
  const transparent = new Set();
  const root = document.documentElement;
  if (styles.get(root).opacity === '0') transparent.add(root);
  const rendered = new Set();
  for (const element of elements) {
    const style = styles.get(element);
    if (style.opacity === '0' || (!element.matches(opticsTopLayer()) && transparent.has(element.parentElement))) {
      transparent.add(element);
    }
    const visible = !transparent.has(element) && style.visibility === 'visible'
      && opticsPopupShows(element.getBoundingClientRect(), opticsPopupClipParent(element, styles), styles);
    observed.get(element).setAttribute(marker, visible ? '1' : '0');
    if (visible) rendered.add(element);
  }
  return { rendered, transparent };
}

function opticsPopupTextBlock(element, styles) {
  for (; element; element = element.parentElement) {
    const { display } = styles.get(element);
    if (display !== 'contents' && !display.startsWith('inline')) return element;
  }
  return null;
}

function opticsPopupReadText(body, snapshotBody, snapshot, styles, transparent, rendered) {
  // Range measures text even when its parent has no box, and lets both rule types use the same rendered text.
  const range = document.createRange();
  const nodes = NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT;
  const sourceTree = document.createTreeWalker(body, nodes);
  const copiedTree = snapshot.ownerDocument.createTreeWalker(snapshotBody, nodes);
  const text = [];
  let previousBlock;
  for (let node = sourceTree.nextNode(); node; node = sourceTree.nextNode()) {
    const copy = copiedTree.nextNode();
    if (node.nodeType === Node.ELEMENT_NODE) {
      if (node.tagName === 'BR' && !transparent.has(node) && styles.get(node).visibility === 'visible' && node.getClientRects().length) {
        text.push(' ');
      }
      continue;
    }
    const parent = node.parentElement;
    range.selectNodeContents(node);
    const visible = !transparent.has(parent) && styles.get(parent).visibility === 'visible'
      && Array.from(range.getClientRects()).some((rect) => opticsPopupShows(rect, parent, styles));
    if (!visible) {
      copy.data = '';
      continue;
    }
    const block = opticsPopupTextBlock(parent, styles);
    if (previousBlock && block !== previousBlock) text.push(' ');
    text.push(node.data);
    rendered.add(parent);
    previousBlock = block;
  }
  return text.join('');
}

function opticsPopupFindDialog(elements, rendered, transparent, observed, marker) {
  let dialog = null;
  for (const element of [...elements].reverse()) {
    if (!rendered.has(element)) continue;
    rendered.add(element.parentElement);
    if (!transparent.has(element) && element.matches('dialog[open], [role="dialog"], [role="alertdialog"], [aria-modal="true"]')) {
      observed.get(element).setAttribute(marker, '1');
      dialog ??= element;
    }
  }
  return dialog;
}

function opticsPopupTextOf(observed, element) {
  return observed.get(element)?.textContent.trim() || '';
}

function opticsPopupTitle(dialog, observed) {
  const labels = (dialog?.getAttribute('aria-labelledby') || '').trim().split(/\s+/);
  return dialog?.getAttribute('aria-label')?.trim()
    || labels.map((id) => opticsPopupTextOf(observed, document.getElementById(id))).filter(Boolean).join(' ')
    || (dialog && Array.from(dialog.querySelectorAll('h1, h2, h3, h4, h5, h6')).map((element) => opticsPopupTextOf(observed, element)).find(Boolean))
    || '';
}

function opticsReadPopupDom(marker) {
  const body = document.body;
  if (!body) return null;
  const root = document.documentElement;
  const snapshot = document.implementation.createHTMLDocument().importNode(root, true);
  const snapshotBody = snapshot.querySelector('body');
  snapshot.querySelector('head')?.replaceChildren();
  for (const field of snapshotBody.querySelectorAll('input[type="password" i][value]:not([value=""]), input[autocomplete*="password" i][value]:not([value=""])')) {
    field.setAttribute('value', '****');
  }
  const elements = [body, ...body.querySelectorAll('*')];
  const copies = [snapshotBody, ...snapshotBody.querySelectorAll('*')];
  const observed = new Map(elements.map((element, index) => [element, copies[index]]));
  const styles = new Map([root, ...elements].map((element) => [element, getComputedStyle(element)]));
  const { rendered, transparent } = opticsPopupMarkRendered(elements, styles, observed, marker);
  const text = opticsPopupReadText(body, snapshotBody, snapshot, styles, transparent, rendered);
  for (const template of snapshot.querySelectorAll('template')) template.content.replaceChildren();
  const dialog = opticsPopupFindDialog(elements, rendered, transparent, observed, marker);
  return [snapshot.outerHTML, text, dialog ? opticsPopupTextOf(observed, dialog) : null, opticsPopupTitle(dialog, observed)];
}

if (globalThis.chrome?.runtime?.id) {
  globalThis.__opticsReadPopupDom = opticsReadPopupDom;
}
