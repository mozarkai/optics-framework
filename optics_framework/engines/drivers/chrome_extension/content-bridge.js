'use strict';

(() => {
  const BRIDGE_VERSION = chrome.runtime.getManifest().version;
  const alive = () => Boolean(chrome.runtime?.id);
  const existing = globalThis.__opticsChromeBridge;
  if (existing?.version === BRIDGE_VERSION && existing.alive()) return;

  const POPUP_MARKER = 'data-optics-popup-visible';
  const SETTLE_FRAMES = 10;
  const CLICK_SETTLE_MS = 120;
  const TYPE_SETTLE_MS = 80;
  let refCounter = 0;
  const refByElement = new WeakMap();
  const elementByRef = new Map();

  function bridgeError(code, message, data = {}) {
    const error = new Error(message);
    error.code = code;
    error.data = data;
    return error;
  }

  function bridgeInfo() {
    return {
      version: BRIDGE_VERSION,
      title: document.title,
      url: location.href,
      readyState: document.readyState,
      viewport: {
        width: window.innerWidth,
        height: window.innerHeight,
        dpr: window.devicePixelRatio || 1,
      },
    };
  }

  // At the first entry back does nothing. navigation.canGoBack counts only this origin's entries, so it cannot say.
  function historyBack() {
    history.back();
  }

  function normalizeSpace(text) {
    return String(text || '').replace(/\s+/g, ' ').trim();
  }

  // Scripts written without spaces between words (Thai, Lao, Myanmar, Khmer, kana, CJK), as in text_match.py: each of
  // their characters is a word of its own, so it carries no other word on.
  const UNSPACED = /[\u0E00-\u0EFF\u1000-\u109F\u1780-\u17FF\u3040-\u30FF\u31F0-\u31FF\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF\uFF66-\uFF9F\u{20000}-\u{3FFFF}]/u;
  const JOINS_WORD = `(?!${UNSPACED.source})[\\p{L}\\p{N}\\p{M}_]`;
  const STARTS_IN_WORD = new RegExp(`^${JOINS_WORD}`, 'u');
  const ENDS_IN_WORD = new RegExp(`${JOINS_WORD}$`, 'u');
  let lastWords = null;

  // The words of `needle` whole and side by side, in any case, so Pin is not in Unpin. Only a side where the needle
  // starts or ends inside a word is guarded, so C++ and (beta) still match. A lookup tests one needle against every
  // element, so its pattern is kept.
  function wholeWords(needle) {
    if (lastWords?.needle !== needle) {
      const before = STARTS_IN_WORD.test(needle) ? `(?<!${JOINS_WORD})` : '';
      const after = ENDS_IN_WORD.test(needle) ? `(?!${JOINS_WORD})` : '';
      lastWords = { needle, pattern: new RegExp(before + needle.replace(/[$()*+.?[\\\]^{|}]/g, '\\$&') + after, 'iu') };
    }
    return lastWords.pattern;
  }

  function matchText(haystack, needle, exact) {
    const left = normalizeSpace(haystack);
    const right = normalizeSpace(needle);
    if (!right) return false;
    return exact ? left === right : wholeWords(right).test(left);
  }

  const MAX_SHADOW_STEPS = 4;

  // Where a space stands alone as the descendant combinator, outside brackets, parentheses and quotes.
  function descendantSpaces(selector) {
    const at = [];
    let depth = 0;
    let quote = '';
    for (let i = 0; i < selector.length; i += 1) {
      const ch = selector[i];
      if (ch === '\\') i += 1;
      else if (quote) quote = ch === quote ? '' : quote;
      else if (ch === '"' || ch === "'") quote = ch;
      else if (ch === '[' || ch === '(') depth += 1;
      else if (ch === ']' || ch === ')') depth -= 1;
      else if (ch === ',' && !depth) return [];
      else if (ch === ' ' && !depth && ![selector[i - 1], selector[i + 1]].some((next) => !next || ' >+~'.includes(next))) at.push(i);
    }
    return at.length > MAX_SHADOW_STEPS ? [] : at;
  }

  let knownShadowRoots = null;

  // Every open shadow root, a host's before those inside it; read once for the lookups of one synchronous stretch.
  function shadowRoots() {
    if (knownShadowRoots) return knownShadowRoots;
    const roots = [];
    const visit = (root) => {
      for (const el of root.querySelectorAll('*')) {
        if (!el.shadowRoot) continue;
        roots.push(el.shadowRoot);
        visit(el.shadowRoot);
      }
    };
    visit(document);
    knownShadowRoots = roots;
    queueMicrotask(() => { knownShadowRoots = null; });
    return roots;
  }

  function rootsWithin(root) {
    const inside = (inner) => {
      for (let around = inner.host.getRootNode(); around; around = around.host?.getRootNode()) {
        if (around === root) return true;
      }
      return false;
    };
    return [root, ...shadowRoots().filter(inside)];
  }

  // What `selector` names in `roots`. A space also steps from a component into its shadow root, as in Playwright's
  // css, and uniqueCss names such an element so; those matches come after the ones a root holds whole.
  function queryRoots(roots, selector) {
    const hits = new Set();
    try {
      for (const root of roots) {
        for (const el of root.querySelectorAll(selector)) hits.add(el);
      }
    } catch {
      return [];
    }
    if (!shadowRoots().length) return [...hits];
    for (const at of descendantSpaces(selector)) {
      const inner = selector.slice(at + 1);
      for (const host of queryRoots(roots, selector.slice(0, at))) {
        if (!host.shadowRoot) continue;
        for (const el of queryRoots(rootsWithin(host.shadowRoot), inner)) hits.add(el);
      }
    }
    return [...hits];
  }

  function queryAllDeep(selector, includeShadow = true) {
    return queryRoots(includeShadow ? [document, ...shadowRoots()] : [document], selector);
  }

  function allElementsDeep(includeShadow = true) {
    const out = [];
    function visit(root) {
      for (const el of root.querySelectorAll('*')) {
        out.push(el);
        if (includeShadow && el.shadowRoot) visit(el.shadowRoot);
      }
    }
    visit(document);
    return out;
  }

  function evaluateXPath(xpath) {
    const out = [];
    try {
      const snap = document.evaluate(
        xpath,
        document,
        null,
        XPathResult.ORDERED_NODE_SNAPSHOT_TYPE,
        null,
      );
      for (let i = 0; i < snap.snapshotLength; i += 1) {
        const node = snap.snapshotItem(i);
        if (node?.nodeType === Node.ELEMENT_NODE) out.push(node);
      }
    } catch {
      return [];
    }
    return out;
  }

  function takesSpace(el) {
    if (!el?.isConnected || el.nodeType !== Node.ELEMENT_NODE) return false;
    if (!el.checkVisibility({ checkVisibilityCSS: true })) return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  }

  // Also false under an ancestor that has opacity 0.
  function isVisible(el) {
    return takesSpace(el) && el.checkVisibility({ checkOpacity: true });
  }

  // view is true in the top document; in a frame it is the part of the frame's own window that the screen shows.
  function isOnScreen(el, view) {
    if (!isVisible(el)) return false;
    const part = globalThis.__opticsVisibleRects([el], true)[0];
    if (!part || view === true) return Boolean(part);
    return Math.min(part[2], view[2]) > Math.max(part[0], view[0]) && Math.min(part[3], view[3]) > Math.max(part[1], view[1]);
  }

  function isOffscreen(rect) {
    return rect.bottom < 0 || rect.top > window.innerHeight || rect.right < 0 || rect.left > window.innerWidth;
  }

  function isEnabled(el) {
    if (!el) return false;
    if (el.disabled === true) return false;
    if (el.getAttribute('aria-disabled') === 'true') return false;
    const fieldset = el.closest?.('fieldset[disabled]');
    if (fieldset) return false;
    return true;
  }

  function isChecked(el) {
    if (!el) return false;
    const type = (el.type || '').toLowerCase();
    if (type === 'checkbox' || type === 'radio') return Boolean(el.checked);
    const aria = el.getAttribute('aria-checked');
    if (aria === 'true' || aria === 'false') return aria === 'true';
    return Boolean(el.selected);
  }

  function isPasswordField(el) {
    if (el?.localName !== 'input') return false;
    const type = (el.type || '').toLowerCase();
    const auto = (el.getAttribute('autocomplete') || '').toLowerCase();
    return type === 'password' || auto.includes('password');
  }

  function isTypeable(el) {
    if (!el) return false;
    if (el.isContentEditable) return true;
    const tag = el.localName;
    if (tag === 'textarea' || tag === 'select') return true;
    if (tag === 'input') {
      const type = (el.type || 'text').toLowerCase();
      return !['hidden', 'checkbox', 'radio', 'button', 'submit', 'reset', 'image', 'file'].includes(type);
    }
    const role = (el.getAttribute('role') || '').toLowerCase();
    return role === 'textbox' || role === 'searchbox' || role === 'combobox';
  }

  function isClickable(el) {
    const tag = el.localName;
    if (['a', 'button', 'summary', 'select', 'option', 'label'].includes(tag)) return true;
    if (tag === 'input' && el.type !== 'hidden') return true;
    const role = (el.getAttribute('role') || '').toLowerCase();
    if (['button', 'link', 'tab', 'menuitem', 'option', 'checkbox', 'radio', 'switch', 'combobox'].includes(role)) {
      return true;
    }
    if (el.hasAttribute('onclick')) return true;
    const tabIndex = el.getAttribute('tabindex');
    return tabIndex !== null && Number(tabIndex) >= 0;
  }

  function labelForControl(el) {
    const ariaLabel = el.getAttribute('aria-label');
    if (ariaLabel) return normalizeSpace(ariaLabel);
    const labelledBy = el.getAttribute('aria-labelledby');
    if (labelledBy) {
      const parts = labelledBy.trim().split(/\s+/)
        .map((id) => normalizeSpace(document.getElementById(id)?.innerText || document.getElementById(id)?.textContent || ''))
        .filter(Boolean);
      if (parts.length) return parts.join(' ');
    }
    if (el.labels?.length) {
      const text = [...el.labels].map((lbl) => normalizeSpace(lbl.innerText || lbl.textContent || '')).filter(Boolean).join(' ');
      if (text) return text;
    }
    const wrapping = el.closest?.('label');
    if (wrapping) {
      const text = normalizeSpace(wrapping.innerText || wrapping.textContent || '');
      if (text) return text;
    }
    return '';
  }

  function accessibleText(el) {
    const label = labelForControl(el);
    if (label) return label;
    const placeholder = el.getAttribute('placeholder');
    const title = el.getAttribute('title');
    const alt = el.getAttribute('alt');
    if (el.localName === 'input') {
      const type = (el.type || '').toLowerCase();
      if (['button', 'submit', 'reset'].includes(type) && el.value) return normalizeSpace(el.value);
      return normalizeSpace(placeholder || title || alt || el.name || '');
    }
    const inner = normalizeSpace(el.innerText || el.textContent || '');
    return inner || normalizeSpace(placeholder || title || alt || '');
  }

  function textOrValue(el) {
    if (!el) return '';
    if (el.localName === 'select') {
      const opt = el.selectedOptions?.[0];
      return opt ? normalizeSpace(opt.textContent || opt.value || '') : String(el.value || '');
    }
    if (el.localName === 'input' || el.localName === 'textarea') {
      return String(el.value ?? '');
    }
    return normalizeSpace(el.innerText || el.textContent || '');
  }

  function ensureRef(el) {
    let ref = refByElement.get(el);
    if (!ref) {
      ref = `r${Date.now().toString(36)}-${++refCounter}`;
      refByElement.set(el, ref);
    }
    // pruneRefs drops the entry of a detached element, which the page may attach again.
    if (!elementByRef.has(ref)) elementByRef.set(ref, new WeakRef(el));
    return ref;
  }

  function pruneRefs() {
    for (const [ref, weak] of elementByRef) {
      if (!weak.deref()?.isConnected) elementByRef.delete(ref);
    }
  }

  function isInShadowRoot(el) {
    const root = el.getRootNode?.();
    return Boolean(root && root !== document && root.host);
  }

  function identityCss(el) {
    if (el.id) {
      const sel = `#${CSS.escape(el.id)}`;
      if (queryAllDeep(sel, true).length === 1) return sel;
    }
    for (const attr of ['data-testid', 'data-test', 'data-test-id', 'name']) {
      const val = el.getAttribute(attr);
      if (val) {
        const sel = `${el.localName}[${attr}=${JSON.stringify(val)}]`;
        if (queryAllDeep(sel, true).length === 1) return sel;
      }
    }
    return '';
  }

  function uniqueCss(el) {
    const own = identityCss(el);
    if (own) return own;
    const host = el.getRootNode().host;
    // Like components hold like paths, so the path of an element in a shadow root starts at its host.
    const within = host ? uniqueCss(host) : '';
    if (host && !within) return '';
    // A path is a locator only when the lookup gives this element for it and no other: the short path first,
    // then the whole path, which a like path elsewhere or a second element with the id cannot fit.
    return [pathCss(el, true), pathCss(el, false)]
      .map((path) => (host ? `${within} ${path}` : path))
      .find((css) => {
        const found = queryAllDeep(css, true);
        return found.length === 1 && found[0] === el;
      }) || '';
  }

  function pathCss(el, fromId) {
    const parts = [];
    let node = el;
    for (; node?.nodeType === Node.ELEMENT_NODE && node !== document.body; node = node.parentElement) {
      let part = node.localName;
      if (node.id && fromId) {
        parts.unshift(`#${CSS.escape(node.id)}`);
        break;
      }
      // The top elements of a shadow tree have the shadow root as their parent.
      const parent = node.parentNode;
      if (parent?.children) {
        const siblings = [...parent.children].filter((child) => child.localName === node.localName);
        if (siblings.length > 1) part += `:nth-of-type(${siblings.indexOf(node) + 1})`;
      }
      parts.unshift(part);
    }
    if (node === document.body && !fromId) parts.unshift('body');
    return parts.join(' > ') || el.localName;
  }

  function buildXPath(el) {
    if (isInShadowRoot(el)) return '';
    if (el.id) return `//*[@id=${JSON.stringify(el.id)}]`;
    const parts = [];
    for (let node = el; node?.nodeType === Node.ELEMENT_NODE; node = node.parentElement) {
      const tag = node.localName;
      const parent = node.parentElement;
      if (!parent) {
        parts.unshift(`/${tag}`);
        break;
      }
      const siblings = [...parent.children].filter((child) => child.localName === tag);
      const idx = siblings.length > 1 ? `[${siblings.indexOf(node) + 1}]` : '';
      parts.unshift(`/${tag}${idx}`);
    }
    return parts.join('');
  }

  function describeElement(el) {
    const rect = el.getBoundingClientRect();
    const css = uniqueCss(el);
    const xpath = buildXPath(el);
    const pwd = isPasswordField(el);
    const text = pwd ? accessibleText(el) : (accessibleText(el) || textOrValue(el));
    return {
      ref: ensureRef(el),
      tag: el.localName,
      role: el.getAttribute('role') || '',
      id: el.id || '',
      text: String(text || '').slice(0, 300),
      selector: css,
      xpath,
      loc: css ? `css=${css}` : xpath,
      visible: isVisible(el),
      offscreen: isOffscreen(rect),
      enabled: isEnabled(el),
      checked: isChecked(el),
      password: pwd,
      rect: {
        x: Math.round(rect.x),
        y: Math.round(rect.y),
        width: Math.round(rect.width),
        height: Math.round(rect.height),
      },
    };
  }

  function mostSpecificTextMatches(elements, text, exact) {
    const hits = elements.filter((el) => {
      if (['script', 'style', 'noscript', 'head', 'meta', 'link', 'title'].includes(el.localName)) return false;
      const directText = [...el.childNodes]
        .filter((n) => n.nodeType === Node.TEXT_NODE)
        .map((n) => n.textContent || '')
        .join(' ');
      if (matchText(directText, text, exact)) return true;
      const label = accessibleText(el);
      if (matchText(label, text, exact)) {
        // Avoid matching a big ancestor container when a child matches the exact same text.
        const childMatches = [...el.children].some((child) => matchText(accessibleText(child), text, exact));
        return !childMatches;
      }
      return false;
    });
    // Prefer interactive elements (buttons, links, inputs, labels) over generic containers.
    hits.sort((a, b) => Number(isClickable(b) || isTypeable(b)) - Number(isClickable(a) || isTypeable(a)));
    return hits;
  }

  function attributeQuery(kind, value) {
    if (kind === 'id') return `#${CSS.escape(value)}`;
    if (kind === 'href') return `[href=${JSON.stringify(value)}]`;
    const quoted = JSON.stringify(value);
    return `[data-testid=${quoted}], [data-test=${quoted}], [data-test-id=${quoted}]`;
  }

  const TAG_ROLES = {
    a: 'link', button: 'button', select: 'combobox', textarea: 'textbox', option: 'option', img: 'img',
    h1: 'heading', h2: 'heading', h3: 'heading', h4: 'heading', h5: 'heading', h6: 'heading',
    nav: 'navigation', main: 'main', dialog: 'dialog', ul: 'list', ol: 'list', li: 'listitem', table: 'table', tr: 'row',
  };
  const INPUT_ROLES = {
    text: 'textbox', email: 'textbox', tel: 'textbox', url: 'textbox', search: 'searchbox', number: 'spinbutton',
    range: 'slider', checkbox: 'checkbox', radio: 'radio', button: 'button', submit: 'button', reset: 'button', image: 'button',
  };

  // The role a native element has when it sets none (ARIA in HTML).
  function implicitRole(el) {
    if (el.localName === 'input') return INPUT_ROLES[el.type] || '';
    if (el.localName === 'select' && (el.multiple || el.size > 1)) return 'listbox';
    return TAG_ROLES[el.localName] || '';
  }

  function roleMatches(all, value, exact) {
    const [roleName, namePart] = value.split('[name=');
    const wantedRole = roleName.trim().toLowerCase();
    const wantedName = namePart ? namePart.replace(/\]$/, '').replace(/^["']|["']$/g, '') : '';
    return all.filter((el) => {
      const r = (el.getAttribute('role') || implicitRole(el)).toLowerCase();
      if (r !== wantedRole) return false;
      return !wantedName || matchText(accessibleText(el), wantedName, exact);
    });
  }

  const ATTRIBUTE_KINDS = { placeholder: 'placeholder', alt: 'alt', title: 'title' };

  function firstNonEmpty(passes) {
    for (const pass of passes) {
      const hits = pass();
      if (hits.length) return hits;
    }
    return [];
  }

  function autoPasses(all, value, isExact, keep) {
    return [
      () => keep(all.filter((el) => isTypeable(el) && matchText(labelForControl(el), value, isExact))),
      () => keep(all.filter((el) => matchText(el.getAttribute('placeholder') || '', value, isExact))),
      () => keep(mostSpecificTextMatches(all, value, isExact)),
      () => keep(all.filter((el) => (
        matchText(el.getAttribute('alt') || '', value, isExact)
        || matchText(el.getAttribute('title') || '', value, isExact)
      ))),
    ];
  }

  function labelMatches(all, value, exact, keep) {
    return firstNonEmpty([
      () => keep(all.filter((el) => matchText(labelForControl(el), value, exact))),
      () => keep(all.filter((el) => el.localName === 'label' && matchText(el.innerText || el.textContent || '', value, exact))),
    ]);
  }

  function textQuery(all, kind, value, exact, keep) {
    if (kind === 'role') return keep(roleMatches(all, value, exact));
    if (ATTRIBUTE_KINDS[kind]) return keep(all.filter((el) => matchText(el.getAttribute(ATTRIBUTE_KINDS[kind]) || '', value, exact)));
    if (kind === 'label') return labelMatches(all, value, exact, keep);
    const passes = exact ? [true] : [true, false];
    if (kind === 'text') return firstNonEmpty(passes.map((isExact) => () => keep(mostSpecificTextMatches(all, value, isExact))));
    // Auto / bare text: exact match first, then whole words (unless exact=true).
    return firstNonEmpty(passes.flatMap((isExact) => autoPasses(all, value, isExact, keep)));
  }

  // visibleOnly filters inside each pass, so a hidden exact match cannot hide
  // a visible partial one (responsive pages duplicate their navigation).
  function resolveQuery(query) {
    const kind = query.kind || 'auto';
    const value = String(query.value || '');
    const includeShadow = query.includeShadow !== false;
    const shown = query.onScreen ? (el) => isOnScreen(el, query.onScreen) : isVisible;
    const keep = query.visibleOnly || query.onScreen ? (list) => list.filter(shown) : (list) => list;
    // A selector names its element, so the transparent input of a styled checkbox is found; text is what a user reads.
    const keepNamed = query.visibleOnly && !query.onScreen ? (list) => list.filter(takesSpace) : keep;
    if (kind === 'css') {
      const found = keepNamed(queryAllDeep(value, includeShadow));
      if (found.length || !query.orText) return found;
      return textQuery(allElementsDeep(includeShadow), 'auto', value, Boolean(query.exact), keep);
    }
    if (kind === 'xpath') return keepNamed(evaluateXPath(value));
    if (['id', 'testid', 'href'].includes(kind)) return keepNamed(queryAllDeep(attributeQuery(kind, value), includeShadow));
    return textQuery(allElementsDeep(includeShadow), kind, value, Boolean(query.exact), keep);
  }

  function locateElements(query = {}) {
    pruneRefs();
    const matches = resolveQuery(query);
    const limit = Math.max(1, Number(query.limit) || 50);
    return {
      total: matches.length,
      elements: matches.slice(0, limit).map(describeElement),
    };
  }

  function getPageSource() {
    if (!document.documentElement) return { html: '', title: document.title, url: location.href };
    const clone = document.documentElement.cloneNode(true);
    const live = document.querySelectorAll('input, textarea, option');
    clone.querySelectorAll('input, textarea, option').forEach((copy, idx) => {
      const ctrl = live[idx];
      if (!ctrl) return;
      if (ctrl.tagName === 'OPTION') {
        copy.toggleAttribute('selected', ctrl.selected);
      } else if (ctrl.tagName === 'TEXTAREA') {
        copy.textContent = ctrl.value;
      } else if (ctrl.type === 'checkbox' || ctrl.type === 'radio') {
        copy.toggleAttribute('checked', ctrl.checked);
      } else if (isPasswordField(ctrl) || ctrl.type === 'file') {
        copy.removeAttribute('value');
      } else {
        copy.setAttribute('value', ctrl.value);
      }
    });
    // Light-DOM frames in document order, as window.frames counts them, so a child's index finds its iframe here.
    const iframes = [...document.querySelectorAll('iframe, frame')].map((frame) => Object.fromEntries(
      ['id', 'name', 'src', 'title'].map((name) => [name, frame.getAttribute(name) || '']),
    ));
    return { html: clone.outerHTML, title: document.title, url: location.href, iframes };
  }

  const TOGGLE_ROLES = new Set(['switch', 'checkbox', 'radio', 'menuitemcheckbox', 'menuitemradio']);

  function isToggle(el) {
    if (el.localName === 'input') return el.type === 'checkbox' || el.type === 'radio';
    return TOGGLE_ROLES.has((el.getAttribute('role') || '').toLowerCase());
  }

  // The action names of the screen format that every driver's rows share.
  function actionsFor(el) {
    const acts = [];
    if (isClickable(el)) acts.push('tap');
    if (isToggle(el)) acts.push('toggle');
    if (isTypeable(el) && el.localName !== 'select') acts.push('input');
    return acts;
  }

  const FILTER_TESTS = new Map([
    ['interactive', (el) => isClickable(el) || isTypeable(el)],
    ['buttons', (el) => el.localName === 'button' || (el.getAttribute('role') || '').toLowerCase() === 'button'
      || (el.localName === 'input' && ['button', 'submit', 'reset'].includes(el.type))],
    ['inputs', (el) => isTypeable(el)],
    ['images', (el) => el.localName === 'img' || (el.getAttribute('role') || '').toLowerCase() === 'img' || el.localName === 'svg'],
    ['text', (el) => !isClickable(el) && !isTypeable(el) && Boolean(normalizeSpace(el.innerText || ''))],
  ]);

  function matchesFilter(el, filters) {
    if (!filters?.length || filters.includes('all')) return true;
    return filters.some((f) => FILTER_TESTS.get(f)?.(el) ?? false);
  }

  const SKIPPED_TAGS = new Set(['script', 'style', 'noscript', 'html', 'head', 'body', 'meta', 'link']);

  function directTextOf(el) {
    return [...el.childNodes]
      .filter((n) => n.nodeType === Node.TEXT_NODE)
      .map((n) => normalizeSpace(n.textContent || ''))
      .filter(Boolean)
      .join(' ');
  }

  function wantedByFilter(el, compact, filters, isActionable, isStandaloneText) {
    if (compact) return isActionable || isStandaloneText;
    if (filters?.length) return matchesFilter(el, filters);
    return isActionable || isStandaloneText;
  }

  function elementRow(el, acts, directText) {
    const rect = el.getBoundingClientRect();
    const bounds = {
      x1: Math.round(rect.left),
      y1: Math.round(rect.top),
      x2: Math.round(rect.right),
      y2: Math.round(rect.bottom),
    };
    const pwd = isPasswordField(el);
    const label = acts.length ? (accessibleText(el) || el.localName) : directText;
    const css = uniqueCss(el);
    const xpath = buildXPath(el);
    const extra = {
      class: el.getAttribute('role') || el.localName,
      tag: el.localName,
    };
    if (el.id) extra.id = el.id;
    if (pwd) extra.password = true;
    if (el.getAttribute('name')) extra.name = el.getAttribute('name');
    if (el.getAttribute('type')) extra.type = el.getAttribute('type');

    const row = {
      text: String(label || '').slice(0, 300),
      bounds,
      xpath: xpath || (css && `css=${css}`),
      loc: css ? `css=${css}` : xpath,
      act: acts,
      extra,
    };
    if (isToggle(el)) row.checked = isChecked(el);
    if (isOffscreen(rect)) row.offscreen = true;
    if (pwd) {
      row.filled = Boolean(el.value);
    } else if (isTypeable(el) && el.value) {
      row.value = String(el.value).slice(0, 200);
    }
    return row;
  }

  function getInteractiveElements(options = {}) {
    const compact = Boolean(options.compact);
    const filters = Array.isArray(options.filterConfig) ? options.filterConfig : null;
    const rows = [];
    const seen = new Set();

    for (const el of allElementsDeep(true)) {
      if (!isVisible(el) || SKIPPED_TAGS.has(el.localName)) continue;
      const acts = actionsFor(el);
      const directText = directTextOf(el);
      const isActionable = acts.length > 0;
      const isStandaloneText = !isActionable && Boolean(directText);
      if (!wantedByFilter(el, compact, filters, isActionable, isStandaloneText)) continue;
      if (seen.has(el)) continue;
      seen.add(el);
      rows.push(elementRow(el, acts, directText));
      if (rows.length >= 400) break;
    }
    return {
      title: document.title,
      url: location.href,
      viewport: { width: window.innerWidth, height: window.innerHeight },
      elements: rows,
    };
  }

  function elementForTarget(target) {
    const byRef = target.ref ? elementByRef.get(target.ref)?.deref() : null;
    if (byRef?.isConnected) return byRef;
    if (target.selector) {
      const hit = queryAllDeep(target.selector, true)[0] || null;
      // An element drawn again takes up a handle by its own id or test attribute; a path names whatever stands there now.
      return hit && target.ref && identityCss(hit) !== target.selector ? null : hit;
    }
    // A handle names one element: when that element is gone, its XPath by position names whatever stands there now.
    return !target.ref && target.xpath ? evaluateXPath(target.xpath)[0] || null : null;
  }

  function resolveTargetElement(target) {
    if (!target) {
      if (document.activeElement && document.activeElement !== document.body) return document.activeElement;
      throw bridgeError('not_found', 'No target element and no focused element');
    }
    const found = elementForTarget(target);
    if (found) return found;
    throw bridgeError('element_gone', `Element is no longer attached to the page (${target.selector || target.xpath || target.ref})`);
  }

  function findNearbyField(el) {
    if (isTypeable(el)) return el;
    if (el.localName === 'label' && el.control && isTypeable(el.control)) return el.control;
    const wrapping = el.closest?.('label');
    if (wrapping?.control && isTypeable(wrapping.control)) return wrapping.control;
    const selector = 'input:not([type=hidden]):not([type=checkbox]):not([type=radio]):not([type=button]):not([type=submit]):not([type=reset]):not([type=image]):not([type=file]), textarea, select, [contenteditable=""], [contenteditable="true"], [role=textbox], [role=searchbox]';
    for (let node = el; node; node = node.parentElement) {
      const fields = [...node.querySelectorAll(selector)].filter(isVisible);
      if (fields.length === 1) return fields[0];
      if (fields.length > 1) break;
    }
    return null;
  }

  function setNativeValue(el, value) {
    const proto = Object.getPrototypeOf(el);
    const desc = Object.getOwnPropertyDescriptor(proto, 'value');
    if (desc?.set) {
      desc.set.call(el, value);
    } else {
      el.value = value;
    }
  }

  function selectOptionValue(el, optionText) {
    const wanted = normalizeSpace(optionText).toLowerCase();
    const match = [...el.options].find((opt) => (
      opt.value === optionText
      || normalizeSpace(opt.textContent || '').toLowerCase() === wanted
      || normalizeSpace(opt.label || '').toLowerCase() === wanted
    ));
    if (!match) throw bridgeError('not_found', `Option '${optionText}' not found in <select>`);
    el.selectedIndex = match.index;
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
    return { selected: match.textContent?.trim() || match.value };
  }

  function settle(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  function nextFrame() {
    return new Promise((resolve) => {
      const timer = setTimeout(resolve, 50);
      requestAnimationFrame(() => {
        clearTimeout(timer);
        resolve();
      });
    });
  }

  const sameRect = (a, b) => a.x === b.x && a.y === b.y && a.width === b.width && a.height === b.height;

  // Pages with `scroll-behavior: smooth` (Bootstrap 5) or scroll-linked layout
  // keep moving after scrollIntoView, so read the box once it stops changing.
  async function settledRect(el, scroll = true) {
    if (scroll) el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
    let rect = el.getBoundingClientRect();
    if (!scroll) return rect;
    for (let i = 0; i < SETTLE_FRAMES; i += 1) {
      await nextFrame();
      const next = el.getBoundingClientRect();
      if (sameRect(rect, next)) return next;
      rect = next;
    }
    return rect;
  }

  const isRendered = (el) => el.checkVisibility({ checkVisibilityCSS: true, visibilityProperty: true });

  function blockedReason(el, rect) {
    if (!isEnabled(el)) return 'disabled';
    if (!isRendered(el)) return 'hidden';
    if (rect.width === 0 || rect.height === 0) return 'zero_size';
    return '';
  }

  function visiblePoint(rect) {
    const left = Math.max(rect.left, 0);
    const right = Math.min(rect.right, window.innerWidth);
    const top = Math.max(rect.top, 0);
    const bottom = Math.min(rect.bottom, window.innerHeight);
    if (left >= right || top >= bottom) return null;
    return { x: Math.floor((left + right) / 2), y: Math.floor((top + bottom) / 2) };
  }

  function deepElementFromPoint(x, y) {
    let hit = document.elementFromPoint(x, y);
    while (hit?.shadowRoot) {
      const inner = hit.shadowRoot.elementFromPoint(x, y);
      if (!inner || inner === hit) break;
      hit = inner;
    }
    return hit;
  }

  function composedContains(el, node) {
    for (let current = node; current; current = current.parentNode || current.host) {
      if (current === el) return true;
    }
    return false;
  }

  // A styled checkbox is often a transparent input under its label, and a
  // click on the label reaches the input.
  function receivesPointer(el, hit) {
    if (!hit) return false;
    if (composedContains(el, hit)) return true;
    if (hit.closest?.('label')?.control === el) return true;
    return el.closest?.('label')?.control === hit;
  }

  function shortDescription(el) {
    if (!el) return 'nothing';
    const id = el.id ? `#${el.id}` : '';
    const firstClass = typeof el.className === 'string' ? el.className.trim().split(/\s+/)[0] : '';
    const text = normalizeSpace(el.innerText || el.textContent || '').slice(0, 40);
    const classPart = firstClass ? `.${firstClass}` : '';
    const textPart = text ? ` "${text}"` : '';
    return `${el.localName}${id}${classPart}${textPart}`;
  }

  // A link that wraps onto two lines has two boxes, and the centre of their
  // union can lie on another element.
  function visiblePoints(el, rect) {
    const boxes = Array.from(el.getClientRects());
    return (boxes.length ? boxes : [rect]).map(visiblePoint).filter(Boolean);
  }

  // A styled upload button often lies under a transparent file field, which takes the press.
  const isFileField = (el) => el?.localName === 'input' && el.type === 'file';

  async function actionableAt(el, scroll = true, toFileField = false) {
    const rect = await settledRect(el, scroll);
    const reason = blockedReason(el, rect);
    if (reason) throw bridgeError('not_actionable', `Element ${shortDescription(el)} is ${reason.replace('_', ' ')}`, { reason });
    const points = visiblePoints(el, rect).map((point) => ({ ...point, hit: deepElementFromPoint(point.x, point.y) }));
    if (!points.length) throw bridgeError('not_actionable', `Element ${shortDescription(el)} is outside the viewport`, { reason: 'outside_viewport' });
    const reached = points.find(({ hit }) => receivesPointer(el, hit) || (toFileField && isFileField(hit)));
    if (!reached) {
      const { hit } = points[0];
      throw bridgeError('covered', `Element ${shortDescription(el)} is covered by ${shortDescription(hit)}`, { coveredBy: shortDescription(hit) });
    }
    return reached;
  }

  function pointerSequence(el, point, clickCount) {
    const base = { bubbles: true, cancelable: true, composed: true, view: window, clientX: point.x, clientY: point.y, button: 0, detail: clickCount };
    const pointer = { ...base, pointerId: 1, pointerType: 'mouse', isPrimary: true };
    const { hit } = point;
    hit.dispatchEvent(new PointerEvent('pointerdown', { ...pointer, buttons: 1 }));
    if (hit.dispatchEvent(new MouseEvent('mousedown', { ...base, buttons: 1 }))) el.focus?.({ preventScroll: true });
    hit.dispatchEvent(new PointerEvent('pointerup', { ...pointer, buttons: 0 }));
    hit.dispatchEvent(new MouseEvent('mouseup', { ...base, buttons: 0 }));
    hit.dispatchEvent(new MouseEvent('click', { ...base, buttons: 0 }));
    if (clickCount === 2) hit.dispatchEvent(new MouseEvent('dblclick', { ...base, buttons: 0 }));
  }

  async function clickTarget(target, options = {}) {
    const el = resolveTargetElement(target);
    const point = await actionableAt(el);
    const described = describeElement(el);
    const count = Math.max(1, Number(options.repeat || 1));
    for (let i = 1; i <= count; i += 1) pointerSequence(el, point, i);
    await settle(CLICK_SETTLE_MS);
    return { clicked: true, target: described, page: { title: document.title, url: location.href } };
  }

  async function actionPoint(target, options = {}) {
    const el = resolveTargetElement(target);
    const point = await actionableAt(el, options.scroll !== false, Boolean(options.toFileField));
    return { x: point.x, y: point.y, target: describeElement(el) };
  }

  function editableReason(el) {
    if (!isEnabled(el)) return 'disabled';
    if (el.readOnly) return 'readonly';
    if (!isRendered(el)) return 'hidden';
    return '';
  }

  function editableField(target) {
    const rawEl = resolveTargetElement(target);
    const el = findNearbyField(rawEl);
    if (!el) throw bridgeError('not_actionable', `Element ${shortDescription(rawEl)} is not an editable field`, { reason: 'not_editable' });
    const reason = editableReason(el);
    if (reason) throw bridgeError('not_actionable', `Field ${shortDescription(el)} is ${reason}`, { reason });
    el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
    el.focus?.({ preventScroll: true });
    return el;
  }

  function keyboardEvent(type, key) {
    return new KeyboardEvent(type, { key, bubbles: true, cancelable: true, composed: true });
  }

  // A field of these types reads empty while its text is not a whole value yet ("1." in a number field).
  const PARTIAL_READS_EMPTY = new Set(['number', 'date', 'month', 'week', 'time', 'datetime-local']);

  function typeCharacter(el, value, ch) {
    const allowed = el.dispatchEvent(keyboardEvent('keydown', ch)) && el.dispatchEvent(keyboardEvent('keypress', ch));
    const full = el.maxLength >= 0 && [...value].length >= el.maxLength;
    let next = value;
    if (allowed && !full) {
      next = `${value}${ch}`;
      setNativeValue(el, next);
      el.dispatchEvent(new InputEvent('input', { bubbles: true, composed: true, inputType: 'insertText', data: ch }));
      // The next key adds to what the page made of this one: a mask, or a field that refused the character.
      const made = String(el.value ?? '');
      next = made || !PARTIAL_READS_EMPTY.has(el.type) ? made : next;
    }
    el.dispatchEvent(keyboardEvent('keyup', ch));
    return next;
  }

  function focusedValueField() {
    let active = document.activeElement;
    while (active?.shadowRoot?.activeElement) active = active.shadowRoot.activeElement;
    return active && 'value' in active && isTypeable(active) && active.localName !== 'select' ? active : null;
  }

  // Synthetic key events carry isTrusted=false; sites that check it need
  // trusted_input, which types through CDP instead. Typing follows focus, so
  // one-time-code fields that move focus on input fill like a real keyboard.
  function typeIntoValueField(el, text, replace) {
    let field = el;
    let value = replace ? '' : String(el.value ?? '');
    if (replace && el.value) {
      setNativeValue(el, '');
      el.dispatchEvent(new InputEvent('input', { bubbles: true, composed: true, inputType: 'deleteContentBackward' }));
    }
    for (const ch of text) {
      value = typeCharacter(field, value, ch);
      const focused = focusedValueField();
      if (focused && focused !== field) {
        field.dispatchEvent(new Event('change', { bubbles: true }));
        field = focused;
        value = String(field.value ?? '');
      }
    }
    field.dispatchEvent(new Event('change', { bubbles: true }));
  }

  // focus() puts the caret at the start of a contenteditable; select the end
  // (or everything, to replace) so execCommand edits through the editor's own
  // input handling and fires a single input event.
  function typeIntoEditable(el, text, replace) {
    if (!text && !replace) return;
    const range = document.createRange();
    range.selectNodeContents(el);
    if (!replace) range.collapse(false);
    const selection = window.getSelection();
    selection.removeAllRanges();
    selection.addRange(range);
    if (document.execCommand(text ? 'insertText' : 'delete', false, text)) return; // NOSONAR: no standard replacement inserts text into the focused editable across browsers.
    if (replace) el.textContent = text;
    else el.append(text);
    el.dispatchEvent(new InputEvent('input', { bubbles: true, composed: true, inputType: 'insertText', data: text }));
  }

  function insertText(el, text, replace) {
    if (el.isContentEditable) return typeIntoEditable(el, text, replace);
    if (el.localName === 'select') return selectOptionValue(el, text);
    if ('value' in el) return typeIntoValueField(el, text, replace);
    throw bridgeError('not_actionable', `Field ${shortDescription(el)} has no editable value`, { reason: 'not_editable' });
  }

  async function typeIntoTarget(target, options = {}) {
    const el = editableField(target);
    if (!options.focusOnly) insertText(el, String(options.text ?? ''), Boolean(options.replace));
    await settle(TYPE_SETTLE_MS);
    return { typed: true, target: describeElement(el), page: { title: document.title, url: location.href } };
  }

  function clearTarget(target) {
    const el = editableField(target);
    if (el.isContentEditable) {
      typeIntoEditable(el, '', true);
    } else if ('value' in el) {
      setNativeValue(el, '');
      el.dispatchEvent(new InputEvent('input', { bubbles: true, composed: true, inputType: 'deleteContentBackward' }));
      el.dispatchEvent(new Event('change', { bubbles: true }));
    } else {
      throw bridgeError('not_actionable', `Field ${shortDescription(el)} cannot be cleared`, { reason: 'not_editable' });
    }
    return { cleared: true, target: describeElement(el) };
  }

  function selectOptionTarget(target, optionText) {
    const found = resolveTargetElement(target);
    // A label leads to its select unless the page hides it; a transparent one over a styled box still opens the native list.
    const labelled = found.closest?.('label')?.control;
    const box = labelled?.getBoundingClientRect();
    const shown = box?.width > 0 && box.height > 0 && getComputedStyle(labelled).visibility !== 'hidden';
    const el = [found, shown ? labelled : null].find((field) => field?.localName === 'select');
    if (!el) return { handled: false };
    if (!isEnabled(el)) throw bridgeError('not_actionable', `Select ${shortDescription(el)} is disabled`, { reason: 'disabled' });
    el.scrollIntoView({ block: 'center', inline: 'center', behavior: 'instant' });
    return { handled: true, ...selectOptionValue(el, optionText) };
  }

  function readableText(el) {
    return isPasswordField(el) ? '*'.repeat(String(el.value || '').length) : textOrValue(el);
  }

  function getTextTarget(target) {
    const el = resolveTargetElement(target);
    return { text: readableText(el), masked: isPasswordField(el) };
  }

  function getElementState(target) {
    const el = resolveTargetElement(target);
    const rect = el.getBoundingClientRect();
    return {
      enabled: isEnabled(el),
      checked: isChecked(el),
      visible: isVisible(el),
      text: readableText(el),
      rect: { x: Math.round(rect.x), y: Math.round(rect.y), width: Math.round(rect.width), height: Math.round(rect.height) },
    };
  }

  function scrollPage(options = {}) {
    const dx = Number(options.dx || 0);
    const dy = Number(options.dy || 0);
    if (options.target) {
      const el = resolveTargetElement(options.target);
      el.scrollBy({ left: dx, top: dy, behavior: 'instant' });
      return { scroll: { x: el.scrollLeft, y: el.scrollTop } };
    }
    window.scrollBy({ left: dx, top: dy, behavior: 'instant' });
    return { scroll: { x: window.scrollX, y: window.scrollY } };
  }

  function contentBoxOf(frame) {
    const rect = frame.getBoundingClientRect();
    const style = getComputedStyle(frame);
    // A transform draws the frame at another size than its layout box.
    const scaleX = frame.offsetWidth ? rect.width / frame.offsetWidth : 1;
    const scaleY = frame.offsetHeight ? rect.height / frame.offsetHeight : 1;
    return {
      x: rect.left + (frame.clientLeft + Number.parseFloat(style.paddingLeft)) * scaleX,
      y: rect.top + (frame.clientTop + Number.parseFloat(style.paddingTop)) * scaleY,
      scaleX,
      scaleY,
    };
  }

  const childWindows = (win) => Array.from({ length: win.length }, (_, i) => win[i]);

  // Content scripts cannot map an <iframe> element to its extension frameId,
  // and a postMessage handshake would reach the page's own listeners. Indexed
  // window access works across origins and fires no events, so the child
  // reports its index in parent.frames (-1 inside a shadow tree, which
  // window.frames leaves out).
  function frameIndex() {
    return childWindows(window.parent).indexOf(window);
  }

  function childFrameElement(index) {
    const frames = queryAllDeep('iframe, frame', true);
    if (index >= 0) return frames.find((candidate) => candidate.contentWindow === window[index]);
    const listed = new Set(childWindows(window));
    const unlisted = frames.filter((candidate) => !listed.has(candidate.contentWindow));
    return unlisted.length === 1 ? unlisted[0] : null;
  }

  function childFrameBox(index) {
    const frame = childFrameElement(index);
    if (!frame || !isVisible(frame)) return null;
    return { ...contentBoxOf(frame), css: uniqueCss(frame), shown: globalThis.__opticsVisibleRects([frame], true)[0] };
  }

  function childFrameIndex(query) {
    const frame = resolveQuery(query).find((el) => el.localName === 'iframe' || el.localName === 'frame');
    return frame ? childWindows(window).indexOf(frame.contentWindow) : -1;
  }

  // The point of a framed element in this document, where a pointer reaches the frame.
  function pointThroughFrame(index, point) {
    const frame = childFrameElement(index);
    if (!frame || !isVisible(frame)) return null;
    const box = contentBoxOf(frame);
    const at = { x: box.x + point.x * box.scaleX, y: box.y + point.y * box.scaleY };
    const hit = deepElementFromPoint(at.x, at.y);
    if (!hit) throw bridgeError('not_actionable', `Frame ${shortDescription(frame)} is outside the viewport`, { reason: 'outside_viewport' });
    if (hit !== frame) throw bridgeError('covered', `Frame ${shortDescription(frame)} is covered by ${shortDescription(hit)}`, { coveredBy: shortDescription(hit) });
    return at;
  }

  function readPopupDom() {
    return typeof globalThis.__opticsReadPopupDom === 'function' ? globalThis.__opticsReadPopupDom(POPUP_MARKER) : null;
  }

  function waitUntilIdle(options = {}) {
    const idleMs = Math.max(50, Math.min(5000, Number(options.idleMs ?? 300)));
    const timeoutMs = Math.max(200, Math.min(30000, Number(options.timeoutMs ?? 3000)));
    return new Promise((resolve) => {
      const startedAt = Date.now();
      let lastMutation = Date.now();
      const observer = new MutationObserver(() => {
        lastMutation = Date.now();
      });
      const done = (idle) => {
        observer.disconnect();
        clearInterval(timer);
        resolve({ idle, readyState: document.readyState, waitedMs: Date.now() - startedAt });
      };
      if (document.documentElement) {
        observer.observe(document.documentElement, { childList: true, subtree: true, attributes: true, characterData: true });
      }
      const timer = setInterval(() => {
        const ready = document.readyState === 'interactive' || document.readyState === 'complete';
        if (ready && Date.now() - lastMutation >= idleMs) done(true);
        else if (Date.now() - startedAt >= timeoutMs) done(false);
      }, 100);
    });
  }

  globalThis.__opticsChromeBridge = {
    version: BRIDGE_VERSION,
    alive,
    bridgeInfo,
    historyBack,
    locateElements,
    getPageSource,
    getInteractiveElements,
    clickTarget,
    actionPoint,
    typeIntoTarget,
    clearTarget,
    selectOptionTarget,
    getTextTarget,
    getElementState,
    scrollPage,
    frameIndex,
    childFrameBox,
    pointThroughFrame,
    childFrameIndex,
    readPopupDom,
    waitUntilIdle,
  };
})();
