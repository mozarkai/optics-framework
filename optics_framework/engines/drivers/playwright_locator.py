"""Turns an Optics element value into a Playwright locator, for every Playwright source."""

import json
import time
from typing import Any, Callable

from playwright.async_api import Error as PlaywrightError

from optics_framework.common import utils
from optics_framework.engines.drivers.playwright import Playwright

_ENGINE_PREFIXES = ("role=", "id=", "data-testid=", "data-test=", "data-test-id=")
# Other agent browsers' spellings of the same locators.
_ALIASES = {"loc=css:": "css=", "loc=role:": "role=", "testid=": "data-testid="}
_SEMANTIC_PREFIXES = {"text=": "text", "label=": "label", "placeholder=": "placeholder", "alt=": "alt", "title=": "title"}
FRAME_PREFIX = "frame="
_FRAME_JOIN = " >> "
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
    if (value := _strip_prefix(element, FRAME_PREFIX)) is not None:
        return _in_frame(page, value, exact)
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


def frame_prefix(iframe: str) -> str:
    """What goes before an element value to name it inside the iframe that ``iframe``, a CSS selector or XPath, matches."""
    return f"{FRAME_PREFIX}{iframe}{_FRAME_JOIN}"


def names_frame(element: str) -> bool:
    return element.strip()[: len(FRAME_PREFIX)].lower() == FRAME_PREFIX


def shown_region(element: Any, box: dict[str, float], run: Callable) -> utils.Region | None:
    """Where on the page the ``element`` at ``box`` (its bounding box, in page coordinates) shows, less what its own
    document clips; ``None`` when none of it does. The box and the element's own size differ by the scale an enclosing
    iframe is drawn at, so the part is mapped through that scale."""
    part = run(element.evaluate(utils.SHOWN_PART_JS))
    if part is None:
        return None
    left, top, right, bottom, width, height = part
    sx, sy = box["width"] / width, box["height"] / height
    return (box["x"] + left * sx, box["y"] + top * sy, box["x"] + right * sx, box["y"] + bottom * sy)


def frame_region(frame: Any, run: Callable) -> utils.Region | None:
    """The part of the page where ``frame``'s content can show, through every enclosing iframe: the whole page for
    the main frame, ``None`` when none of it shows. Each iframe's handle is released."""
    region: utils.Region | None = utils.EVERYWHERE
    while region is not None and frame.parent_frame is not None:
        iframe = run(frame.frame_element())
        try:
            box = run(iframe.bounding_box())
            region = utils.intersect(region, None if box is None else shown_region(iframe, box, run))
        finally:
            run(iframe.dispose())
        frame = frame.parent_frame
    return region


def _frame_selector(iframe: str) -> str:
    """A Playwright selector for the iframe: ``css=`` and ``xpath=`` as given, a bare XPath prefixed, anything else CSS."""
    if (css := _strip_prefix(iframe, "css=")) is not None:
        return css
    if utils.determine_element_type(iframe) == "XPath" and not iframe.lower().startswith("xpath="):
        return f"xpath={iframe}"
    return iframe


def _split_frame(value: str) -> tuple[str, str | None]:
    """``value`` at its first ``>>`` outside quotes: the iframe, and what follows it or ``None``.

    A ``>>`` inside a quoted attribute value (``iframe[title="a >> b"]``) belongs to the selector.
    """
    quote = None
    i = 0
    while i < len(value):
        char = value[i]
        if quote:
            if char == "\\":
                i += 1
            elif char == quote:
                quote = None
        elif char in "\"'":
            quote = char
        elif value.startswith(">>", i):
            return value[:i], value[i + 2:]
        i += 1
    return value, None


def _in_frame(page: Any, value: str, exact: bool) -> list[Any]:
    """The locators ``frame=<iframe> >> <element>`` names inside that iframe; without ``>>``, the iframe element itself.

    Frames nest: ``frame=#outer >> frame=#inner >> Pay``.
    """
    iframe, element = _split_frame(value)
    selector = _frame_selector(iframe.strip())
    if element is None:
        return [page.locator(selector)]
    return candidates(page.frame_locator(selector), element, exact=exact)


def _unquote(value: str) -> str | None:
    """The text inside ``"..."``, which asks for an exact match, or ``None`` when ``value`` is not quoted."""
    return value[1:-1] if len(value) > 1 and value[0] == value[-1] == '"' else None


def candidates(page: Any, element: str, *, exact: bool = False) -> list[Any]:
    """The locators ``element`` may mean, most specific first."""
    element = element.strip()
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
        visible = [i for i, shown in enumerate(flags) if shown]
        if on_screen and visible:
            visible = _on_page(locator, visible, run)
    except PlaywrightError as e:
        if Playwright.is_dead_session_error(e):
            raise
        return None, 0  # an unparsable selector matches nothing
    return (locator.nth(visible[index]) if len(visible) > index else None), len(visible)


def _on_page(locator: Any, visible: list[int], run: Callable) -> list[int]:
    """Of the matches on their frame's screen, those on the page's.

    A frame's screen is its own viewport, so an element inside an iframe below the fold passes the frame's check; the
    part of it the frame shows must also fall inside the part of the page every enclosing iframe shows.
    """
    handles = run(locator.element_handles())
    try:
        if len(handles) <= visible[-1]:
            return []  # the matches changed between the two looks; the caller looks again
        frame = run(handles[visible[0]].owner_frame())
        if frame is None or frame.parent_frame is None:
            return visible
        region = frame_region(frame, run)
        parts: dict[int, utils.Region | None] = {}
        if region is not None:
            for i in visible:
                box = run(handles[i].bounding_box())
                parts[i] = None if box is None else shown_region(handles[i], box, run)
    finally:
        for handle in handles:
            run(handle.dispose())
    return [i for i in visible if utils.intersect(region, parts.get(i)) is not None]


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
    """The ``index``-th (visible) match of ``element`` in the page in front, else in one of its frames, or ``None`` after ``timeout_s``."""
    deadline = time.monotonic() + timeout_s
    while True:
        page = driver.page
        try:
            match, count = _match_in_scopes(page, element, index, exact, visible_only, on_screen, driver.run)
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
        if time.monotonic() >= deadline:
            return None
        time.sleep(_POLL_INTERVAL_S)


def count(driver: Playwright, element: str, *, exact: bool = False) -> int:
    """How many visible nodes the first matching candidate of ``element`` has, in the page or the first frame with one."""
    return _match_in_scopes(driver.page, element, 0, exact, True, False, driver.run)[1]


def _match_in_scopes(
    page: Any, element: str, index: int, exact: bool, visible_only: bool, on_screen: bool, run: Callable
) -> tuple[Any | None, int]:
    """The first match in the page, then in each of its frames; a value that names its frame is looked for there only."""
    scopes = [page] if names_frame(element) else [page, *(frame for frame in page.frames if frame is not page.main_frame)]
    count = 0
    for scope in scopes:
        match, count = _first_match(candidates(scope, element, exact=exact), index, visible_only, on_screen, run)
        if match is not None:
            return match, count
    return None, count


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
