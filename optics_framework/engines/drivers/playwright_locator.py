"""Turns an Optics element value into a Playwright locator, for every Playwright source."""

import contextlib
import json
import math
import re
import sys
import time
from dataclasses import dataclass
from typing import Any, Callable

from playwright.async_api import Error as PlaywrightError

from optics_framework.common import poll_wait, utils
from optics_framework.engines.drivers.playwright import Playwright

_HANDLE_TIMEOUT_MS = 1000  # a framed match's handle, taken just after the match was seen
_ENGINE_PREFIXES = ("role=", "id=", "data-testid=", "data-test=", "data-test-id=")
# "frame=<iframe locator> >> <element locator>" looks inside that iframe only; steps nest.
FRAME_PREFIX = "frame="
FRAME_SEPARATOR = " >> "  # how a built loc spells it; a written one may leave out the spaces
# Where a frame's viewport starts in its parent's and the part of the iframe that shows there, or null when the
# iframe does not render. The iframe count and attributes are read in the same call, to tell later whether a parsed
# iframe node is this one.
_FRAME_BOX_JS = """el => {
    const visible = (""" + utils.VISIBLE_RECTS_JS.strip() + """)([el], true)[0];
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
# How a page says it cannot parse a selector: Playwright's own CSS parser, which words it the same in every browser,
# and Chromium's document.evaluate (XPath) and querySelectorAll (CSS that Playwright's parser passes on). Any other
# error still reads as no match.
_SELECTOR_SYNTAX_ERRORS = ("while parsing css selector", "is not a valid XPath expression", "is not a valid selector")


def _strip_prefix(element: str, prefix: str) -> str | None:
    if element[: len(prefix)].lower() == prefix:
        return element[len(prefix):]
    return None


def _semantic(page: Any, value: str, kinds: tuple, exact: bool) -> list[Any]:
    # Exact matches of every kind come before partial ones.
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
    return [builders[kind](e) for e in passes for kind in kinds]


def _prefixed(page: Any, element: str, exact: bool) -> list[Any] | None:
    """The locators a prefixed ``element`` names, or ``None`` when it has no known prefix."""
    if (value := _strip_prefix(element, "xpath=")) is not None:
        return [page.locator(f"xpath={value}")]
    if (value := _strip_prefix(element, "css=")) is not None:
        return [page.locator(value)]
    if (value := _strip_prefix(element, "loc=href:")) is not None:
        return [page.locator(f"[href={json.dumps(value, ensure_ascii=False)}]")]
    for prefix, kind in _SEMANTIC_PREFIXES.items():
        if (value := _strip_prefix(element, prefix)) is not None:
            inner = _unquote(value)
            return _semantic(page, value if inner is None else inner, (kind,), exact or inner is not None)
    return None


def _unquote(value: str) -> str | None:
    """The text inside ``"..."``, which asks for an exact match, or ``None`` when ``value`` is not quoted."""
    return value[1:-1] if len(value) > 1 and value[0] == value[-1] == '"' else None


def _frame_step(element: str) -> tuple[str, str] | None:
    """``frame=<iframe> >> <rest>`` split into the iframe locator and the rest, or ``None`` for any other value.

    A ``>>`` inside quotes belongs to the iframe locator, such as ``css=iframe[title="Pay >> card"]``; a backslash
    escapes only inside quotes.
    """
    rest = _strip_prefix(element, FRAME_PREFIX)
    quote, escaped = None, False
    for i, ch in enumerate(rest or ""):
        if escaped:
            escaped = False
        elif quote:
            escaped = ch == "\\"
            quote = None if ch == quote else quote
        elif ch in "\"'":
            quote = ch
        elif rest.startswith(">>", i):
            frame = rest[:i].strip()
            # Playwright reads "//" as XPath but not "(//iframe)[1]" or "/html/...".
            return ("xpath=" + frame if frame.startswith(("/", "(")) else frame), rest[i + 2:].strip()
    return None


def _framed(scope: Any, element: str) -> tuple[Any, str]:
    """The frame the ``frame=`` steps of ``element`` name inside ``scope``, and the locator left after them."""
    while step := _frame_step(element):
        frame, element = step
        scope = scope.frame_locator(frame)
    return scope, element


def _unaliased(element: str) -> str:
    """``element`` with a short alias written out, ``loc=css:`` as ``css=``."""
    for alias, prefix in _ALIASES.items():
        if (value := _strip_prefix(element, alias)) is not None:
            element = prefix + value
    return element


def _written_selectors(element: str) -> tuple[str, ...]:
    """The parts of ``element`` written as selectors a browser parses, its ``frame=`` steps first, then its locator.

    Only these may fail with E0205 when the page refuses their syntax; a part only guessed to be CSS stays a miss.
    """
    parts = []
    while step := _frame_step(element.strip()):
        parts.append(_unaliased(step[0].strip()))
        element = step[1]
    parts.append(_unaliased(element.strip()))
    return tuple(part for part in parts if utils.is_written_selector(part))


def _refused_part(written: tuple[str, ...], message: str) -> str | None:
    """The written selector a syntax error names. A chain is split at ``>>`` first, so ``css=button >> css=]`` is
    quoted as ``]``; the selector returned is the written one that step belongs to, not a guess beside it."""
    for part in written:
        if any(_quoted(message, body) for body in _selector_bodies(part)):
            return part
    return None


def candidates(page: Any, element: str, *, exact: bool = False) -> list[Any]:
    """The locators ``element`` may mean, most specific first; ``page`` may also be a frame."""
    page, element = _framed(page, element.strip())
    element = _unaliased(element)
    if (found := _prefixed(page, element, exact)) is not None:
        return found
    if element.lower().startswith(_ENGINE_PREFIXES):
        return [page.locator(element)]
    element_type = utils.determine_element_type(element)
    if element_type == "XPath":
        return [page.locator(f"xpath={element}")]
    text_kinds = ("text", "label", "placeholder", "button", "link")
    if element_type == "CSS":
        # Values like "#Trending" or "p.m." look like CSS but are often visible text.
        return [page.locator(element), *_semantic(page, element, text_kinds, exact)]
    return _semantic(page, element, text_kinds, exact)


def _nth_match(
    locator: Any, index: int, visible_only: bool, on_screen: bool, run: Callable, framed: bool = False,
    written: tuple[str, ...] = (),
) -> tuple[Any | None, int]:
    """The ``index``-th match of ``locator`` and the matches counted. ``written`` holds the parts of the element
    written as selectors (``_written_selectors``): the page refusing the syntax of one fails with E0205 naming it."""
    try:
        if not visible_only:
            count = run(locator.count())
            return (locator.nth(index) if count > index else None), count
        if on_screen and framed:
            visible = run(_shown_on_page(locator))
        else:
            flags = run(locator.evaluate_all(utils.VISIBLE_FLAGS_JS, on_screen))
            visible = [i for i, shown in enumerate(flags) if shown]
    except PlaywrightError as e:
        if Playwright.is_dead_session_error(e):
            raise
        if any(sign in str(e) for sign in _SELECTOR_SYNTAX_ERRORS) and (refused := _refused_part(written, str(e))):
            raise utils.refused_selector(refused, e) from e
        return None, 0  # a guess the page cannot parse (plain text read as CSS) matches nothing
    return (locator.nth(visible[index]) if len(visible) > index else None), len(visible)


async def _shown_on_page(locator: Any) -> list[int]:
    """Which matches of a locator inside a frame show on the page, through every iframe around them.

    A match on its own frame's screen can still be clipped by an ancestor of its iframe, or sit below the page's fold.
    """
    parts = await locator.evaluate_all(utils.VISIBLE_RECTS_JS, True)
    first = next((i for i, part in enumerate(parts) if part), None)
    if first is None:
        return []
    handle = await locator.nth(first).element_handle(timeout=_HANDLE_TIMEOUT_MS)
    try:
        frame = await handle.owner_frame()
    finally:
        await handle.dispose()
    view = await frame_view(frame) if frame is not None else None
    return [i for i, part in enumerate(parts) if view is not None and view.shows(part)]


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
    """Where to look for ``element``: the top document, then each frame, unless ``frame=`` names one.

    A visible match must have a rendered iframe, so frames whose iframe is hidden are left out of a visible lookup.
    """
    if _frame_step(element.strip()):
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
    written = _written_selectors(element)
    for scope in _frames(page, element, visible_only, run):
        framed = scope is not page or _frame_step(element.strip()) is not None
        options = candidates(scope, element, exact=exact)
        match, count = _first_match(options, index - seen, visible_only, on_screen, run, framed, written)
        if match is not None:
            return match, seen + count
        seen += count
    return None, seen


def _first_match(
    options: list[Any], index: int, visible_only: bool, on_screen: bool, run: Callable, framed: bool = False,
    written: tuple[str, ...] = (),
) -> tuple[Any | None, int]:
    counted = 0
    for locator in options:
        match, count = _nth_match(locator, index, visible_only, on_screen, run, framed, written)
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
    """Where a frame's viewport starts on the page, how much one of its CSS pixels spans there, and the region of the
    page it shows through once every iframe around it is clipped. A rotated or skewed iframe maps as unrotated."""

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


_ENGINE_NAME = re.compile(r"^[A-Za-z_0-9+\-:*]+$")


def _selector_steps(selector: str) -> tuple[str, ...]:
    """The ``>>`` steps Playwright parses, leaving a ``>>`` inside quotes in its step.

    The scan follows ``parseSelectorString``: a backslash skips the next character, ``"``, ``'`` and backticks quote,
    and a ``text=`` step keeps its quotes so they do not hide a later separator.
    """
    if ">>" not in selector:
        stripped = selector.strip()
        return (stripped,) if stripped else ()
    steps: list[str] = []
    quote: str | None = None
    start = 0
    index = 0
    while index < len(selector):
        char = selector[index]
        if char == "\\" and index + 1 < len(selector):
            index += 2
            continue
        if quote:
            if char == quote:
                quote = None
            index += 1
            continue
        if char in "\"'`" and not _text_step_holds_quotes(selector[start:index]):
            quote = char
            index += 1
            continue
        if char == ">" and selector.startswith(">>", index):
            steps.append(selector[start:index].strip())
            index += 2
            start = index
            continue
        index += 1
    steps.append(selector[start:].strip())
    return tuple(step for step in steps if step)


def _text_step_holds_quotes(prefix: str) -> bool:
    """Whether ``prefix`` is a ``text=`` step that has already started, so a quote in it is text, not a string."""
    match = re.match(r"^\s*text\s*=(.*)$", prefix)
    return bool(match and match.group(1))


def _step_body(step: str) -> str:
    """The text Playwright parses for one step, which is what a syntax error quotes."""
    step = step.strip()
    eq = step.find("=")
    if eq > 0 and _ENGINE_NAME.fullmatch(step[:eq].strip()):
        return step[eq + 1:]
    return step


def _selector_bodies(selector: str) -> tuple[str, ...]:
    """Every text a syntax error may quote for ``selector``: the whole of it, and each ``>>`` step."""
    bodies = [_step_body(selector)]
    if ">>" in selector:
        bodies.extend(_step_body(step) for step in _selector_steps(selector))
    return tuple(dict.fromkeys(body for body in bodies if body))


def _quoted(message: str, text: str) -> bool:
    """Whether ``message`` quotes ``text`` exactly, as Playwright and the browsers do."""
    return f"'{text}'" in message or f'"{text}"' in message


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
