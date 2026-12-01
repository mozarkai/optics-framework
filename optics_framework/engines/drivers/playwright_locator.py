"""Turns an Optics element value into a Playwright locator, for every Playwright source."""

import contextlib
import json
import time
from dataclasses import dataclass
from typing import Any, Callable

from playwright.async_api import Error as PlaywrightError

from optics_framework.common import poll_wait, utils
from optics_framework.engines.drivers.playwright import Playwright

_ENGINE_PREFIXES = ("role=", "id=", "data-testid=", "data-test=", "data-test-id=")
# "frame=<iframe locator> >> <element locator>" looks inside that iframe only; steps nest.
FRAME_PREFIX = "frame="
FRAME_SEPARATOR = " >> "
# Where a frame's viewport starts in its parent's, or null when the iframe does not show. The iframe count and
# attributes are read in the same call, to tell later whether a parsed iframe node is this one.
_FRAME_BOX_JS = """el => {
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
        attrs: Object.fromEntries(['id', 'name', 'src', 'title'].map((a) => [a, el.getAttribute(a) || ''])),
    };
}"""
# Other agent browsers' spellings of the same locators.
_ALIASES = {"loc=css:": "css=", "loc=role:": "role=", "testid=": "data-testid="}
_SEMANTIC_PREFIXES = {"text=": "text", "label=": "label", "placeholder=": "placeholder", "alt=": "alt", "title=": "title"}
_POLL_INTERVAL_S = 0.25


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

    A `` >> `` inside quotes belongs to the iframe locator, such as ``css=iframe[title="Pay >> card"]``.
    """
    rest = _strip_prefix(element, FRAME_PREFIX)
    quote, escaped = None, False
    for i, ch in enumerate(rest or ""):
        if escaped:
            escaped = False
        elif ch == "\\":
            escaped = True
        elif quote:
            quote = None if ch == quote else quote
        elif ch in "\"'":
            quote = ch
        elif rest.startswith(FRAME_SEPARATOR, i):
            return rest[:i].strip(), rest[i + len(FRAME_SEPARATOR):].strip()
    return None


def _framed(scope: Any, element: str) -> tuple[Any, str]:
    """The frame the ``frame=`` steps of ``element`` name inside ``scope``, and the locator left after them."""
    while step := _frame_step(element):
        frame, element = step
        scope = scope.frame_locator(frame)
    return scope, element


def candidates(page: Any, element: str, *, exact: bool = False) -> list[Any]:
    """The locators ``element`` may mean, most specific first; ``page`` may also be a frame."""
    page, element = _framed(page, element.strip())
    for alias, prefix in _ALIASES.items():
        if (value := _strip_prefix(element, alias)) is not None:
            element = prefix + value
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


def _nth_match(locator: Any, index: int, visible_only: bool, on_screen: bool, run: Callable) -> tuple[Any | None, int]:
    try:
        if not visible_only:
            count = run(locator.count())
            return (locator.nth(index) if count > index else None), count
        flags = run(locator.evaluate_all(utils.VISIBLE_FLAGS_JS, on_screen))
    except PlaywrightError as e:
        if Playwright.is_dead_session_error(e):
            raise
        return None, 0  # an unparsable selector matches nothing
    visible = [i for i, shown in enumerate(flags) if shown]
    return (locator.nth(visible[index]) if len(visible) > index else None), len(visible)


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
    """How many visible nodes the first matching candidate of ``element`` has."""
    return _first_in_frames(driver.page, element, exact, 0, True, False, driver.run)[1]


def _frames(page: Any, element: str) -> list[Any]:
    """Where to look for ``element``: the top document, then every frame, unless ``frame=`` names one."""
    if _frame_step(element.strip()):
        return [page]
    # ponytail: an absent element costs a lookup per frame, so a page full of ad frames polls slower.
    return [page, *(frame for frame in page.frames if frame is not page.main_frame and not frame.is_detached())]


def _first_in_frames(
    page: Any, element: str, exact: bool, index: int, visible_only: bool, on_screen: bool, run: Callable,
) -> tuple[Any | None, int]:
    count = 0
    for scope in _frames(page, element):
        match, count = _first_match(candidates(scope, element, exact=exact), index, visible_only, on_screen, run)
        # An element on its own frame's screen can still sit in an iframe scrolled out of the page's.
        framed = scope is not page or _frame_step(element.strip()) is not None
        if match is not None and (not (on_screen and framed) or run(_shows_on_page(page, match))):
            return match, count
    return None, count


async def _shows_on_page(page: Any, locator: Any) -> bool:
    """Whether ``locator``'s box, which Playwright maps through its iframes, meets the page's viewport."""
    try:
        box = await locator.bounding_box()
        width, height = await page.evaluate("() => [innerWidth, innerHeight]")
    except PlaywrightError as e:
        if Playwright.is_dead_session_error(e):
            raise
        return False  # the frame went away
    if box is None:
        return False
    return box["x"] < width and box["y"] < height and box["x"] + box["width"] > 0 and box["y"] + box["height"] > 0


def _first_match(options: list[Any], index: int, visible_only: bool, on_screen: bool, run: Callable) -> tuple[Any | None, int]:
    count = 0
    for locator in options:
        match, count = _nth_match(locator, index, visible_only, on_screen, run)
        if match is not None:
            return match, count
    return None, count


def is_present(driver: Playwright, element: str, *, exact: bool = False) -> bool:
    return find(driver, element, exact=exact, visible_only=False) is not None


def is_visible(driver: Playwright, element: str, *, exact: bool = False) -> bool:
    return find(driver, element, exact=exact, on_screen=True) is not None


@dataclass
class ShownFrame:
    """A child frame that shows on the page; ``x``/``y`` is where its viewport starts in the page's."""

    frame: Any
    parent: Any
    index: int  # among the parent document's iframe and frame elements, in document order
    count: int  # how many iframe and frame elements the parent document held at that moment
    x: float
    y: float
    attrs: dict  # its id, name, src and title, to tell whether a parsed iframe node is this one
    # How much one CSS pixel of the frame spans on the page; ponytail: a rotated or skewed iframe maps as unrotated.
    scale: tuple[float, float] = (1.0, 1.0)


async def shown_frames(page: Any) -> list[ShownFrame]:
    """The child frames of ``page`` that show, each after its parent; a hidden iframe hides its own frames too."""
    shown: list[ShownFrame] = []
    pending = [(page.main_frame, 0.0, 0.0, 1.0, 1.0)]
    while pending:
        parent, x, y, sx, sy = pending.pop(0)
        for frame in parent.child_frames:
            box = await on_iframe(frame, _FRAME_BOX_JS)
            if box is not None:
                fx, fy, fsx, fsy = x + box["x"] * sx, y + box["y"] * sy, sx * box["sx"], sy * box["sy"]
                shown.append(ShownFrame(frame, parent, box["index"], box["count"], fx, fy, box["attrs"], (fsx, fsy)))
                pending.append((frame, fx, fy, fsx, fsy))
    return shown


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
