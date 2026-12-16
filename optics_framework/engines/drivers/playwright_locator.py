"""Turns an Optics element value into a Playwright locator, for every Playwright source."""

import contextlib
import json
import math
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable

from playwright.async_api import Error as PlaywrightError

from optics_framework.common import poll_wait, utils
from optics_framework.engines.drivers.playwright import Playwright
from optics_framework.engines.drivers.web_visibility import VISIBLE_FLAGS_JS, VISIBLE_RECTS_JS

_HANDLE_TIMEOUT_MS = 1000  # a framed match's handle, taken just after the match was seen
_ENGINE_PREFIXES = ("role=", "id=", "data-testid=", "data-test=", "data-test-id=")
# Where a frame's viewport starts in its parent's and the part of the iframe that shows there, or null when the
# iframe does not render. The iframe count and attributes are read in the same call, to tell later whether a parsed
# iframe node is this one.
_FRAME_BOX_JS = """el => {
    const visible = (""" + VISIBLE_RECTS_JS + """)([el], true)[0];
    const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    if (!r.width || !r.height || s.visibility === 'hidden' || s.display === 'none') return null;
    const iframes = Array.from(el.ownerDocument.querySelectorAll('iframe, frame'));
    // A CSS scale shows in the client rect but not in the layout size.
    const sx = r.width / (el.offsetWidth || r.width), sy = r.height / (el.offsetHeight || r.height);
    return {
        index: iframes.indexOf(el),
        count: iframes.length,
        x: r.x + (el.clientLeft + parseFloat(s.paddingLeft)) * sx,
        y: r.y + (el.clientTop + parseFloat(s.paddingTop)) * sy,
        sx,
        sy,
        visible,
        attrs: Object.fromEntries(['id', 'name', 'src', 'title'].map((a) => [a, el.getAttribute(a) || ''])),
    };
}"""
# Other agent browsers' spellings of the same locators.
_ALIASES = {"loc=css:": "css=", "loc=role:": "role=", "testid=": "data-testid="}
_SEMANTIC_PREFIXES = {"text=": "text", "label=": "label", "placeholder=": "placeholder", "alt=": "alt", "title=": "title"}
_POLL_INTERVAL_S = 0.25
# One in-page pass over every element answering, per candidate spec, the visible match indexes
# the per-candidate probe would find. Visibility is the shared rule (VISIBLE_RECTS_JS); text
# matches are innermost-only, as Playwright's text engine returns them.
_BATCH_PROBE_JS = r"""(els, arg) => {
    const rects = (""" + VISIBLE_RECTS_JS + r""")(els, arg.onScreen);
    const norm = (s) => (s == null ? "" : String(s).replace(/\s+/g, " ").trim());
    const fullText = (el) => norm(el.innerText !== undefined ? el.innerText : el.textContent);
    const labelledByText = (el) => {
        const labelledby = el.getAttribute("aria-labelledby");
        if (!labelledby) return "";
        return labelledby.split(/\s+/).filter(Boolean).map((id) => {
            const ref = el.ownerDocument.getElementById(id);
            return ref ? ref.textContent : "";
        }).join(" ");
    };
    const labelText = (el) => {
        if (el.tagName === "LABEL") return "";  // get_by_label returns the labelled control, never the label
        const aria = el.getAttribute("aria-label");
        if (aria) return aria;
        const by = labelledByText(el);
        if (norm(by)) return by;
        if (el.id) for (const lab of el.ownerDocument.querySelectorAll("label")) if (lab.htmlFor === el.id) return lab.textContent;
        const wrap = el.closest("label");
        return wrap ? wrap.textContent : "";
    };
    const accName = (el) => {
        const aria = el.getAttribute("aria-label");
        if (aria) return aria;
        const by = labelledByText(el);
        if (norm(by)) return by;
        if (el.tagName === "INPUT") return el.value || el.getAttribute("alt") || el.getAttribute("title") || "";
        const own = el.innerText !== undefined ? el.innerText : el.textContent || "";
        const alts = Array.from(el.querySelectorAll("img")).map((img) => img.getAttribute("alt") || "").join(" ");
        return norm(own + " " + alts) ? own + " " + alts : el.getAttribute("title") || "";
    };
    const textCache = new Map();
    const fullTextOf = (i) => {
        if (!textCache.has(i)) textCache.set(i, fullText(els[i]));
        return textCache.get(i);
    };
    const valueOf = (el, kind, i) => {
        if (kind === "text") return fullTextOf(i);
        if (kind === "label") return labelText(el);
        if (kind === "placeholder") return el.getAttribute("placeholder") || "";
        if (kind === "alt") return el.getAttribute("alt") || "";
        if (kind === "title") return el.getAttribute("title") || "";
        return accName(el);
    };
    const roleOk = (el, kind) => {
        if (kind !== "button" && kind !== "link") return true;
        if (el.closest('[aria-hidden="true"]')) return false;  // get_by_role skips the hidden subtree
        const role = el.getAttribute("role");
        if (role) return role === kind;  // an explicit role replaces the native one
        if (kind === "button") return el.tagName === "BUTTON"
            || (el.tagName === "INPUT" && ["button", "submit", "reset"].includes((el.getAttribute("type") || "").toLowerCase()));
        return el.tagName === "A" && el.hasAttribute("href");
    };
    const isMatch = (el, spec, i) => {
        if (!roleOk(el, spec.kind)) return false;
        const v = norm(valueOf(el, spec.kind, i));
        const needle = norm(spec.value);
        if (!needle) return false;
        return spec.exact ? v === needle : v.toLowerCase().includes(needle.toLowerCase());
    };
    return arg.specs.map((spec) => {
        // Innermost first, then visibility: a clipped innermost match must not let its
        // visible ancestor stand in for it, as the text engine returns only the innermost.
        const matched = els.map((el, i) => (isMatch(el, spec, i) ? i : -1)).filter((i) => i >= 0);
        const innermost = spec.kind === "text"
            ? matched.filter((i) => !matched.some((j) => j !== i && els[i].contains(els[j])))
            : matched;
        // Positions within this candidate's full match list: the indexes locator.nth() picks by
        // (a hidden match before a visible one still occupies its position, as in probing).
        const positions = [];
        innermost.forEach((elIndex, position) => { if (rects[elIndex] !== null) positions.push(position); });
        return positions;
    });
}"""


def _semantic(page: Any, value: str, kinds: tuple, exact: bool) -> list[tuple[Any, dict]]:
    # Exact matches of every kind come before partial ones. Each locator carries the spec the
    # batched probe (below) matches in the page, so probing costs one round trip per frame
    # instead of one per candidate per poll.
    builders = {
        "text": lambda e: page.get_by_text(value, exact=e),
        "label": lambda e: page.get_by_label(value, exact=e),
        "placeholder": lambda e: page.get_by_placeholder(value, exact=e),
        "alt": lambda e: page.get_by_alt_text(value, exact=e),
        "title": lambda e: page.get_by_title(value, exact=e),
        "button": lambda e: page.get_by_role("button", name=value, exact=e),
        "link": lambda e: page.get_by_role("link", name=value, exact=e),
    }
    passes = (True,) if exact else (True, False)
    return [
        (builders[kind](e), {"kind": kind, "value": value, "exact": e})
        for e in passes for kind in kinds
    ]


def _prefixed(page: Any, element: str, exact: bool) -> list[tuple[Any, dict | None]] | None:
    """The locators a prefixed ``element`` names, or ``None`` when it has no known prefix."""
    if (value := utils.strip_prefix(element, "xpath=")) is not None:
        return [(page.locator(f"xpath={value}"), None)]
    if (value := utils.strip_prefix(element, "css=")) is not None:
        return [(page.locator(value), None)]
    if (value := utils.strip_prefix(element, "loc=href:")) is not None:
        return [(page.locator(f"[href={json.dumps(value, ensure_ascii=False)}]"), None)]
    for prefix, kind in _SEMANTIC_PREFIXES.items():
        if (value := utils.strip_prefix(element, prefix)) is not None:
            inner = utils.unquote(value)
            return _semantic(page, value if inner is None else inner, (kind,), exact or inner is not None)
    return None


def _framed(scope: Any, element: str) -> tuple[Any, str]:
    """The frame the ``frame=`` steps of ``element`` name inside ``scope``, and the locator left after them."""
    while step := utils.frame_step(element):
        frame, element = step
        scope = scope.frame_locator(frame)
    return scope, element


def candidates(page: Any, element: str, *, exact: bool = False) -> list[Any]:
    """The locators ``element`` may mean, most specific first; ``page`` may also be a frame."""
    return [locator for locator, _spec in _candidates_and_specs(page, element, exact=exact)]


def _candidates_and_specs(page: Any, element: str, *, exact: bool = False) -> list[tuple[Any, dict | None]]:
    """``element``'s locators paired with their batched-probe spec (``None`` where not batchable)."""
    page, element = _framed(page, element.strip())
    for alias, prefix in _ALIASES.items():
        if (value := utils.strip_prefix(element, alias)) is not None:
            element = prefix + value
    if (found := _prefixed(page, element, exact)) is not None:
        return found
    if element.lower().startswith(_ENGINE_PREFIXES):
        return [(page.locator(element), None)]
    element_type = utils.determine_element_type(element)
    if element_type == "XPath":
        return [(page.locator(f"xpath={element}"), None)]
    text_kinds = ("text", "label", "placeholder", "button", "link")
    if element_type == "CSS":
        # Values like "#Trending" or "p.m." look like CSS but are often visible text.
        return [(page.locator(element), None), *_semantic(page, element, text_kinds, exact)]
    return _semantic(page, element, text_kinds, exact)


def _nth_match(
    locator: Any, index: int, visible_only: bool, on_screen: bool, run: Callable, framed: bool = False,
) -> tuple[Any | None, int]:
    try:
        if not visible_only:
            count = run(locator.count())
            return (locator.nth(index) if count > index else None), count
        if framed:
            visible = run(_shown_on_page(locator, on_screen))
        else:
            flags = run(locator.evaluate_all(VISIBLE_FLAGS_JS, on_screen))
            visible = [i for i, shown in enumerate(flags) if shown]
    except PlaywrightError as e:
        if Playwright.is_dead_session_error(e):
            raise
        return None, 0  # an unparsable selector matches nothing
    return (locator.nth(visible[index]) if len(visible) > index else None), len(visible)


async def _shown_on_page(locator: Any, on_screen: bool) -> list[int]:
    """Visible matches of a framed locator whose enclosing iframes render (and show through when ``on_screen``)."""
    parts = await locator.evaluate_all(VISIBLE_RECTS_JS, on_screen)
    first = next((i for i, part in enumerate(parts) if part), None)
    if first is None:
        return []
    handle = await locator.nth(first).element_handle(timeout=_HANDLE_TIMEOUT_MS)
    if handle is None:
        return []
    try:
        frame = await handle.owner_frame()
    finally:
        await handle.dispose()
    view = await frame_view(frame) if frame is not None else None
    return [i for i, part in enumerate(parts) if part and view is not None and (not on_screen or view.shows(part))]


def find(
    driver: Playwright,
    element: str,
    *,
    index: int = 0,
    exact: bool = False,
    timeout_s: float = 0.0,
    visible_only: bool = True,
    on_screen: bool = False,
    warn_if_ambiguous: bool = False,
) -> Any | None:
    """The ``index``-th (visible) match of ``element`` on the page in front, or ``None`` after ``timeout_s``."""
    looks = poll_wait.Looks(_POLL_INTERVAL_S, time.monotonic() + timeout_s)
    while True:
        page = driver.page
        try:
            match, count = _first_in_frames(page, element, exact, index, visible_only, on_screen, driver.run)
        except PlaywrightError:
            if driver.page is page:
                raise
            continue
        # A tab the last action opened can take over during the lookup.
        if driver.page is not page:
            continue
        if match is not None:
            if warn_if_ambiguous:
                utils.warn_if_ambiguous(element, count, index)
            return match
        if looks.over():
            return None


def count(driver: Playwright, element: str, *, exact: bool = False) -> int:
    """How many visible nodes ``element`` has across the top document and its frames."""
    # An index past every match counts them all.
    return _first_in_frames(driver.page, element, exact, sys.maxsize, True, False, driver.run)[1]


def _frames(page: Any, element: str, visible_only: bool, run: Callable) -> list[Any]:
    """Top document and frames to search (skipping frames with hidden iframes when ``visible_only``), unless ``frame=`` names one."""
    if utils.frame_step(element.strip()):
        return [page]
    # An absent element costs a lookup per frame, so a page full of ad frames polls slower.
    if visible_only:
        return [page, *(shown.frame for shown in run(shown_frames(page)))]
    return [page, *(frame for frame in page.frames if frame is not page.main_frame and not frame.is_detached())]


def _first_in_frames(
    page: Any, element: str, exact: bool, index: int, visible_only: bool, on_screen: bool, run: Callable,
) -> tuple[Any | None, int]:
    """The ``index``-th match counted through the top document and then each frame, and the matches counted."""
    seen = 0
    named = utils.frame_step(element.strip()) is not None
    for scope in _frames(page, element, visible_only, run):
        # A frame found here has a rendered iframe; a named one is checked, and on screen any frame is clipped by its iframes.
        framed = named or (on_screen and scope is not page)
        pairs = _candidates_and_specs(scope, element, exact=exact)
        options = [locator for locator, _spec in pairs]
        specs = [spec for _locator, spec in pairs]
        if visible_only and not framed and all(spec is not None for spec in specs):
            match, count = _first_match_batched(scope, options, specs, index - seen, on_screen, run)
        else:
            match, count = _first_match(options, index - seen, visible_only, on_screen, run, framed)
        if match is not None:
            return match, seen + count
        seen += count
    return None, seen


def _first_match_batched(
    scope: Any, options: list[Any], specs: list[dict], index: int, on_screen: bool, run: Callable,
) -> tuple[Any | None, int]:
    """``_first_match`` with every candidate probed in one in-page pass; same winner and counts."""
    try:
        hits_per_candidate = run(
            scope.locator("*").evaluate_all(_BATCH_PROBE_JS, {"specs": specs, "onScreen": on_screen})
        )
    except PlaywrightError as e:
        if Playwright.is_dead_session_error(e):
            raise
        return _first_match(options, index, True, on_screen, run)  # the page refused the batch: probe as before
    counted = 0
    for locator, hits in zip(options, hits_per_candidate):
        if not hits:
            continue
        if not counted:
            counted = len(hits)  # the most specific candidate that matches is what the document holds
        if len(hits) > index:
            return locator.nth(hits[index]), len(hits)
    return None, counted


def _first_match(
    options: list[Any], index: int, visible_only: bool, on_screen: bool, run: Callable, framed: bool = False,
) -> tuple[Any | None, int]:
    counted = 0
    for locator in options:
        match, count = _nth_match(locator, index, visible_only, on_screen, run, framed)
        if match is not None:
            return match, count
        counted = counted or count  # the most specific candidate that matches is what the document holds
    return None, counted


def is_present(driver: Playwright, element: str, *, exact: bool = False) -> bool:
    return find(driver, element, exact=exact, visible_only=False) is not None


def is_visible(driver: Playwright, element: str, *, exact: bool = False) -> bool:
    return find(driver, element, exact=exact, on_screen=True) is not None


_EVERYWHERE = (-math.inf, -math.inf, math.inf, math.inf)
_NOWHERE = (0.0, 0.0, 0.0, 0.0)


@dataclass(frozen=True)
class FrameView:
    """Frame viewport offset, CSS pixel scale, and clipped visible region on the page (unrotated)."""

    x: float = 0.0
    y: float = 0.0
    scale: tuple[float, float] = (1.0, 1.0)
    clip: tuple[float, float, float, float] = _EVERYWHERE  # left, top, right, bottom

    def on_page(self, left: float, top: float, right: float, bottom: float) -> tuple[float, float, float, float]:
        sx, sy = self.scale
        return self.x + left * sx, self.y + top * sy, self.x + right * sx, self.y + bottom * sy

    def shows(self, part: list[float] | None) -> bool:
        """Whether ``part``, a ``[left, top, right, bottom]`` in the frame or null, meets the region it shows through."""
        if not part:
            return False
        left, top, right, bottom = self.on_page(*part)
        return max(left, self.clip[0]) < min(right, self.clip[2]) and max(top, self.clip[1]) < min(bottom, self.clip[3])

    def child(self, box: dict) -> "FrameView":
        """The view of the frame inside an iframe of this one, from what ``_FRAME_BOX_JS`` measured on that iframe."""
        seen = self.on_page(*box["visible"]) if box["visible"] else _NOWHERE
        clip = (*map(max, self.clip[:2], seen[:2]), *map(min, self.clip[2:], seen[2:]))
        x, y, _, _ = self.on_page(box["x"], box["y"], box["x"], box["y"])
        return FrameView(x, y, (self.scale[0] * box["sx"], self.scale[1] * box["sy"]), clip)


@dataclass
class ShownFrame:
    """A child frame whose iframe renders, and where it shows on the page."""

    frame: Any
    parent: Any
    index: int  # among the parent document's iframe and frame elements, in document order
    count: int  # how many iframe and frame elements the parent document held at that moment
    attrs: dict  # its id, name, src and title, to tell whether a parsed iframe node is this one
    view: FrameView = FrameView()


async def shown_frames(page: Any) -> list[ShownFrame]:
    """The child frames of ``page`` whose iframe renders, each after its parent; a hidden one hides its own frames."""
    shown: list[ShownFrame] = []
    pending = [(page.main_frame, FrameView())]
    while pending:
        parent, view = pending.pop(0)
        for frame in parent.child_frames:
            box = await on_iframe(frame, _FRAME_BOX_JS)
            if box is not None:
                shown.append(ShownFrame(frame, parent, box["index"], box["count"], box["attrs"], view.child(box)))
                pending.append((frame, shown[-1].view))
    return shown


async def frame_view(frame: Any) -> FrameView | None:
    """Where ``frame`` shows on the page, or ``None`` once an iframe on its way up is hidden or has gone."""
    chain = []
    while frame.parent_frame is not None:
        chain.append(frame)
        frame = frame.parent_frame
    view = FrameView()
    for child in reversed(chain):
        box = await on_iframe(child, _FRAME_BOX_JS)
        if box is None:
            return None
        view = view.child(box)
    return view


async def on_iframe(frame: Any, script: str) -> Any | None:
    """``script`` run on the iframe element that holds ``frame``, or ``None`` once that frame has gone."""
    element = None
    try:
        element = await frame.frame_element()
        return await element.evaluate(script)
    except PlaywrightError as e:
        if Playwright.is_dead_session_error(e):
            raise
        return None  # detached while we looked
    finally:
        if element is not None:
            with contextlib.suppress(PlaywrightError):  # the frame already went away
                await element.dispose()
