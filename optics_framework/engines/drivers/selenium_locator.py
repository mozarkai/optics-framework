"""Find web elements for the Selenium element sources, in the top document and in its frames.

A Selenium element works only while the WebDriver is switched into the document that holds it, so a lookup leaves
the driver in the frame of the element it returns, records that frame on the driver, and starts again from the top.
"""

import contextlib
import sys
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Iterator

from selenium.common.exceptions import (
    InvalidSelectorException,
    NoSuchFrameException,
    StaleElementReferenceException,
    WebDriverException,
)
from selenium.webdriver.common.by import By

from optics_framework.common import poll_wait, utils
from optics_framework.common.session_liveness import raise_if_session_dead
from optics_framework.engines.drivers.web_frames import FRAME_BOX_JS, FrameView, frame_step

_RENDERED = "//*[not(self::script or self::style or self::noscript or self::template)]"
_ON_SCREEN_PARTS = f"return ({utils.VISIBLE_RECTS_JS})(arguments[0], true);"
# The document's iframe and frame elements, and what FRAME_BOX_JS measures on each, in one round trip.
_CHILD_FRAMES_JS = f"const els = Array.from(document.querySelectorAll('iframe, frame')); return [els, els.map({FRAME_BOX_JS})];"
_FRAME_BOX = f"return ({FRAME_BOX_JS})(arguments[0]);"
_FRAME_TAGS = ("iframe", "frame")
_GONE = (NoSuchFrameException, StaleElementReferenceException)
_VIEW = "_optics_frame_view"  # set on a match found in a frame: where that frame shows on the page, or None
_POLL_INTERVAL_S = 0.25


@dataclass(frozen=True)
class _Scope:
    """A document to look in: the iframe elements from the top document down to it, each found in its parent's."""

    path: tuple[Any, ...] = ()
    view: FrameView | None = FrameView()  # None once an iframe on the way does not render


def find(driver: Any, element: str, index: int = 0, *, visible: bool = False, timeout_s: float = 0.0) -> Any:
    """The ``index``-th match of ``element`` (on screen when ``visible``), or ``None`` after ``timeout_s``.

    The top document is looked in first, then each frame, parents before children; ``frame=<iframe> >> <locator>``
    looks inside that frame only. The driver is left in the match's frame.
    """
    webdriver = driver.require_webdriver()
    strict = _strict_element_match(driver)
    looks = poll_wait.Looks(_POLL_INTERVAL_S, time.monotonic() + timeout_s)
    while True:
        match = _first_in_frames(driver, webdriver, element, strict, index, visible)[0]
        if match is not None:
            return match
        if looks.over():
            return None


def count(driver: Any, element: str) -> int:
    """How many nodes ``element`` finds across the top document and its frames, by the first query that matches in each."""
    # An index past every match counts them all.
    return _first_in_frames(driver, driver.require_webdriver(), element, _strict_element_match(driver), sys.maxsize, False)[1]


def check(driver: Any, elements: list[str], visible: bool = False) -> list[bool]:
    """One look, no waiting: whether each element is present, or on screen when ``visible``."""
    return [find(driver, element, visible=visible) is not None for element in elements]


def wait_for(driver: Any, elements: list[str], timeout_s: float, rule: str, visible: bool = False) -> None:
    """Return once ``rule`` (``any`` or ``all``) holds for ``elements``; raise ``TimeoutError`` after ``timeout_s``."""
    holds = {"any": any, "all": all}.get(rule)
    if holds is None:
        raise ValueError("Invalid rule. Use 'any' or 'all'.")
    deadline = time.monotonic() + timeout_s
    while not holds(check(driver, elements, visible)):
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Timeout reached: rule '{rule}' not met (visible={visible}): {elements}")
        time.sleep(_POLL_INTERVAL_S)


def bbox(element: Any) -> tuple[tuple[int, int], tuple[int, int]] | None:
    """``element``'s box on the page: a match found in a frame is moved from its frame's viewport onto the page."""
    box = utils.bbox_from_webelement_like(element)
    if box is None or not hasattr(element, _VIEW):
        return box
    view = getattr(element, _VIEW)
    if view is None:
        return None  # its iframe does not render
    (x1, y1), (x2, y2) = box
    left, top, right, bottom = view.on_page(x1, y1, x2, y2)
    return (round(left), round(top)), (round(right), round(bottom))


def bboxes(locate: Callable[[str], Any], elements: list[str]) -> list[tuple[tuple[int, int], tuple[int, int]] | None]:
    """Each element's box on the page, or ``None`` when locating it finds nothing or fails."""
    boxes = []
    for element in elements:
        try:
            boxes.append(bbox(locate(element)))
        except Exception:  # one element's failed lookup leaves the others' boxes
            boxes.append(None)
    return boxes


def to_top(driver: Any) -> None:
    """Switch the driver back to the top document."""
    driver.require_webdriver().switch_to.default_content()
    driver.frame_path = ()


@contextlib.contextmanager
def in_top_document(driver: Any) -> Iterator[Any]:
    """The WebDriver, switched to the top document and back into the frame of the last match afterwards."""
    webdriver = driver.require_webdriver()
    path = getattr(driver, "frame_path", ())
    webdriver.switch_to.default_content()
    try:
        yield webdriver
    finally:
        if path and not enter(webdriver, path):
            driver.frame_path = ()


def enter(webdriver: Any, path: tuple[Any, ...]) -> bool:
    """Switch from the top document through ``path``; ``False`` when an iframe on it has gone."""
    webdriver.switch_to.default_content()
    try:
        for frame in path:
            webdriver.switch_to.frame(frame)
    except _GONE:
        return False
    return True


def child_frames(webdriver: Any) -> list[tuple[Any, dict | None]]:
    """The iframe elements of the document the driver is in, each with its ``FRAME_BOX_JS`` box (None: not rendered)."""
    try:
        frames, boxes = webdriver.execute_script(_CHILD_FRAMES_JS)
    except WebDriverException as e:
        raise_if_session_dead(e)
        return []  # the document went away while we looked
    return list(zip(frames, boxes))


def _first_in_frames(
    driver: Any, webdriver: Any, element: str, strict: bool, index: int, on_screen: bool,
) -> tuple[Any | None, int]:
    """The ``index``-th match counted through the top document and then each frame, and the matches counted."""
    seen = 0
    for scope, rest in _scopes(webdriver, element.strip(), on_screen):
        match, found = _first_match(webdriver, _queries(rest, strict), index - seen, on_screen, scope.view)
        if match is not None:
            if scope.path:
                setattr(match, _VIEW, scope.view)
            driver.frame_path = scope.path
            return match, seen + found
        seen += found
    to_top(driver)
    return None, seen


def _scopes(webdriver: Any, element: str, on_screen: bool) -> Iterator[tuple[_Scope, str]]:
    """Each document to look in with the locator to look for there, the driver switched into it when it comes out.

    A document's frames are listed only once nothing in it matched, so a page that answers costs no frame lookup.
    An on-screen lookup leaves out frames whose iframe does not render.
    """
    webdriver.switch_to.default_content()
    if frame_step(element):
        named = _named(webdriver, element, on_screen)
        if named is not None:
            yield named
        return
    pending = deque([_Scope()])
    while pending:
        scope = pending.popleft()
        if scope.path and not enter(webdriver, scope.path):
            continue
        yield scope, element
        pending.extend(_child_scopes(webdriver, scope, on_screen))


def _child_scopes(webdriver: Any, scope: _Scope, on_screen: bool) -> list[_Scope]:
    """The frames of ``scope``, which the driver is in; on screen, only those whose iframe renders."""
    children = []
    for frame, box in child_frames(webdriver):
        view = scope.view.child(box) if box and scope.view is not None else None
        if view is not None or not on_screen:
            children.append(_Scope((*scope.path, frame), view))
    return children


def _named(webdriver: Any, element: str, on_screen: bool) -> tuple[_Scope, str] | None:
    """The frame the ``frame=`` steps of ``element`` name, entered, and the locator left after them."""
    scope = _Scope()
    while step := frame_step(element):
        locator, element = step
        frame = _iframe(webdriver, locator)
        box = webdriver.execute_script(_FRAME_BOX, frame) if frame is not None else None
        view = scope.view.child(box) if box and scope.view is not None else None
        # An on-screen lookup finds nothing while an iframe on its way is hidden.
        if frame is None or (on_screen and view is None):
            return None
        try:
            webdriver.switch_to.frame(frame)
        except _GONE:
            return None
        scope = _Scope((*scope.path, frame), view)
    return scope, element


def _iframe(webdriver: Any, locator: str) -> Any | None:
    """The first iframe or frame element ``locator`` finds in the document the driver is in."""
    for query in _queries(locator, strict=False):
        for match in _matches(webdriver, query, False, None):
            with contextlib.suppress(StaleElementReferenceException):
                if match.tag_name.lower() in _FRAME_TAGS:
                    return match
    return None


def _first_match(
    webdriver: Any, queries: list[tuple[str, str]], index: int, on_screen: bool, view: FrameView | None,
) -> tuple[Any | None, int]:
    counted = 0
    for query in queries:
        matches = _matches(webdriver, query, on_screen, view)
        if len(matches) > index:
            return matches[index], len(matches)
        counted = counted or len(matches)  # the most specific query that matches is what the document holds
    return None, counted


def _matches(webdriver: Any, query: tuple[str, str], on_screen: bool, view: FrameView | None) -> list[Any]:
    """What ``query`` finds; on screen, only the matches whose shown part meets where their document shows."""
    try:
        matches = webdriver.find_elements(*query)
        if on_screen and matches:
            parts = webdriver.execute_script(_ON_SCREEN_PARTS, matches)
            matches = [match for match, part in zip(matches, parts) if view is not None and view.shows(part)]
    except (InvalidSelectorException, StaleElementReferenceException):
        return []
    return matches


def _strict_element_match(driver: Any) -> bool:
    try:
        return bool(driver.event_sdk.config_handler.config.strict_element_match)
    except AttributeError:
        return False


def _queries(element: str, strict: bool) -> list[tuple[str, str]]:
    """The lookups ``element`` may mean, most specific first."""
    element_type = utils.determine_element_type(element)
    if element_type == "CSS":
        return [(By.CSS_SELECTOR, utils.without_prefix(element, "css="))]
    if element_type == "XPath":
        return [(By.XPATH, utils.without_prefix(element, utils.XPATH_PREFIX))]
    if element_type != "Text":
        return []
    value = utils.without_prefix(element, "text=")
    literal = utils.xpath_literal(value)
    exact = (By.XPATH, f"{_RENDERED}[normalize-space(text())={literal}]")
    if strict:
        return [exact]
    return [
        exact, (By.XPATH, f"{_RENDERED}[contains(text(), {literal})]"),
        (By.ID, value), (By.NAME, value), (By.CLASS_NAME, value), (By.TAG_NAME, value),
        (By.LINK_TEXT, value), (By.PARTIAL_LINK_TEXT, value), (By.CSS_SELECTOR, value), (By.XPATH, value),
    ]
