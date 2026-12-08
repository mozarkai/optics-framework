import copy
import re
import time
from collections.abc import Callable
from itertools import combinations
from typing import Optional, Any, Tuple, List, Dict
from lxml import etree  # type: ignore

from optics_framework.common.logging_config import internal_logger
from optics_framework.common.elementsource_interface import ElementSourceInterface
from optics_framework.common.error import ElementNotFound, OpticsError, Code
from optics_framework.common import utils
from optics_framework.common.page_masking import mask_passwords, masked_page
from optics_framework.common.xpath_index import XPathIndex


PLAYWRIGHT_NOT_INITIALISED_MSG = (
    "Playwright driver is not initialized for PlaywrightPageSource."
)

# Compact web inspector (get_interactive_elements(compact=True)). HTML carries no
# clickable/editable attributes, so actionable nodes are inferred from tag/role/type.
WEB_TAP_TAGS = frozenset({"button", "summary", "label"})
WEB_TAP_ROLES = frozenset({
    "button", "link", "menuitem", "tab", "option", "checkbox", "radio", "switch",
    "menuitemcheckbox", "menuitemradio", "treeitem", "combobox", "slider", "spinbutton",
})
WEB_TOGGLE_INPUT_TYPES = frozenset({"checkbox", "radio"})
WEB_TOGGLE_ROLES = frozenset({"switch", "checkbox", "radio", "menuitemcheckbox", "menuitemradio"})
WEB_TEXT_INPUT_ROLES = frozenset({"textbox", "searchbox"})
WEB_TEXT_INPUT_TYPES = frozenset({
    "text", "search", "email", "password", "tel", "url", "number",
    "date", "datetime-local", "month", "time", "week",
})
WEB_SKIP_TAGS = frozenset(
    {"script", "style", "meta", "link", "title", "head", "noscript", "template"}
)
WEB_MEDIA_TAGS = frozenset({"img", "svg", "canvas", "video", "audio", "iframe"})
WEB_INLINE_TAGS = frozenset({
    "a", "abbr", "b", "bdi", "bdo", "br", "cite", "code", "data", "dfn", "em", "i", "kbd",
    "mark", "q", "s", "samp", "small", "span", "strong", "sub", "sup", "time", "u", "var", "wbr",
}) | WEB_MEDIA_TAGS | WEB_SKIP_TAGS
WEB_TEST_ATTRS = ("data-testid", "data-test", "data-test-id", "data-qa", "data-cy")
WEB_COMPACT_LABEL_MAX_CHARS = 120

# What page.content() returns, with each open shadow root written into its host as a
# <template shadowrootmode>, since Playwright's css locators reach into them.
PAGE_HTML_JS = r"""
() => {
    const doctype = document.doctype ? new XMLSerializer().serializeToString(document.doctype) : '';
    const html = document.documentElement;
    if (!html) return doctype;
    const roots = [];
    const collect = (root) => {
        for (const el of root.querySelectorAll('*')) {
            if (el.shadowRoot) {
                roots.push(el.shadowRoot);
                collect(el.shadowRoot);
            }
        }
    };
    collect(document);
    if (!roots.length || typeof html.getHTML !== 'function') return doctype + html.outerHTML;
    const quote = (value) => value.replace(/&/g, '&amp;').replace(/"/g, '&quot;');
    const attrs = Array.from(html.attributes, (a) => ` ${a.name}="${quote(a.value)}"`).join('');
    return `${doctype}<html${attrs}>${html.getHTML({ shadowRoots: roots })}</html>`;
}
"""

# The element at a path of the parsed page. document.evaluate cannot enter a shadow root, so a path through
# one is walked step by step, the root taking its <template> place as the first child of its host. up() is a
# node's parent, or its host at the top of a shadow root.
NODE_AT_JS = r"""
    const up = (node) => node.parentElement || node.getRootNode().host || null;
    const nodeAt = (xp) => {
        // Only a path from the root can cross into a shadow root; '//' ones are attribute xpaths.
        if (xp.startsWith('//') || !/\/template(\[\d+\])?\//.test(xp)) {
            return document.evaluate(xp, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue;
        }
        let node = document;
        for (const step of xp.split('/').slice(1)) {
            const [, tag, nth] = step.match(/^([^[\]]+)(?:\[(\d+)\])?$/) || [];
            if (!tag || !node) return null;
            const kids = [...(node.shadowRoot ? [node.shadowRoot] : []), ...node.children];
            const named = (kid) => (kid instanceof ShadowRoot ? 'template' : kid.localName.toLowerCase()) === tag;
            node = kids.filter(named)[(Number(nth) || 1) - 1];
        }
        return node instanceof Element ? node : null;
    };
"""

# Approximates Playwright's bounding_box() "not visible" -> null contract, which page JavaScript cannot reach.
BOUNDS_JS = r"""
(xpaths) => {""" + NODE_AT_JS + r"""
    const vv = window.visualViewport;
    const view = vv
        ? [vv.offsetTop, vv.offsetLeft, vv.offsetTop + vv.height, vv.offsetLeft + vv.width]
        : [0, 0, window.innerHeight, window.innerWidth];
    // [left, top, right, bottom] of the part inside every clipping ancestor and the viewport, or null.
    const shownPart = (el, rect) => {
        let [top, left, bottom, right] = [rect.top, rect.left, rect.bottom, rect.right];
        // A slotted node is laid out inside its slot, so the clip walk starts there.
        for (let node = el.assignedSlot || up(el); node; node = node.assignedSlot || up(node)) {
            if (window.getComputedStyle(node).overflow === 'visible') continue;
            const clip = node.getBoundingClientRect();
            [top, left] = [Math.max(top, clip.top), Math.max(left, clip.left)];
            [bottom, right] = [Math.min(bottom, clip.bottom), Math.min(right, clip.right)];
        }
        [top, left] = [Math.max(top, view[0]), Math.max(left, view[1])];
        [bottom, right] = [Math.min(bottom, view[2]), Math.min(right, view[3])];
        return bottom > top && right > left ? [left, top, right, bottom] : null;
    };
    // What a form control holds now; a password only says that it is filled.
    const holds = (el) => {
        const type = (el.type || '').toLowerCase();
        const aria = el.getAttribute('aria-checked');
        if (type === 'checkbox' || type === 'radio') return {checked: !!el.checked};
        if (aria === 'true' || aria === 'false') return {checked: aria === 'true'};
        if (el.tagName === 'SELECT') {
            const option = el.selectedOptions[0];
            return option ? {value: option.text.trim().slice(0, 80)} : {};
        }
        if ((el.tagName !== 'INPUT' && el.tagName !== 'TEXTAREA') || !el.value) return {};
        const auto = (el.getAttribute('autocomplete') || '').toLowerCase();
        return type === 'password' || auto.includes('password') ? {filled: true} : {value: String(el.value).slice(0, 2000)};
    };
    return xpaths.map((xp) => {
        if (!xp) return null;
        try {
            const el = nodeAt(xp);
            if (!el) return null;
            const rect = el.getBoundingClientRect();
            if (!rect || rect.width <= 0 || rect.height <= 0) return null;
            const style = window.getComputedStyle(el);
            if (style.visibility === 'hidden' || style.display === 'none') return null;
            const part = shownPart(el, rect);
            return {
                x: rect.x, y: rect.y, width: rect.width, height: rect.height,
                offscreen: !part,
                part,
                pointer: style.cursor === 'pointer',
                ...holds(el),
            };
        } catch (e) {
            return null;
        }
    });
}
"""

# Per xpath: a locator matching only that node, or null. Rungs run most durable first.
SUGGEST_LOCATORS_JS = r"""
(xpaths) => {""" + NODE_AT_JS + r"""
    const TEST_ATTRS = ['data-testid', 'data-test', 'data-test-id', 'data-qa', 'data-cy'];
    const NAMING_ATTRS = ['name', 'placeholder', 'aria-label', 'title', 'alt'];
    const TEXT_ATTRS = new Set(['aria-label', 'title', 'alt']);
    const STATE_CLASS = /^(is-|has-)?(active|selected|current|open|closed|disabled|hidden|focus(ed)?|hover|checked|expanded|collapsed|show(n)?|visible|loading)$/i;
    const HEADINGS = new Set(['h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'legend', 'caption', 'th', 'dt', 'label']);
    const MAX_TEXT = 80;
    const MAX_ANCESTORS = 5;
    const MAX_LANDMARKS = 3;
    const norm = (s) => (s || '').replace(/[ \t\r\n]+/g, ' ').trim();
    const hasDigit = (v) => /\d/.test(v);
    const generatedName = (v) => !/^[A-Za-z_-][\w-]*$/.test(v) || /\d{3,}/.test(v)
        || (v.match(/[0-9a-f]{6,}/gi) || []).some((run) => /\d/.test(run) && /[a-f]/i.test(run));
    const cssQuote = (v) => '"' + v.replace(/\\/g, '\\\\').replace(/"/g, '\\"') + '"';
    const xpQuote = (v) => {
        if (!v.includes("'")) return "'" + v + "'";
        if (!v.includes('"')) return '"' + v + '"';
        return 'concat(' + v.split("'").map((part) => "'" + part + "'").join(`, "'", `) + ')';
    };
    const cssMatches = (sel, root) => {
        try { return (root || document).querySelectorAll(sel); } catch (e) { return []; }
    };
    const xpMatches = (xp, root) => {
        try {
            const hits = document.evaluate(xp, root || document, null, XPathResult.ORDERED_NODE_SNAPSHOT_TYPE, null);
            return Array.from({ length: hits.snapshotLength }, (_, i) => hits.snapshotItem(i));
        } catch (e) {
            return [];
        }
    };
    const only = (hits, el) => hits.length === 1 && hits[0] === el;
    // Text steps for `tag` holding `text`: the exact text and, when it holds digits, its leading words.
    const textSteps = (tag, text) => {
        if (!text || text.length > MAX_TEXT) return [];
        const exact = { css: null, xp: `${tag}[normalize-space()=${xpQuote(text)}]`, digits: hasDigit(text) };
        if (!exact.digits) return [exact];
        const lead = text.slice(0, text.search(/\d/)).trim();
        if (!/\p{L}{2}/u.test(lead)) return [exact];
        return [{ css: null, xp: `${tag}[starts-with(normalize-space(), ${xpQuote(lead)})]`, digits: false }, exact];
    };
    // One step names an element on its own: {css, xp, digits}; css is null for text steps.
    const steps = (el, withText) => {
        const tag = el.tagName.toLowerCase();
        const out = [];
        for (const attr of TEST_ATTRS) {
            const v = el.getAttribute(attr);
            if (v) out.push({ css: `[${attr}=${cssQuote(v)}]`, xp: `*[@${attr}=${xpQuote(v)}]`, digits: hasDigit(v) });
        }
        if (el.id && !generatedName(el.id)) out.push({ css: '#' + el.id, xp: `*[@id=${xpQuote(el.id)}]`, digits: false });
        for (const attr of NAMING_ATTRS) {
            const v = el.getAttribute(attr);
            if (v) {
                out.push({
                    css: `${tag}[${attr}=${cssQuote(v)}]`, xp: `${tag}[@${attr}=${xpQuote(v)}]`,
                    digits: TEXT_ATTRS.has(attr) && hasDigit(v),
                });
            }
        }
        const href = tag === 'a' && el.getAttribute('href');
        if (href) out.push({ css: `a[href=${cssQuote(href)}]`, xp: `a[@href=${xpQuote(href)}]`, digits: false });
        if (withText) out.push(...textSteps(tag, norm(el.textContent)));
        for (const name of el.classList) {
            if (generatedName(name) || STATE_CLASS.test(name)) continue;
            out.push({
                css: `${tag}.${name}`,
                xp: `${tag}[contains(concat(' ', normalize-space(@class), ' '), ' ${name} ')]`,
                digits: false,
            });
        }
        return out;
    };
    const render = (cssParts, xpParts) => cssParts.every((part) => part !== null)
        ? 'css=' + cssParts.join(' ')
        : 'xpath=//' + xpParts.join('//');
    // Playwright's css also matches inside open shadow roots, so with any on the page a css candidate
    // must be unique across all of them.
    const unique = (cssParts, xpParts, el) => {
        if (!cssParts.every((part) => part !== null)) return only(xpMatches('//' + xpParts.join('//')), el);
        if (allScopes().length === 1) return only(cssMatches(cssParts.join(' ')), el);
        return deepOnly(cssParts.at(-1), el, cssParts.length > 1 ? inside(cssParts[0]) : undefined);
    };
    // Text leaves inside an ancestor that can tell it apart: headings first, in page order.
    const landmarks = (ancestor, el) => {
        const leaves = [];
        for (const node of ancestor.querySelectorAll('*')) {
            if (node.children.length || el.contains(node) || node.contains(el)) continue;
            const text = norm(node.textContent);
            if (text && text.length <= MAX_TEXT) leaves.push({ node, text });
        }
        leaves.sort((a, b) => HEADINGS.has(b.node.tagName.toLowerCase()) - HEADINGS.has(a.node.tagName.toLowerCase()));
        return leaves.slice(0, MAX_LANDMARKS).flatMap(({ node, text }) => textSteps(node.tagName.toLowerCase(), text).map(
            (step) => ({ css: null, xp: `${ancestor.tagName.toLowerCase()}[.//${step.xp}]`, digits: step.digits })
        ));
    };
    const ancestors = (el) => {
        const out = [];
        for (let node = el.parentElement; node && node !== document.body && node !== document.documentElement
            && out.length < MAX_ANCESTORS; node = node.parentElement) out.push(node);
        return out;
    };
    const structural = (el) => {
        const parts = [];
        for (let node = el; node && node.nodeType === 1; node = node.parentElement) {
            if (node !== el && node.id && !generatedName(node.id) && unique(['#' + node.id], [null], node)) {
                parts.unshift('#' + node.id);
            } else {
                const tag = node.tagName.toLowerCase();
                const parent = node.parentElement;
                const same = parent ? Array.from(parent.children).filter((c) => c.tagName === node.tagName) : [node];
                parts.unshift(same.length > 1 ? `${tag}:nth-of-type(${same.indexOf(node) + 1})` : tag);
            }
            const sel = parts.join(' > ');
            if (allScopes().length === 1 ? only(cssMatches(sel), el) : deepOnly(parts.at(-1), el, childOf(parts))) {
                return 'css=' + sel;
            }
        }
        return null;
    };
    const suggest = (el) => {
        const own = steps(el, true);
        const relative = [...own, { css: el.tagName.toLowerCase(), xp: el.tagName.toLowerCase(), digits: false }];
        for (const digits of [false, true]) {
            for (const step of own) {
                if (step.digits === digits && unique([step.css], [step.xp], el)) return render([step.css], [step.xp]);
            }
            for (const ancestor of ancestors(el)) {
                const inside = relative.filter((step) => step.digits <= digits && (step.css
                    ? only(cssMatches(':scope ' + step.css, ancestor), el)
                    : only(xpMatches('.//' + step.xp, ancestor), el)));
                if (!inside.length) continue;
                for (const anchor of [...steps(ancestor, false), ...landmarks(ancestor, el)]) {
                    if (anchor.digits > digits || !unique([anchor.css], [anchor.xp], ancestor)) continue;
                    for (const step of inside) {
                        if (unique([anchor.css, step.css], [anchor.xp, step.xp], el)) {
                            return render([anchor.css, step.css], [anchor.xp, step.xp]);
                        }
                    }
                }
            }
        }
        return structural(el);
    };
    // Playwright's css pierces open shadow roots and its xpath does not, so an element in a shadow root
    // gets css only, unique across every root; a descendant or child step may cross into a host's root.
    let scopes = null;
    const allScopes = () => {
        if (scopes) return scopes;
        scopes = [document];
        for (let i = 0; i < scopes.length; i++) {
            for (const node of scopes[i].querySelectorAll('*')) if (node.shadowRoot) scopes.push(node.shadowRoot);
        }
        return scopes;
    };
    const deepOnly = (sel, el, fits = () => true) => {
        const hits = allScopes().flatMap((scope) => Array.from(cssMatches(sel, scope))).filter(fits);
        return hits.length === 1 && hits[0] === el;
    };
    const inside = (sel) => (node) => {
        for (let a = up(node); a; a = up(a)) if (a.matches(sel)) return true;
        return false;
    };
    const childOf = (parts) => (node) => parts.slice(0, -1).reverse().every((part) => (node = up(node)) && node.matches(part));
    const shadowStructural = (el) => {
        const parts = [];
        for (let node = el; node; node = up(node)) {
            if (node !== el && node.id && !generatedName(node.id) && deepOnly('#' + node.id, node)) {
                parts.unshift('#' + node.id);
            } else {
                const same = Array.from((node.parentElement || node.parentNode).children).filter((c) => c.tagName === node.tagName);
                parts.unshift(same.length > 1 ? `${node.localName}:nth-of-type(${same.indexOf(node) + 1})` : node.localName);
            }
            if (deepOnly(parts.at(-1), el, childOf(parts))) return 'css=' + parts.join(' > ');
        }
        return null;
    };
    const suggestInShadow = (el) => {
        const own = steps(el, false).concat({ css: el.localName, digits: false }).filter((step) => step.css);
        for (const digits of [false, true]) {
            for (const step of own) if (step.digits === digits && deepOnly(step.css, el)) return 'css=' + step.css;
            for (let host = el.getRootNode().host; host; host = host.getRootNode().host) {
                for (const anchor of [...steps(host, false), { css: host.localName, digits: false }]) {
                    if (anchor.digits > digits || !deepOnly(anchor.css, host)) continue;
                    for (const step of own) {
                        if (step.digits <= digits && deepOnly(step.css, el, inside(anchor.css))) return `css=${anchor.css} ${step.css}`;
                    }
                }
            }
        }
        return shadowStructural(el);
    };
    return xpaths.map((xp) => {
        if (!xp) return null;
        try {
            const el = nodeAt(xp);
            if (!el) return null;
            return el.getRootNode() instanceof ShadowRoot ? suggestInShadow(el) : suggest(el);
        } catch (e) {
            return null;
        }
    });
}
"""

# The locator of the iframe element it is run on, worked out in that same call so it can only name that iframe.
_IFRAME_LOCATOR_JS = """el => {
    const steps = [];
    for (let n = el; n && n.nodeType === 1; n = n.parentElement) {
        let i = 1;
        for (let p = n.previousElementSibling; p; p = p.previousElementSibling) i += p.tagName === n.tagName;
        steps.unshift(`${n.tagName.toLowerCase()}[${i}]`);
    }
    const path = '/' + steps.join('/');
    return (""" + SUGGEST_LOCATORS_JS + """)([path])[0] || 'xpath=' + path;
}"""


# A <template>'s content is not in the live document, so its iframes are not counted there either.
_FRAME_NODES = "//iframe[not(ancestor::template)] | //frame[not(ancestor::template)]"


def read_frames(driver: Any, page: Any) -> List[Tuple[Any, Any]]:
    """Each child frame of ``page`` that shows, parents first, with its parsed document; one that detaches is left out."""
    from playwright.async_api import Error as PlaywrightError  # here, so AppiumWeb can import this module without playwright
    from optics_framework.engines.drivers import playwright_locator
    read = []
    for shown in driver.run(playwright_locator.shown_frames(page)):
        try:
            tree = etree.HTML(driver.run(shown.frame.content()))
        except PlaywrightError as e:
            if playwright_locator.Playwright.is_dead_session_error(e):
                raise
            internal_logger.debug("[PlaywrightPageSource] Skipping a frame that went away: %s", e)
            continue
        if tree is not None:
            read.append((shown, tree))
    return read


def _on_page(view: Any, rect: Dict[str, Any]) -> Dict[str, Any]:
    """A ``BOUNDS_JS`` rect from a frame moved onto the page, off screen unless its shown part meets where the frame
    shows. Placed before ``_rect_to_bounds`` rounds it, so a scaled frame's bounds stay within a pixel."""
    left, top, right, bottom = view.on_page(rect["x"], rect["y"], rect["x"] + rect["width"], rect["y"] + rect["height"])
    placed = {"x": left, "y": top, "width": right - left, "height": bottom - top}
    return rect | placed | {"offscreen": not view.shows(rect.get("part"))}


# HTML parsers read an iframe's content as text, so a frame's document goes in this element right after its iframe.
FRAME_DOCUMENT_TAG = "optics-frame"


def html_with_frames(page: Any, tree: Any, frames: List[Tuple[Any, Any]]) -> str:
    """The page's HTML with each frame's body in an ``<optics-frame>`` right after the iframe that shows it."""
    documents = {page.main_frame: copy.deepcopy(tree)} | {shown.frame: copy.deepcopy(doc) for shown, doc in frames}
    # Iframe nodes are listed before any frame is put inside one, so the indexes stay those of each document.
    slots = {frame: doc.xpath(_FRAME_NODES) for frame, doc in documents.items()}
    for shown, _ in frames:
        nodes = slots.get(shown.parent, [])
        # The page can change between the parse and the frame read; nest a document only in the iframe it came from.
        # An iframe added or removed changes the count, which identical attributes alone would not show.
        node = nodes[shown.index] if len(nodes) == shown.count and 0 <= shown.index < len(nodes) else None
        if node is not None and all((node.get(key) or "") == value for key, value in shown.attrs.items()):
            holder = etree.Element(FRAME_DOCUMENT_TAG)
            # The body, not the head: a frame's title does not show on the page.
            holder.extend(documents[shown.frame].xpath("body | frameset") or [documents[shown.frame]])
            holder.tail, node.tail = node.tail, None
            node.addnext(holder)
    return etree.tostring(documents[page.main_frame], method="html", encoding="unicode")


_WEB_UNIQUE_ATTRIBUTES = ("id", "data-testid", "data-test", "data-qa", "data-cy", "data-automation", "name")
_WEB_PAIR_ATTRIBUTES = (*_WEB_UNIQUE_ATTRIBUTES, "aria-label", "placeholder", "title", "alt", "role", "type")
_WEB_MAYBE_UNIQUE_ATTRIBUTES = ("aria-label", "placeholder", "title", "alt", "role", "type", "class")
_SIMPLE_XPATH_ATTRIBUTES = ("id", "data-testid", "name")
_XML_SPACE = re.compile(r"[ \t\r\n]+")


def _is_xpath_name(tag: Any) -> bool:
    return isinstance(tag, str) and tag.replace("-", "_").replace(".", "_").isidentifier()


def _class_tokens(node: etree.Element) -> List[str]:
    return [token for token in _XML_SPACE.split(node.get("class") or "") if token]


def _light_text(node: etree.Element) -> str:
    """``node``'s text as a browser xpath reads it: what the open shadow roots inside it hold is left out."""
    if not node.xpath(".//template[@shadowrootmode]"):
        return "".join(node.itertext())
    text = node.text or ""
    for child in node:
        if isinstance(child.tag, str) and not _is_shadow_root(child):
            text += _light_text(child)
        text += child.tail or ""
    return text


def _normalized_text(node: etree.Element) -> Tuple[str]:
    return (_XML_SPACE.sub(" ", _light_text(node)).strip(" \t\r\n"),)


def _has_word(text: str) -> bool:
    # Punctuation alone ("|", "(") is layout, not something to read or assert on.
    return any(ch.isalnum() for ch in text)


def _own_text(node: etree.Element) -> str:
    return (node.text or "") + "".join(child.tail or "" for child in node)


def _is_shadow_root(node: etree.Element) -> bool:
    return node.tag == "template" and node.get("shadowrootmode") is not None


def _tree_of(node: etree.Element) -> Optional[etree.Element]:
    """The <template> of the shadow root that holds ``node``, or None in the document."""
    return next((parent for parent in node.iterancestors() if _is_shadow_root(parent)), None)


def _in_tree(node: etree.Element):
    """``node``'s ancestors in its own tree: the shadow root's <template> ends them."""
    for parent in node.iterancestors():
        if _is_shadow_root(parent):
            return
        yield parent


class WebDomInspector:
    """lxml-side half of the web element sources; :meth:`_inspect_nodes` is the only browser round trip."""

    tree: Any = None

    def _inspect_nodes(
        self, xpaths: List[Optional[str]], locate: List[Optional[str]]
    ) -> Tuple[Optional[List[Optional[Dict[str, Any]]]], List[Optional[str]]]:
        """Rects for ``xpaths`` (``None`` if the batch failed) and a locator per aligned ``locate`` entry."""
        raise NotImplementedError

    def _web_interactive_elements(self, filter_config: Optional[List[str]], compact: bool) -> List[Dict]:
        if self.tree is None:
            return []
        if compact:
            return self._extract_compact_web_interactives()
        nodes = [(node, self._compact_web_candidate(node)) for node in self.tree.xpath(".//*")]
        # Unfiltered, list what the compact view does, not every wrapper.
        if filter_config:
            nodes = [(node, candidate) for node, candidate in nodes if self._should_include_element(node, filter_config)]
        else:
            nodes = [(node, candidate) for node, candidate in nodes if candidate is not None]
        xpaths = [self._build_simple_xpath(node) for node, _ in nodes]
        # Locating every node would be slow, so only the useful ones get a loc.
        locate = [xp if candidate is not None else None for (_, candidate), xp in zip(nodes, xpaths)]
        rects, locators = self._inspect_nodes(xpaths, locate)
        if rects is None:
            # No bounds means every element would be dropped below anyway; keep the
            # pre-batching "no elements this pass" result for this best-effort list.
            return []
        entries = (
            self._web_entry(node, rect, locator, None if filter_config else candidate[0])
            for (node, candidate), rect, locator in zip(nodes, rects, locators)
        )
        return [entry for entry in entries if entry is not None]

    def _web_entry(
        self, node: etree.Element, rect: Optional[Dict[str, Any]], locator: Optional[str], label: Optional[str]
    ) -> Optional[Dict[str, Any]]:
        bounds = self._rect_to_bounds(rect)
        if not bounds:
            return None

        text, used_key = (label, None) if label else self._extract_display_text(node)
        if not text:
            # If no text-like attribute, use tag name
            text, used_key = node.tag, None

        # An xpath cannot enter a shadow root, so a shadow element's only locator is its css one.
        xpath = (locator or "") if _tree_of(node) is not None else self.get_xpath(node)
        extra = self._build_extra_metadata(node.attrib, used_key, node.tag)

        entry = {"text": text, "bounds": bounds, "xpath": xpath, "extra": extra}
        if locator:
            entry["loc"] = locator
        if rect.get("offscreen"):
            entry["offscreen"] = True
        return entry

    def _try_inner_text(self, node: etree.Element) -> Tuple[Optional[str], Optional[str]]:
        """The node's descendant text, as a stand-in for the browser's innerText."""
        text = " ".join("".join(node.itertext()).split())
        return (text, "innerText") if text else (None, None)

    @staticmethod
    def _rect_to_bounds(rect: Optional[Dict[str, float]]) -> Optional[Dict[str, int]]:
        """Convert a ``{x,y,width,height}`` rect (or ``None``) into ``{x1,y1,x2,y2}``."""
        if not rect:
            return None
        try:
            x1 = int(rect["x"])
            y1 = int(rect["y"])
            x2 = int(rect["x"] + rect["width"])
            y2 = int(rect["y"] + rect["height"])
        except (KeyError, TypeError, ValueError):
            return None
        return {"x1": x1, "y1": y1, "x2": x2, "y2": y2}

    def _xpath_index(self, node: etree.Element) -> XPathIndex:
        """The uniqueness index of ``node``'s document, built once per parsed tree."""
        root = node.getroottree().getroot()
        cache = getattr(self, "_xpath_index_cache", None)
        if cache is None or cache[0] is not root:
            # Light-DOM xpaths are numbered among light-DOM nodes: document.evaluate cannot see shadow ones.
            shadow = {node for root_ in root.iter("template") if _is_shadow_root(root_) for node in root_.iter()}
            cache = self._xpath_index_cache = (root, XPathIndex(root, _WEB_PAIR_ATTRIBUTES, skip=shadow))
        return cache[1]

    def _build_hierarchical_xpath(self, node: etree.Element) -> str:
        """Absolute tag path, indexed among same-tag siblings; ancestors' paths are memoised."""
        index = self._xpath_index(node)
        chain = []
        current = node
        while current is not None and current not in index.xpath_cache:
            chain.append(current)
            current = current.getparent()
        path = index.xpath_cache[current] if current is not None else ""
        for item in reversed(chain):
            position = index.sibling_position(item)
            path += f"/{item.tag}" if position is None else f"/{item.tag}[{position}]"
            index.xpath_cache[item] = path
        return path

    def _build_simple_xpath(self, node: etree.Element) -> Optional[str]:
        """XPath the browser measures bounds with: a unique id, data-testid or name, else the node's path."""
        if node is None or not hasattr(node, "tag"):
            return None
        if _tree_of(node) is not None:
            return self._build_hierarchical_xpath(node)  # an attribute xpath cannot reach into a shadow root
        index = self._xpath_index(node)
        for attr in _SIMPLE_XPATH_ATTRIBUTES:
            value = node.attrib.get(attr)
            if value and len(index.matches(node.tag, ((attr, value),))) == 1:
                return f"//{node.tag}[@{attr}={utils.xpath_literal(value)}]"
        return self._build_hierarchical_xpath(node)

    def _try_text_content(self, node: etree.Element) -> Tuple[Optional[str], Optional[str]]:
        """
        Try to extract text from node text content or tail.

        :param node: Element node
        :return: Tuple of (text_value, attribute_used) or (None, None)
        """
        text_content = node.text
        if text_content and text_content.strip():
            return text_content.strip(), "text"

        if node.tail and node.tail.strip():
            return node.tail.strip(), "tail"

        return None, None

    def _try_attribute_text(self, attrs: dict, attr_name: str, key: str) -> Tuple[Optional[str], Optional[str]]:
        """
        Try to extract text from a specific attribute.

        :param attrs: Element attributes
        :param attr_name: Attribute name to check
        :param key: Key name to return
        :return: Tuple of (text_value, attribute_used) or (None, None)
        """
        value = attrs.get(attr_name, "").strip()
        if value:
            return value, key
        return None, None

    def _try_class_text(self, attrs: dict) -> Tuple[Optional[str], Optional[str]]:
        """
        Try to extract text from class attribute (last resort).

        :param attrs: Element attributes
        :return: Tuple of (text_value, attribute_used) or (None, None)
        """
        class_name = attrs.get("class", "").strip()
        if class_name:
            first_class = class_name.split()[0]
            if first_class:
                return first_class, "class"
        return None, None

    def _extract_display_text(self, node: etree.Element) -> Tuple[Optional[str], Optional[str]]:
        """
        Extract display text from a web element.

        Priority order:
        1. Text content from lxml element (fastest)
        2. aria-label
        3. title
        4. alt (for images)
        5. placeholder (for inputs)
        6. innerText (see :meth:`_try_inner_text`)
        7. id
        8. class (last resort)

        Returns:
            Tuple of (text_value, attribute_used)
        """
        attrs = node.attrib or {}

        # Try text content from lxml element first (fastest)
        text, key = self._try_text_content(node)
        if text:
            return text, key

        # Try attributes in priority order
        for attr_name, key_name in [("aria-label", "aria-label"), ("title", "title"),
                                     ("alt", "alt"), ("placeholder", "placeholder")]:
            text, key = self._try_attribute_text(attrs, attr_name, key_name)
            if text:
                return text, key

        text, key = self._try_inner_text(node)
        if text:
            return text, key

        # Try id
        text, key = self._try_attribute_text(attrs, "id", "id")
        if text:
            return text, key

        # Try class (last resort)
        return self._try_class_text(attrs)

    # ---------------------------------------------------------
    # Compact extraction helpers (get_interactive_elements(compact=True))
    # ---------------------------------------------------------

    def _web_is_hidden(self, node: etree.Element) -> bool:
        """Cheap hidden/disabled checks; CSS-driven hiding is caught by the bounds probe."""
        attrs = node.attrib or {}
        if attrs.get("hidden") is not None or (attrs.get("aria-hidden") or "").lower() == "true":
            return True
        if (node.tag or "").lower() == "input" and (attrs.get("type") or "").lower() == "hidden":
            return True
        style = (attrs.get("style") or "").lower().replace(" ", "")
        return "display:none" in style or "visibility:hidden" in style

    def _is_web_toggle(self, node: etree.Element) -> bool:
        tag = (node.tag or "").lower()
        attrs = node.attrib or {}
        role = (attrs.get("role") or "").lower()
        return (
            (tag == "input" and (attrs.get("type") or "").lower() in WEB_TOGGLE_INPUT_TYPES)
            or role in WEB_TOGGLE_ROLES
        )

    def _is_web_disabled(self, node: etree.Element) -> bool:
        """Native disabled or an ARIA widget marked non-operable."""
        attrs = node.attrib or {}
        return "disabled" in attrs or (attrs.get("aria-disabled") or "").lower() == "true"

    @staticmethod
    def _is_web_text_input(tag: str, attrs: Any, role: str) -> bool:
        input_type = (attrs.get("type") or "").lower()
        contenteditable = attrs.get("contenteditable")
        return (
            (tag == "input" and (not input_type or input_type in WEB_TEXT_INPUT_TYPES))
            or tag == "textarea"
            or (contenteditable is not None and contenteditable.lower() != "false")
            or role in WEB_TEXT_INPUT_ROLES
        )

    def _web_element_actions(self, node: etree.Element) -> List[str]:
        """Interactions a web node affords: tap/toggle/input (empty => none).

        Inferred from tag/role/type because HTML has none of UiAutomator2's action
        attributes. Scroll-only elements have no static signal and stay unclassified.
        """
        if self._web_is_hidden(node) or self._is_web_disabled(node):
            return []
        tag = (node.tag or "").lower()
        attrs = node.attrib or {}
        role = (attrs.get("role") or "").lower()
        text_input = self._is_web_text_input(tag, attrs, role)
        clickable = (
            tag in WEB_TAP_TAGS
            or (tag == "a" and attrs.get("href"))
            or role in WEB_TAP_ROLES
            or "onclick" in attrs
            or tag in ("input", "select")
            or text_input
        )
        actions: List[str] = []
        if clickable:
            actions.append("tap")
        if self._is_web_toggle(node):
            actions.append("toggle")
        if text_input:
            actions.append("input")
        return actions

    def _web_own_label(self, node: etree.Element) -> str:
        """The node's own visible text, else its accessibility-ish attributes."""
        text = (node.text or "").strip()
        if text:
            return text
        attrs = node.attrib or {}
        for key in ("aria-label", "title", "alt", "placeholder", "value"):
            if key == "value" and (self._is_web_toggle(node) or utils.is_password_field(attrs)):
                continue  # a checkbox/radio value is a form payload and a password value a secret, not a label
            val = (attrs.get(key) or "").strip()
            if val:
                return val
        return self._label_for(node)

    def _labels_by_target(self) -> dict[tuple[Any, str], str]:
        """Label text by its tree and ``for`` id: an id names a field only in its own document or shadow root."""
        cache = getattr(self, "_label_cache", None)
        if cache is None or cache[0] is not self.tree:
            labels: dict[tuple[Any, str], str] = {}
            for label in self.tree.iter("label") if self.tree is not None else ():
                target = label.attrib.get("for")
                if target and (_tree_of(label), target) not in labels:
                    labels[(_tree_of(label), target)] = " ".join("".join(label.itertext()).split())
            cache = self._label_cache = (self.tree, labels)
        return cache[1]

    def _label_for(self, node: etree.Element) -> str:
        named = self._labels_by_target().get((_tree_of(node), node.attrib.get("id") or ""), "")
        if named or (node.tag or "").lower() not in ("input", "select", "textarea"):
            return named
        wrapper = next((parent for parent in _in_tree(node) if parent.tag == "label"), None)
        if wrapper is not None:
            return " ".join("".join(wrapper.itertext()).split())
        # A bare checkbox or radio button is named by the text right after it.
        return " ".join((node.tail or "").split()) if self._is_web_toggle(node) else ""

    def _web_folded_label(self, node: etree.Element) -> str:
        # An attribute label wins when the node has no direct text of its own; otherwise
        # fold in direct text, descendant text and inline tails.
        if not (node.text or "").strip():
            own = self._web_own_label(node)
            if own:
                return own[:WEB_COMPACT_LABEL_MAX_CHARS]
        parts: List[str] = []
        self._collect_web_text(node, parts)
        return " ".join(dict.fromkeys(parts))[:WEB_COMPACT_LABEL_MAX_CHARS]

    def _collect_web_text(self, node: etree.Element, parts: List[str]) -> None:
        # node.text is only the text before the first child and each child's tail is the
        # text after it, so both are needed to keep "Save <b>Changes</b> now" whole.
        # Nested actionable subtrees are not descended into.
        text = self._web_own_label(node)
        if text:
            parts.append(text)
        for child in node:
            if (
                isinstance(child.tag, str)
                and child.tag.lower() not in WEB_SKIP_TAGS
                and not self._web_element_actions(child)
            ):
                self._collect_web_text(child, parts)
            if child.tail and child.tail.strip():
                parts.append(child.tail.strip())

    def _web_folds_text(self, node: etree.Element) -> bool:
        return bool(self._web_element_actions(node))

    def _has_web_folding_ancestor(self, node: etree.Element) -> bool:
        return any(self._web_folds_text(parent) for parent in _in_tree(node))

    def _has_actionable_web_descendant(self, node: etree.Element) -> bool:
        return any(self._web_element_actions(child) for child in node.iterdescendants(etree.Element))

    def _compact_web_entry(
        self, node: etree.Element, label: str, actions: List[str], bounds: Dict,
        locator: str | None = None, offscreen: bool = False,
    ) -> Dict:
        extra = {"class": (node.tag or "").lower()}
        rid = node.attrib.get("id")
        if rid:
            extra["resource-id"] = rid
        if extra["class"] == "input" and utils.is_password_field(node.attrib):
            extra["password"] = True
        entry = {"text": label, "bounds": bounds, "act": actions, "extra": extra}
        if locator:
            entry["loc"] = locator
        if offscreen:
            entry["offscreen"] = True
        return entry

    def _compact_web_candidate(
        self, node: etree.Element
    ) -> Optional[Tuple[str, List[str]]]:
        """``(label, actions)`` for a node worth reporting, or ``None`` to drop it.

        Deliberately bounds-free so every kept node can be resolved in one batched
        lookup rather than a browser round trip each.
        """
        if not isinstance(node.tag, str) or node.tag.lower() in WEB_SKIP_TAGS:
            return None
        if self._web_is_hidden(node):
            return None
        actions = self._web_element_actions(node)
        if actions:
            label = self._web_folded_label(node)
            # An empty-labelled wrapper around another actionable element (a div around
            # its button) is noise; the inner element carries the label.
            if not label and self._has_actionable_web_descendant(node):
                return None
        else:
            if self._has_web_folding_ancestor(node) or (
                self._has_web_line_ancestor(node) and not self._is_web_media(node)
            ):
                return None
            label = self._web_reading(node)
            if label is None:
                return None
        return label, actions

    def _web_reading(self, node: etree.Element) -> Optional[str]:
        """What a non-actionable node shows a reader, or ``None`` when it is only layout.

        Media stays even unnamed; a wrapper named only by aria-label/title/test id stays when nothing inside is a row.
        """
        own = _own_text(node)
        if _has_word(own):
            text = self._web_line_text(node) if self._is_web_line(node) else own
            return " ".join(text.split())[:WEB_COMPACT_LABEL_MAX_CHARS]
        attrs = node.attrib or {}
        named = next((attrs[key].strip() for key in ("aria-label", "title", "alt") if (attrs.get(key) or "").strip()), "")
        if self._is_web_media(node):
            return named
        if len(node) == 0 and _has_word(label := self._web_own_label(node)):
            return label
        if (named or any(attrs.get(key) for key in WEB_TEST_ATTRS)) and not self._has_web_content_descendant(node):
            return named
        return None

    @staticmethod
    def _is_web_media(node: etree.Element) -> bool:
        return node.tag.lower() in WEB_MEDIA_TAGS or ((node.attrib or {}).get("role") or "").lower() == "img"

    def _is_web_line(self, node: etree.Element) -> bool:
        """Words with only inline markup inside, so the node reads as one line of text."""
        return _has_word(_own_text(node)) and all(
            not isinstance(child.tag, str) or child.tag.lower() in WEB_INLINE_TAGS for child in node
        )

    def _web_line_text(self, node: etree.Element) -> str:
        parts = [node.text or ""]
        for child in node:
            if isinstance(child.tag, str) and child.tag.lower() not in WEB_SKIP_TAGS and not self._web_is_hidden(child):
                parts.append(self._web_line_text(child))
            parts.append(child.tail or "")
        return " ".join(parts)

    def _has_web_line_ancestor(self, node: etree.Element) -> bool:
        return any(self._is_web_line(parent) for parent in _in_tree(node))

    def _has_web_content_descendant(self, node: etree.Element) -> bool:
        for child in node.iterdescendants(etree.Element):
            if child.tag.lower() in WEB_SKIP_TAGS:
                continue
            if child.tag.lower() in WEB_MEDIA_TAGS or _has_word(_own_text(child)) or self._web_element_actions(child):
                return True
        return False

    def _extract_compact_web_interactives(self) -> List[Dict]:
        # Actionable elements (folded labels) + standalone visible text; drops the rest.
        # Candidates are chosen first so one batched lookup covers all of their bounds.
        candidates = [
            (node, candidate)
            for node in self.tree.iter()
            if (candidate := self._compact_web_candidate(node)) is not None
        ]
        xpaths = [self._build_simple_xpath(node) for node, _ in candidates]
        rects, locators = self._inspect_nodes(xpaths, xpaths)
        if rects is None:
            # Every entry needs bounds, so a failed batch would collapse to an empty list
            # indistinguishable from a genuinely empty screen. Consumers such as the live
            # NL agent fall back to page source on "unavailable" but not on "empty", so
            # surface the failure instead of swallowing it.
            raise OpticsError(
                Code.E0202,
                message="Batched bounds lookup failed; compact elements unavailable.",
            )
        entries = []
        for (node, (label, actions)), rect, locator in zip(candidates, rects, locators):
            bounds = self._rect_to_bounds(rect)
            if bounds:
                # A click handler added by script leaves no attribute; the hand cursor a person sees is the sign.
                if rect.get("pointer") and "tap" not in actions and not self._is_web_disabled(node):
                    actions = ["tap", *actions]
                entry = self._compact_web_entry(node, label, actions, bounds, locator, bool(rect.get("offscreen")))
                entries.append(entry | {key: rect[key] for key in ("value", "checked", "filled") if key in rect})
        return entries

    def _check_filter_type(self, node: etree.Element, filter_type: str) -> bool:
        """
        Check if element matches a specific filter type.

        :param node: Element node
        :param filter_type: Filter type to check
        :return: True if element matches filter type
        """
        filter_checks = {
            "interactive": self._is_probably_interactive,
            "buttons": self._is_button,
            "inputs": self._is_input,
            "images": self._is_image,
            "text": self._is_text,
        }
        check_func = filter_checks.get(filter_type)
        return check_func(node) if check_func else False

    def _should_include_element(self, node: etree.Element, filter_config: Optional[List[str]]) -> bool:
        """
        Determine if an element should be included based on filter_config.

        Args:
            node: The XML element node
            filter_config: Optional list of filter types

        Returns:
            True if element should be included, False otherwise
        """
        # Default behavior: show all elements when filter_config is None or empty
        if not filter_config or len(filter_config) == 0:
            return True

        # If "all" is in filter_config, show all elements
        if "all" in filter_config:
            return True

        # Check each filter type
        for filter_type in filter_config:
            if self._check_filter_type(node, filter_type):
                return True

        return False

    def _is_button(self, node: etree.Element) -> bool:
        """Check if element is a button."""
        tag = node.tag or ""
        attrs = node.attrib or {}

        # HTML button tag
        if tag.lower() == "button":
            return True

        # Elements with role="button"
        if attrs.get("role", "").lower() == "button":
            return True

        # Links that act as buttons (common pattern)
        if tag.lower() == "a" and (
            attrs.get("role", "").lower() == "button" or
            "button" in attrs.get("class", "").lower()
        ):
            return True

        return False

    def _is_input(self, node: etree.Element) -> bool:
        """Check if element is an input/text field."""
        tag = node.tag or ""

        # HTML input elements
        input_tags = ["input", "textarea", "select"]
        return tag.lower() in input_tags

    def _is_image(self, node: etree.Element) -> bool:
        """Check if element is an image."""
        tag = node.tag or ""
        attrs = node.attrib or {}

        # HTML img tag
        if tag.lower() == "img":
            return True

        # Elements with role="img"
        if attrs.get("role", "").lower() == "img":
            return True

        return False

    def _is_text(self, node: etree.Element) -> bool:
        """Check if element is a text element (non-input)."""
        tag = node.tag or ""
        attrs = node.attrib or {}

        # Exclude inputs
        if self._is_input(node):
            return False

        # Text-containing tags
        text_tags = ["p", "span", "div", "h1", "h2", "h3", "h4", "h5", "h6",
                     "label", "li", "td", "th", "a", "strong", "em", "b", "i"]

        if tag.lower() in text_tags:
            # Check if it has text content or aria-label
            text_content = attrs.get("aria-label", "").strip()
            if text_content:
                return True
            # If it's a text tag, assume it might have text (will be checked via innerText)
            return True

        return False

    def _is_probably_interactive(self, node: etree.Element) -> bool:
        """
        Check if element is probably interactive (clickable, enabled, etc.).
        """
        tag = node.tag or ""
        attrs = node.attrib or {}

        # Buttons are interactive
        if self._is_button(node):
            return True

        # Links are interactive
        if tag.lower() == "a" and attrs.get("href"):
            return True

        # Inputs are interactive
        if self._is_input(node):
            return True

        # Elements with onclick handlers
        if "onclick" in attrs or attrs.get("onclick"):
            return True

        # Elements with role="button" or role="link"
        role = attrs.get("role", "").lower()
        if role in ["button", "link", "menuitem", "tab"]:
            return True

        # Elements with tabindex (usually interactive)
        if "tabindex" in attrs:
            try:
                tabindex = int(attrs.get("tabindex", "0"))
                if tabindex >= 0:  # Non-negative tabindex means focusable
                    return True
            except ValueError as e:
                internal_logger.debug(f"Invalid tabindex value: {e}")

        return False

    def _probe(self, node: etree.Element, xpath: str, lookup: Callable[[XPathIndex], List[Any]]) -> Optional[str]:
        """``xpath`` when it matches one node, ``(xpath)[n]`` naming ``node`` among several, else None."""
        if not _is_xpath_name(node.tag):
            return None
        index = self._xpath_index(node)
        matches = lookup(index)
        if not matches:
            return None
        if len(matches) == 1:
            return xpath
        return f"({xpath})[{index.position_of(matches, node) + 1}]"

    def _attribute_xpath(self, node: etree.Element, attr: str) -> Optional[str]:
        value = node.attrib.get(attr)
        tag = node.tag
        if not value:
            return None
        if attr == "class":
            tokens = value.split()
            if not tokens:
                return None
            token = tokens[0]
            literal = utils.xpath_literal(f" {token} ")
            xpath = f"//{tag}[contains(concat(' ', normalize-space(@class), ' '), {literal})]"
            return self._probe(node, xpath, lambda index: index.derived_matches(tag, "class", token, _class_tokens))
        xpath = f"//{tag}[@{attr}={utils.xpath_literal(value)}]"
        return self._probe(node, xpath, lambda index: index.matches(tag, ((attr, value),)))

    def _attribute_pair_xpath(self, node: etree.Element, a1: str, a2: str) -> Optional[str]:
        v1, v2 = node.attrib.get(a1), node.attrib.get(a2)
        if not v1 or not v2:
            return None
        tag = node.tag
        xpath = f"//{tag}[@{a1}={utils.xpath_literal(v1)} and @{a2}={utils.xpath_literal(v2)}]"
        return self._probe(node, xpath, lambda index: index.matches(tag, ((a1, v1), (a2, v2))))

    def _text_xpath(self, node: etree.Element) -> Optional[str]:
        raw = _light_text(node).strip()
        # Long or multi-line text makes a noisy selector.
        if not raw or len(raw) > 80 or "\n" in raw:
            return None
        (text,) = _normalized_text(node)
        tag = node.tag
        xpath = f"//{tag}[normalize-space(.)={utils.xpath_literal(text)}]"
        return self._probe(node, xpath, lambda index: index.derived_matches(tag, "text", text, _normalized_text))

    def get_xpath(self, node: etree.Element) -> str:
        """Locator for ``node``: stable attributes, attribute pairs, short text, softer attributes, then its path."""
        if node is None or not hasattr(node, "tag"):
            return ""
        return next(filter(None, self._xpath_candidates(node)), None) or self._build_hierarchical_xpath(node)

    def _xpath_candidates(self, node: etree.Element):
        for attr in _WEB_UNIQUE_ATTRIBUTES:
            yield self._attribute_xpath(node, attr)
        for a1, a2 in combinations(_WEB_PAIR_ATTRIBUTES, 2):
            yield self._attribute_pair_xpath(node, a1, a2)
        yield self._text_xpath(node)
        for attr in _WEB_MAYBE_UNIQUE_ATTRIBUTES:
            yield self._attribute_xpath(node, attr)

    def _build_extra_metadata(self, attrs: dict, used_key: Optional[str], tag: str) -> dict:
        """
        Build metadata dictionary with element attributes.

        Args:
            attrs: Element attributes dictionary
            used_key: The attribute key used for text extraction (to exclude from extra)
            tag: Element tag name

        Returns:
            Dictionary with metadata
        """
        extra = {
            k: v
            for k, v in attrs.items()
            if k != used_key and v and (isinstance(v, str) and v.lower() != "false" or not isinstance(v, str))
        }

        # Keep common fields explicitly
        extra["tag"] = tag
        extra["class"] = attrs.get("class")
        extra["id"] = attrs.get("id")
        extra["role"] = attrs.get("role")
        extra["type"] = attrs.get("type")  # For input elements
        extra["href"] = attrs.get("href")  # For links

        return extra


class PlaywrightPageSource(ElementSourceInterface, WebDomInspector):
    """
    Playwright Page Source Element Source
    """
    REQUIRED_DRIVER_TYPE = "playwright"

    def __init__(self, driver: Optional[Any] = None):
        # 🔑 DO NOT validate here
        self.driver = driver
        self.page = None
        self.tree = None
        self.root = None
        self._frames: List[Tuple[Any, Any]] = []
        self._shown = None  # the ShownFrame being inspected; None for the top document

    # ---------------------------------------------------------
    # Internal helpers
    # ---------------------------------------------------------

    def _require_page(self):
        internal_logger.debug(
            "[PlaywrightPageSource] driver=%s | has_page_attr=%s | page=%s",
            self.driver,
            hasattr(self.driver, "page") if self.driver else False,
            getattr(self.driver, "page", None) if self.driver else None
        )

        # 🔴 Driver not injected
        if self.driver is None:
            raise OpticsError(
                Code.E0101,
                message=(
                    "Playwright driver is not injected into PlaywrightPageSource. "
                    "Session may not be initialized."
                )
            )

        # 🔴 Driver exists but page attribute missing
        if not hasattr(self.driver, "page"):
            raise OpticsError(
                Code.E0101,
                message=(
                    "Playwright driver does not expose 'page'. "
                    "Invalid driver implementation or setup."
                )
            )

        # 🔴 Page attribute exists but page not yet created
        if self.driver.page is None:
            raise OpticsError(
                Code.E0101,
                message=(
                    "Playwright page is not initialized yet. "
                    "Ensure launch_app() completed before using element sources."
                )
            )

        self.page = self.driver.page
        return self.page

    # ---------------------------------------------------------
    # Required interface methods
    # ---------------------------------------------------------

    def capture(self):
        internal_logger.exception(
            "PlaywrightPageSource does not support screen capture."
        )
        raise NotImplementedError(
            "PlaywrightPageSource does not support screen capture."
        )

    def get_page_source(self) -> Tuple[str, str]:
        """
        Returns full DOM HTML and timestamp.
        Returns:
            Tuple[str, str]: (page_source, timestamp)
        """
        page = self._require_page()
        self.driver.wait_for_page_settled()
        timestamp = utils.get_timestamp()

        html: str = self.driver.run(page.evaluate(PAGE_HTML_JS))
        internal_logger.debug(
            "[PlaywrightPageSource] Page source fetched, length=%d",
            len(html)
        )
        self.tree, html = masked_page(html)
        self.root = self.tree
        self._frames = read_frames(self.driver, page) if self.tree is not None else []
        for _, document in self._frames:
            mask_passwords(document)
        if self._frames:
            html = html_with_frames(page, self.tree, self._frames)
        return html, str(timestamp)

    def get_interactive_elements(self, filter_config: Optional[List[str]] = None, compact: bool = False) -> List[Dict]:
        """
        Cross-platform element extraction for web pages.

        Args:
            filter_config: Optional list of filter types. Valid values:
                - "all": Show all elements (default when None or empty)
                - "interactive": Only interactive elements
                - "buttons": Only button elements
                - "inputs": Only input/text field elements
                - "images": Only image elements
                - "text": Only text elements
                Can be combined: ["buttons", "inputs"]
            compact: When True, ignore filter_config and return only actionable
                elements (labels folded in from descendants, with an ``act`` list)
                plus standalone visible text (``act: []``), shaped for the Verifier's
                compact projection.

        Returns:
            List of dictionaries with keys: text, bounds, xpath, extra. In compact
            mode each dict carries ``act`` instead of ``xpath``.
        """
        # Ensure page source is fetched and parsed
        self.get_page_source()  # Returns (html, timestamp); updates self.tree

        if self.tree is None:
            internal_logger.error("[PlaywrightPageSource] Tree is None, cannot extract elements")
            return []

        page, top = self.page, self.tree
        entries = self._web_interactive_elements(filter_config, compact)
        prefixes = {page.main_frame: ""}
        try:
            for shown, tree in self._frames:
                prefix = self._frame_prefix(shown, prefixes)
                if prefix is None:
                    continue  # its rows would pass for top-document rows
                prefixes[shown.frame] = prefix
                self.tree, self._shown = tree, shown
                entries += self._frame_elements(prefixes[shown.frame], filter_config, compact)
        finally:
            self.tree, self._shown = top, None
        return entries

    def _frame_elements(self, prefix: str, filter_config: Optional[List[str]], compact: bool) -> List[Dict]:
        """The elements of the frame being inspected, located through their iframe; ``_inspect_nodes`` places them."""
        try:
            entries = self._web_interactive_elements(filter_config, compact)
        except OpticsError as e:
            internal_logger.debug("[PlaywrightPageSource] Skipping a frame whose bounds lookup failed: %s", e)
            return []
        for entry in entries:
            if entry.get("loc"):
                entry["loc"] = prefix + entry["loc"]
            # An xpath is only unique in its own document; callers compare rows by it and act on it without a loc.
            if prefix and entry.get("xpath"):
                entry["xpath"] = f"{prefix}xpath={entry['xpath']}"
        return entries

    def _frame_prefix(self, shown: Any, prefixes: Dict[Any, str]) -> Optional[str]:
        """``frame=<iframe locator> >> `` steps from the top document to ``shown``, or ``None`` when they cannot be built.

        The locator is worked out on the iframe element that holds the frame, not from the parsed tree or an earlier
        read, so an iframe added since cannot shift it onto another frame. A frame whose ancestor or iframe has gone
        gets none.
        """
        from optics_framework.engines.drivers import playwright_locator
        if shown.parent not in prefixes:
            return None
        locator = self.driver.run(playwright_locator.on_iframe(shown.frame, _IFRAME_LOCATOR_JS))
        if locator is None:
            return None
        return f"{prefixes[shown.parent]}{playwright_locator.FRAME_PREFIX}{locator}{playwright_locator.FRAME_SEPARATOR}"

    # ---------------------------------------------------------
    # Browser side of the shared web inspector
    # ---------------------------------------------------------

    def _inspect_nodes(
        self, xpaths: List[Optional[str]], locate: List[Optional[str]]
    ) -> Tuple[Optional[List[Optional[Dict[str, Any]]]], List[Optional[str]]]:
        document = self._shown.frame if self._shown else self._require_page()
        rects = self._resolve_bounds_batch(document, xpaths)
        if rects is not None and self._shown is not None:
            rects = [_on_page(self._shown.view, rect) if rect else rect for rect in rects]
        if rects is None or not any(locate):
            return rects, [None] * len(xpaths)
        return rects, self._suggest_locators(document, locate)

    def _resolve_bounds_batch(
        self, page: Any, xpaths: List[Optional[str]]
    ) -> Optional[List[Optional[Dict[str, float]]]]:
        """Resolve bounding rects for every candidate xpath in one round trip.

        ``None`` means the batch lookup itself failed: ``page.evaluate`` raised or
        returned a malformed payload. That is deliberately distinct from a list of
        per-element ``None``s, which just means no candidate had visible bounds.
        """
        if not xpaths:
            return []
        try:
            rects = self.driver.run(page.evaluate(BOUNDS_JS, xpaths))
        except Exception as e:
            # The batch call itself failed (e.g. page mid-navigation). Falling back to one
            # evaluate() per node here would reintroduce the exact per-node round-trip cost
            # this batching exists to avoid.
            internal_logger.debug(
                f"[PlaywrightPageSource] Batched bounds lookup failed: {e}"
            )
            return None
        if not isinstance(rects, list) or len(rects) != len(xpaths):
            internal_logger.debug(
                "[PlaywrightPageSource] Batched bounds lookup returned a malformed payload"
            )
            return None
        return rects

    def _try_inner_text(self, node: etree.Element) -> Tuple[Optional[str], Optional[str]]:
        """
        Try to get innerText via Playwright (slower, but more accurate).

        :param node: Element node
        :return: Tuple of (text_value, attribute_used) or (None, None)
        """
        if _tree_of(node) is not None:
            return super()._try_inner_text(node)  # Playwright's xpath cannot enter a shadow root
        document = self._shown.frame if self._shown else self._require_page()
        try:
            xpath = self._build_simple_xpath(node)
            if not xpath:
                return None, None

            locator = document.locator(f"xpath={xpath}")
            count = self.driver.run(locator.count())
            if count > 0:
                inner_text = self.driver.run(locator.first.inner_text())
                if inner_text and inner_text.strip():
                    return inner_text.strip(), "innerText"
        except Exception as e:
            internal_logger.debug(f"Failed to get innerText via Playwright: {e}")

        return None, None

    def _suggest_locators(self, page: Any, xpaths: list[str | None]) -> list[str | None]:
        try:
            return list(self.driver.run(page.evaluate(SUGGEST_LOCATORS_JS, xpaths)))
        except Exception as e:
            internal_logger.debug("[PlaywrightPageSource] Locator suggestions failed: %s", e)
            return [None] * len(xpaths)

    # ---------------------------------------------------------
    # Element location
    # ---------------------------------------------------------

    def _resolve_optics_element(self, element: str) -> tuple[str, str]:
        """
        Resolve Optics element name to selector.

        :param element: Original element string
        :return: Tuple of (original_element, resolved_element)
        """
        original_element = element

        if hasattr(self.driver, "optics") and self.driver.optics:
            resolved = self.driver.optics.get_element_value(element)
            if resolved:
                element = resolved[0]
                internal_logger.debug(
                    "[PlaywrightLocate] Resolved element '%s' → '%s'",
                    original_element, element
                )
            else:
                internal_logger.debug(
                    "[PlaywrightLocate] Using raw selector '%s'",
                    element
                )

        return original_element, element

    def _strict_element_match(self) -> bool:
        """Whether project config requests exact-only matching (Config.strict_element_match).

        Governs both locate and presence/assert checks so the two stay uniform -- see
        assert_elements. Defaults False (fuzzy) when the config chain is unavailable.
        """
        try:
            return bool(self.driver.event_sdk.config_handler.config.strict_element_match)
        except AttributeError:
            return False

    def locate(self, element: str, index: Optional[int] = None) -> Any:
        """Locate without waiting; PlaywrightFindElement is the source that waits."""
        self._require_page()

        original_element, element = self._resolve_optics_element(element)
        from optics_framework.engines.drivers import playwright_locator  # here, so AppiumWeb can import this module without playwright
        try:
            return playwright_locator.find(
                self.driver, element, index=int(index or 0), exact=self._strict_element_match()
            )
        except Exception as e:
            internal_logger.error(
                "[PlaywrightLocate] Error locating element '%s' (resolved='%s')",
                original_element,
                element,
                exc_info=True
            )
            raise ElementNotFound(original_element, cause=e) from e

    def count(self, element: str) -> Optional[int]:
        self._require_page()
        if utils.determine_element_type(element) == "Image":
            return None
        _, resolved = self._resolve_optics_element(element)
        from optics_framework.engines.drivers import playwright_locator
        return playwright_locator.count(self.driver, resolved, exact=self._strict_element_match())

    # ---------------------------------------------------------
    # Assertions
    # ---------------------------------------------------------

    def _check_single_element_presence(self, element: str) -> bool:
        from optics_framework.engines.drivers import playwright_locator
        try:
            return playwright_locator.is_present(self.driver, element, exact=self._strict_element_match())
        except Exception as e:
            internal_logger.debug(
                "[PlaywrightPageSource] Error checking '%s': %s",
                element, str(e)
            )
            return False

    def check_elements(self, elements: list[str], visible: bool = False) -> list[bool]:
        self._require_page()
        return [self._check_single_element_presence(element) for element in elements]

    def _check_elements_batch(self, elements: List[str], rule: str) -> Tuple[bool, List[bool]]:
        """
        Check a batch of elements and return results.

        :param elements: List of element selectors
        :param rule: Assertion rule ("any" or "all")
        :return: Tuple of (should_return_early, results_list)
        """
        results = []
        for element in elements:
            found = self._check_single_element_presence(element)
            results.append(found)

            if rule == "any" and found:
                return True, results

        if rule == "all" and all(results):
            return True, results

        return False, results

    def assert_elements(self, elements, timeout=30, rule="any"):
        """
        Assert the presence of elements on the current page (Playwright).

        Args:
            elements (list | str): List of selectors or single selector
            timeout (int): Max wait time in seconds
            rule (str): "any" or "all"

        Returns:
            (bool, str): (status, timestamp)
        """
        if rule not in ("any", "all"):
            raise OpticsError(Code.E0403, message="Invalid rule. Use 'any' or 'all'.")

        if isinstance(elements, str):
            elements = [elements]

        # Ensure driver is initialized before entering the loop (OpticsError propagates if not)
        self._require_page()

        start_time = time.time()

        internal_logger.info(
            "[PlaywrightPageSource] Asserting elements=%s rule=%s timeout=%ss",
            elements, rule, timeout
        )

        while time.time() - start_time < timeout:
            should_return, _ = self._check_elements_batch(elements, rule)
            if should_return:
                return True, utils.get_timestamp()

            time.sleep(0.3)

        internal_logger.warning(
            "[PlaywrightPageSource] Timeout reached. rule=%s elements=%s",
            rule, elements
        )
        raise TimeoutError(
            f"Timeout reached: Elements not found based on rule '{rule}': {elements}"
        )

    # ---------------------------------------------------------
    # Element bounds
    # ---------------------------------------------------------

    # Null inside an iframe, whose viewport coordinates lack the frame's offset on the page.
    # Kept here rather than shared with PlaywrightFindElement: that module imports this one.
    _RECT_SCRIPT = """els => {
    if (!els.length) return [];
    if (window !== window.top) return null;
    const r = els[0].getBoundingClientRect();
    return [r.x, r.y, r.width, r.height];
}"""

    def get_element_bboxes(
        self, elements: List[str]
    ) -> List[Optional[Tuple[Tuple[int, int], Tuple[int, int]]]]:
        """Return a bounding box for each of ``elements``, None where one cannot be read."""
        self._require_page()
        from optics_framework.engines.drivers import playwright_locator  # here, so AppiumWeb can import this module without playwright
        boxes: List[Optional[Tuple[Tuple[int, int], Tuple[int, int]]]] = []
        for element in elements:
            try:
                _, resolved = self._resolve_optics_element(element)
                handle = playwright_locator.find(
                    self.driver, resolved, exact=self._strict_element_match()
                )
                # Inside the loop: a frame that detaches after find() costs its own box, not the whole list.
                box = self.get_bbox_for_element(handle)
            except Exception as e:
                internal_logger.debug(
                    "[PlaywrightPageSource] No bounds for '%s': %s", element, e
                )
                boxes.append(None)
                continue
            boxes.append(box)
        return boxes

    def get_bbox_for_element(
        self, element: Any
    ) -> Optional[Tuple[Tuple[int, int], Tuple[int, int]]]:
        """Return the bounding box of an already-located Playwright locator, or None."""
        if element is None:
            return None
        try:
            # One round trip; bounding_box() costs several and waits on a missing element.
            rect = self.driver.run(element.evaluate_all(self._RECT_SCRIPT))
            if rect is None:
                box = self.driver.run(element.first.bounding_box())
                rect = [box["x"], box["y"], box["width"], box["height"]]
            x, y, width, height = rect
        except (TypeError, ValueError, AttributeError, KeyError):
            return None
        # Far corners off the untruncated origin, as _rect_to_bounds does, or the box loses a pixel.
        return ((int(x), int(y)), (int(x + width), int(y + height)))
