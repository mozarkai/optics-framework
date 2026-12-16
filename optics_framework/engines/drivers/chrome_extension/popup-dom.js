'use strict';

// Keep the DOM structure for XPath, but mark what actually rendered before the snapshot leaves the browser.
// Using a separate document keeps the snapshot inert, including any custom elements on the page.

// Clipped as visible-rects.js clips, which the extension and READ_POPUP_DOM load beside this file.
function opticsPopupShows(node, rect, position, page) {
  const part = opticsClipByAncestors(node, position, [rect.top, rect.left, rect.bottom, rect.right], page);
  return !!part && opticsShows(part);
}

function opticsPopupMarkRendered(elements, styles, observed, marker, page) {
  const transparent = new Set();
  const root = document.documentElement;
  if (styles.get(root).opacity === '0') transparent.add(root);
  const rendered = new Set();
  for (const element of elements) {
    const style = styles.get(element);
    if (style.opacity === '0' || (opticsAround(element, page) && transparent.has(element.parentElement))) {
      transparent.add(element);
    }
    const visible = !transparent.has(element) && style.visibility === 'visible'
      && opticsPopupShows(element, element.getBoundingClientRect(), style.position, page);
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

function opticsPopupReadText(body, snapshotBody, snapshot, styles, transparent, rendered, page) {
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
      && Array.from(range.getClientRects()).some((rect) => opticsPopupShows(node, rect, 'static', page));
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
  const page = opticsPage();
  const { rendered, transparent } = opticsPopupMarkRendered(elements, styles, observed, marker, page);
  const text = opticsPopupReadText(body, snapshotBody, snapshot, styles, transparent, rendered, page);
  for (const template of snapshot.querySelectorAll('template')) template.content.replaceChildren();
  const dialog = opticsPopupFindDialog(elements, rendered, transparent, observed, marker);
  return [snapshot.outerHTML, text, dialog ? opticsPopupTextOf(observed, dialog) : null, opticsPopupTitle(dialog, observed)];
}

if (globalThis.chrome?.runtime?.id) {
  globalThis.__opticsReadPopupDom = opticsReadPopupDom;
}
