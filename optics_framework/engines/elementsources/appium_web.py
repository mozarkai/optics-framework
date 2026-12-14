import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from appium.webdriver.common.appiumby import AppiumBy
from selenium.common.exceptions import NoSuchFrameException, StaleElementReferenceException, WebDriverException
from optics_framework.common import utils
from optics_framework.common.elementsource_interface import ElementSourceInterface, ScreenPoint
from optics_framework.common.error import Code, ElementNotFound, OpticsError
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.session_liveness import raise_if_session_dead
from optics_framework.common.strategies import drop_held_frames, view_held
from optics_framework.common.page_masking import masked_page
from optics_framework.common.web_frames import FRAME_BOX_JS, FrameView, frame_steps
from optics_framework.engines.drivers.web_visibility import VISIBLE_RECTS_JS
from optics_framework.engines.elementsources.playwright_page_source import (
    _IFRAME_LOCATOR_JS, BOUNDS_JS, SUGGEST_LOCATORS_JS, WebDomInspector,
)

_SCROLL_INTO_VIEW_JS = "arguments[0].scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});"
# Whether the scroll moved the element, and so everything a screen held before it shows.
_CENTER_JS = (
    "const e = arguments[0], was = e.getBoundingClientRect();"
    "e.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});"
    "const now = e.getBoundingClientRect(); return now.left !== was.left || now.top !== was.top;"
)
_IN_VIEWPORT_JS = (
    "const r = arguments[0].getBoundingClientRect(); const v = window.visualViewport;"
    "const left = v ? v.offsetLeft : 0; const top = v ? v.offsetTop : 0;"
    "const right = left + (v ? v.width : window.innerWidth);"
    "const bottom = top + (v ? v.height : window.innerHeight);"
    "return r.width > 0 && r.height > 0 && r.bottom > top && r.right > left"
    " && r.top < bottom && r.left < right;"
)
_CENTER_IN_VIEWPORT_JS = (
    "const r = arguments[0].getBoundingClientRect(); const v = window.visualViewport;"
    "if (!v) return true; const x = r.left + r.width / 2; const y = r.top + r.height / 2;"
    "return x >= v.offsetLeft && x <= v.offsetLeft + v.width && y >= v.offsetTop && y <= v.offsetTop + v.height;"
)
_CLOSE_KEYBOARD_JS = "document.activeElement && document.activeElement.blur();"
# iOS can raise the keyboard a second after typing ends, scrolling the page; until then the viewport is near full height.
_KEYBOARD_PENDING_JS = (
    "const a = document.activeElement, v = window.visualViewport;"
    "return !!v && !!a && a !== arguments[0] && v.height > innerHeight * 0.8 && a.matches('textarea,"
    " [contenteditable]:not([contenteditable=false]), input:not([type=checkbox], [type=radio], [type=button],"
    " [type=submit], [type=reset], [type=file], [type=range], [type=color], [type=image], [type=hidden])');"
)
# One round trip: the rects and the locators.
_INSPECT_JS = (
    f"return [({BOUNDS_JS})(arguments[0]),"
    f" arguments[1] ? ({SUGGEST_LOCATORS_JS})(arguments[1]) : null];"
)
_TEXT_REACH_AND_STATE_JS = (
    "const e = arguments[0]; const r = e.getBoundingClientRect();"
    "const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);"
    f"const text = ({utils.TEXT_OR_VALUE_JS})(e);"
    "const aria = e.getAttribute('aria-checked');"
    "return [text, !!hit && (e.contains(hit) || hit.contains(e) || hit.closest('label')?.control === e),"
    " !e.matches(':disabled') && e.getAttribute('aria-disabled') !== 'true',"
    " aria === 'true' || aria === 'false' ? aria === 'true' : !!(e.checked || e.selected)];"
)
_SETTLE_TIMEOUT_S = 2.0
_SETTLE_INTERVAL_S = 0.15
_FRAME_NODES = (AppiumBy.XPATH, "//iframe | //frame")
_FRAME_BOX = f"return ({FRAME_BOX_JS})(arguments[0]);"
_FRAME_LOCATOR = f"return ({_IFRAME_LOCATOR_JS})(arguments[0]);"
# A framed element's box in its frame's viewport, and the part of it its frame shows, or null.
_FRAMED_RECT_JS = (
    "const e = arguments[0], r = e.getBoundingClientRect();"
    f" return [r.left, r.top, r.width, r.height, ({VISIBLE_RECTS_JS})([e], true)[0]];"
)
# The top page's visual viewport as [left, top, right, bottom] in its layout viewport, or null without one.
_VISUAL_VIEWPORT_JS = (
    "const v = window.visualViewport;"
    " return v ? [v.offsetLeft, v.offsetTop, v.offsetLeft + v.width, v.offsetTop + v.height] : null;"
)
# Moves the page by a pixel and back, so it ends where it was.
_REFRESH_SCROLL_JS = "const x = scrollX, y = scrollY; scrollTo(x, y > 0 ? y - 1 : y + 1); scrollTo(x, y);"
_POINT_IN_VIEWPORT_JS = (
    "const v = window.visualViewport, x = arguments[0], y = arguments[1]; if (!v) return true;"
    " return x >= v.offsetLeft && x <= v.offsetLeft + v.width && y >= v.offsetTop && y <= v.offsetTop + v.height;"
)
# Whether the point hits the iframe, and not something over it, in the document that holds the iframe.
_HITS_IFRAME_JS = (
    "const e = arguments[0], root = e.getRootNode();"
    " return (root.elementFromPoint ? root : document).elementFromPoint(arguments[1], arguments[2]) === e;"
)
# Raised when a frame or an iframe element goes away while it is read.
_GONE = (NoSuchFrameException, StaleElementReferenceException)


@dataclass(frozen=True)
class _Frame:
    """A document of the page: the iframes to enter from the top one, where it shows, and the ``frame=`` steps to it."""

    path: tuple = ()
    view: FrameView | None = FrameView()  # None for a frame whose iframe, or one around it, does not render
    prefix: str = ""


_TOP = _Frame()


class AppiumWeb(ElementSourceInterface, WebDomInspector):
    """Finds CSS and DOM XPath locators in the foreground browser or WebView and returns screen coordinates, so actions stay native."""

    REQUIRED_DRIVER_TYPE = "appium"
    SUPPLEMENTS_SCREEN_ELEMENTS = True
    _frame: _Frame = _TOP  # the document being inspected

    def get_interactive_elements(self, filter_config: list[str] | None = None, compact: bool = False) -> list:
        """The whole web page the app in front shows, in screen coordinates; out-of-view elements are ``offscreen``."""
        if not self._reads_native_screen():
            return []
        with self.driver.web_context() as driver:
            self.tree, _ = masked_page(driver.page_source)
            self._frame = _TOP
            entries = self._web_interactive_elements(filter_config, compact)
            for frame in self._frames(driver, visible=True, named=True):
                entries += self._frame_elements(driver, frame, filter_config, compact)
            return entries

    def _frame_elements(self, driver: Any, frame: _Frame, filter_config: list[str] | None, compact: bool) -> list:
        """The elements of one frame, each located through the ``frame=`` steps to it."""
        if not frame.prefix:
            return []  # its rows would pass for top-document rows
        try:
            self._enter(driver, frame.path)
            self.tree, _ = masked_page(driver.page_source)
            self._frame = frame
            entries = self._web_interactive_elements(filter_config, compact)
        except _GONE as e:
            internal_logger.debug(f"AppiumWeb: skipping a frame that went away: {e.msg}")
            return []
        finally:
            self._frame = _TOP
        for entry in entries:
            if entry.get("loc"):
                entry["loc"] = frame.prefix + entry["loc"]
            # An xpath is only unique in its own document; callers compare rows by it and act on it without a loc.
            if entry.get("xpath"):
                entry["xpath"] = f"{frame.prefix}xpath={entry['xpath']}"
        return entries

    def _inspect_nodes(
        self, xpaths: list[str | None], locate: list[str | None]
    ) -> tuple[list[dict[str, Any] | None] | None, list[str | None]]:
        if not xpaths:
            return [], []
        try:
            rects, found = self.driver.driver.execute_script(
                _INSPECT_JS, xpaths, locate if any(locate) else None
            )
        except WebDriverException as e:
            raise_if_session_dead(e)
            internal_logger.debug(f"AppiumWeb: the page could not be measured: {e.msg}")
            return None, [None] * len(xpaths)
        if not isinstance(rects, list) or len(rects) != len(xpaths):
            internal_logger.debug("AppiumWeb: measuring the page returned a malformed payload.")
            return None, [None] * len(xpaths)
        frame = self._frame
        if frame.path:
            rects = [frame.view.place(rect) if rect else rect for rect in rects]
            self.driver.driver.switch_to.default_content()  # the screen mapping probes the top document
        try:
            return self.driver.web_rects_to_screen(rects), found or [None] * len(xpaths)
        finally:
            self._enter(self.driver.driver, frame.path)

    def can_locate(self, element: str) -> bool:
        return self._framed_query(element) is not None and self._reads_native_screen()

    def _framed_query(self, element: str) -> tuple[list[tuple[str, str]], tuple[str, str]] | None:
        """The iframe queries ``element``'s ``frame=`` steps name, outermost first, and the query inside them."""
        frames, rest = frame_steps(element.strip())
        queries = [self._dom_query(frame) for frame in frames]
        query = self._dom_query(rest)
        if query is None or None in queries:
            return None
        return queries, query

    def _reads_native_screen(self) -> bool:
        # A browser or autoWebview session already reads the page through the native sources; leaving it
        # through web_context would drop it to NATIVE_APP.
        return self.driver is not None and self.driver.native_ui_platform() is not None

    def locate(self, element: str, index: int | None = None) -> ScreenPoint | None:
        if not self.can_locate(element):
            return None
        _, query = self._framed_query(element)
        position = index or 0

        def holds(page: Any) -> bool:  # on iOS, the page to read is the first where this lookup finds it displayed
            target = self._nth(page, element, query, position)[0]
            return target is not None and target.is_displayed()

        with self.driver.web_context(holds) as driver:
            target, frame, counted = self._nth(driver, element, query, position)
            if target is None:
                if not counted:
                    raise ElementNotFound(element)
                raise OpticsError(
                    Code.E0201,
                    message=f"'{element}' matched {counted} web element(s); index {position} is out of range.",
                )
            if not target.is_displayed():
                raise OpticsError(Code.E0201, message=f"'{element}' is in the page but not displayed.")
            if self.driver.native_ui_platform() == "ios":
                self._await_keyboard(driver, target)
            rect = self._shown_rect(driver, element, target, frame)
            text, reachable, enabled, checked = driver.execute_script(_TEXT_REACH_AND_STATE_JS, target)
            if reachable and frame.path:
                reachable = self._reaches_through_frames(driver, target, frame.path)
        return ScreenPoint(
            rect["x"] + rect["width"] // 2, rect["y"] + rect["height"] // 2,
            text=text, covered=not reachable, enabled=enabled, checked=checked,
        )

    def _shown_rect(self, driver: Any, element: str, target: Any, frame: _Frame) -> dict:
        """Screen rect of ``target``, scrolled into view unless the view is held."""
        if frame.path:
            return self._framed_rect(driver, element, target, frame)
        if view_held():
            if not driver.execute_script(_CENTER_IN_VIEWPORT_JS, target):
                raise ElementNotFound(element)  # in the page, but the screen must stay where it is
        else:
            moved = driver.execute_script(_CENTER_JS, target)
            if self._uncover(driver, target) or moved:
                drop_held_frames()
        return self._settled_rect(target)

    def _nth(self, driver: Any, element: str, query: tuple[str, str], position: int) -> tuple[Any, _Frame, int]:
        """The ``position``-th match counted through the top document and then each frame, with the context left in
        its frame, and the matches counted."""
        seen = 0
        for frame in self._scopes(driver, element, visible=True):
            matches = self._matches(driver, frame, query)
            if 0 <= position - seen < len(matches):
                return matches[position - seen], frame, seen + len(matches)
            seen += len(matches)
        return None, _TOP, seen

    def _matches(self, driver: Any, frame: _Frame, query: tuple[str, str]) -> list:
        try:
            self._enter(driver, frame.path)
            return driver.find_elements(*query)
        except _GONE:
            return []  # the frame went away while it was read

    def _scopes(self, driver: Any, element: str, visible: bool) -> Iterator[_Frame]:
        """Where to look for ``element``: the top document, then each frame, unless ``frame=`` names one.

        A visible match must have a rendered iframe, so frames whose iframe is hidden are left out of a visible lookup.
        """
        frames, _ = frame_steps(element.strip())
        if frames:
            named = self._named_frame(driver, frames, visible)
            if named is not None:
                yield named
            return
        yield _TOP
        yield from self._frames(driver, visible)

    def _named_frame(self, driver: Any, frames: list[str], visible: bool) -> _Frame | None:
        """The frame ``frame=`` steps name, each iframe the first match in its parent, or ``None`` once one is missing."""
        frame = _TOP
        for locator in frames:
            iframe = next(iter(self._matches(driver, frame, self._dom_query(locator))), None)
            if iframe is None:
                return None
            frame = self._child(driver, frame, iframe, visible, named=False)
            if frame is None:
                return None
        return frame

    def _frames(self, driver: Any, visible: bool, named: bool = False) -> Iterator[_Frame]:
        """Each child frame of the page, parents first; with ``visible``, only those whose iframes all render."""
        pending = [_TOP]
        while pending:
            parent = pending.pop(0)
            for iframe in self._matches(driver, parent, _FRAME_NODES):
                self._enter(driver, parent.path)  # the caller may have entered a frame since
                child = self._child(driver, parent, iframe, visible, named)
                if child is not None:
                    yield child
                    pending.append(child)

    @staticmethod
    def _child(driver: Any, parent: _Frame, iframe: Any, visible: bool, named: bool) -> _Frame | None:
        """The frame ``iframe`` holds, read with the context in ``parent``; ``None`` when it is hidden and ``visible``."""
        try:
            box = driver.execute_script(_FRAME_BOX, iframe)
            locator = driver.execute_script(_FRAME_LOCATOR, iframe) if named else None
        except _GONE:
            return None
        if box is None and visible:
            return None
        view = parent.view.child(box) if box is not None and parent.view is not None else None
        prefix = f"{parent.prefix}{utils.FRAME_PREFIX}{locator}{utils.FRAME_SEPARATOR}" if locator and (parent.prefix or not parent.path) else ""
        return _Frame((*parent.path, iframe), view, prefix)

    @staticmethod
    def _enter(driver: Any, path: tuple) -> None:
        driver.switch_to.default_content()
        for iframe in path:
            driver.switch_to.frame(iframe)

    def _framed_rect(self, driver: Any, element: str, target: Any, frame: _Frame) -> dict:
        """Screen rect of ``target`` in ``frame``, scrolled into view unless the view is held; the context stays in it."""
        if view_held():
            if not self._framed_shown(driver, target, frame.path):
                raise ElementNotFound(element)  # in the page, but the screen must stay where it is
        else:
            # Scrolling a framed element also scrolls the documents around it, which the frame cannot tell.
            driver.execute_script(_SCROLL_INTO_VIEW_JS, target)
            self._uncover_framed(driver, target, frame.path)
            drop_held_frames()
            # Chrome's accessibility tree misses the page scroll a framed element's scrollIntoView makes,
            # so the probe would map the page at its old offset; a scroll of the page itself refreshes it.
            driver.switch_to.default_content()
            driver.execute_script(_REFRESH_SCROLL_JS)
            self._enter(driver, frame.path)
            if not self._framed_shown(driver, target, frame.path):
                raise OpticsError(Code.E0201, message=f"'{element}' is in the page but not displayed.")
        previous, rect = None, self._framed_screen_rect(driver, target, frame.path)
        deadline = time.monotonic() + _SETTLE_TIMEOUT_S
        while rect != previous and time.monotonic() < deadline:
            time.sleep(_SETTLE_INTERVAL_S)
            previous, rect = rect, self._framed_screen_rect(driver, target, frame.path)
        if rect is None:
            raise OpticsError(Code.E0201, message=f"'{element}' is in a frame that is hidden or has gone.")
        return rect

    def _framed_page_rect(self, driver: Any, target: Any, path: tuple) -> tuple[FrameView, dict] | None:
        """The view of ``target``'s frame and its box on the top page, its iframes measured again from the top; the
        context ends in its frame."""
        view = self._view_of(driver, path)
        if view is None:
            return None
        left, top, width, height, part = driver.execute_script(_FRAMED_RECT_JS, target)
        return view, view.place({"x": left, "y": top, "width": width, "height": height, "part": part})

    def _view_of(self, driver: Any, path: tuple) -> FrameView | None:
        view = FrameView()
        driver.switch_to.default_content()
        for iframe in path:
            box = driver.execute_script(_FRAME_BOX, iframe)
            if box is None:
                return None
            view = view.child(box)
            driver.switch_to.frame(iframe)
        return view

    def _framed_screen_rect(self, driver: Any, target: Any, path: tuple) -> dict | None:
        framed = self._framed_page_rect(driver, target, path)
        if framed is None:
            return None
        _, placed = framed
        driver.switch_to.default_content()
        try:
            return self.driver.web_page_rect_to_screen(
                {key: placed[key] for key in ("x", "y", "width", "height")}
            )
        finally:
            self._enter(driver, path)

    def _framed_shown(self, driver: Any, target: Any, path: tuple) -> bool:
        """Whether ``target``'s centre, where an action lands, shows through its iframes and inside the top page's
        visual viewport."""
        framed = self._framed_page_rect(driver, target, path)
        if framed is None:
            return False
        view, placed = framed
        x, y = placed["x"] + placed["width"] / 2, placed["y"] + placed["height"] / 2
        if placed["offscreen"] or not view.holds(x, y):
            return False
        driver.switch_to.default_content()
        try:
            return bool(driver.execute_script(_POINT_IN_VIEWPORT_JS, x, y))
        finally:
            self._enter(driver, path)

    def _reaches_through_frames(self, driver: Any, target: Any, path: tuple) -> bool:
        """Whether ``target``'s centre hits each iframe around it in that iframe's document, so nothing over a frame
        covers it; the context ends in its frame."""
        left, top, width, height, _ = driver.execute_script(_FRAMED_RECT_JS, target)
        x, y = left + width / 2, top + height / 2
        try:
            for depth in range(len(path), 0, -1):
                iframe = path[depth - 1]
                self._enter(driver, path[: depth - 1])
                box = driver.execute_script(_FRAME_BOX, iframe)
                if box is None:
                    return False
                x, y = box["x"] + x * box["sx"], box["y"] + y * box["sy"]
                if not driver.execute_script(_HITS_IFRAME_JS, iframe, x, y):
                    return False
            return True
        finally:
            self._enter(driver, path)

    def _uncover_framed(self, driver: Any, target: Any, path: tuple) -> None:
        """``_uncover`` for a framed element: its frame's own viewport does not shrink for the keyboard."""
        if self._framed_shown(driver, target, path):
            return
        driver.execute_script(_CLOSE_KEYBOARD_JS)  # focus inside the frame
        driver.switch_to.default_content()
        try:
            driver.execute_script(_CLOSE_KEYBOARD_JS)  # focus in the top document, which the frame's blur leaves
        finally:
            self._enter(driver, path)
        deadline = time.monotonic() + _SETTLE_TIMEOUT_S
        while time.monotonic() < deadline and not self._framed_shown(driver, target, path):
            time.sleep(_SETTLE_INTERVAL_S)
            driver.execute_script(_SCROLL_INTO_VIEW_JS, target)

    @staticmethod
    def _await_keyboard(driver: Any, target: Any) -> None:
        deadline = time.monotonic() + _SETTLE_TIMEOUT_S
        while time.monotonic() < deadline and driver.execute_script(_KEYBOARD_PENDING_JS, target):
            time.sleep(_SETTLE_INTERVAL_S)

    @staticmethod
    def _uncover(driver: Any, target: Any) -> bool:
        """Close the on-screen keyboard if it covers ``target`` at the end of the page; returns whether it did."""
        if driver.execute_script(_CENTER_IN_VIEWPORT_JS, target):
            return False
        driver.execute_script(_CLOSE_KEYBOARD_JS)
        deadline = time.monotonic() + _SETTLE_TIMEOUT_S
        while time.monotonic() < deadline and not driver.execute_script(_CENTER_IN_VIEWPORT_JS, target):
            time.sleep(_SETTLE_INTERVAL_S)
            driver.execute_script(_SCROLL_INTO_VIEW_JS, target)
        return True

    def _settled_rect(self, target: Any) -> dict:
        """Screen rect once it holds still: Chrome slides its toolbar away after a scroll ends."""
        previous, rect = None, self.driver.web_element_screen_rect(target)
        deadline = time.monotonic() + _SETTLE_TIMEOUT_S
        while rect != previous and time.monotonic() < deadline:
            time.sleep(_SETTLE_INTERVAL_S)
            previous, rect = rect, self.driver.web_element_screen_rect(target)
        return rect

    def assert_elements(self, elements: Any, timeout: int = 30, rule: str = "any") -> tuple[bool, str]:
        return self._assert_once(elements, rule, visible=False)

    def assert_elements_visible(self, elements: Any, timeout: int = 30, rule: str = "any") -> tuple[bool, str]:
        return self._assert_once(elements, rule, visible=True)

    def _assert_once(self, elements: Any, rule: str, visible: bool) -> tuple[bool, str]:
        """One look; the strategy layer owns waiting."""
        if rule not in ("any", "all"):
            raise ValueError("Invalid rule. Use 'any' or 'all'.")
        if not (all if rule == "all" else any)(self.check_elements(elements, visible)):
            raise TimeoutError(f"Web elements not found based on rule '{rule}': {elements}")
        return True, utils.get_timestamp()

    def check_elements(self, elements: list[str], visible: bool = False) -> list[bool]:
        """One look at the page in front; a page that cannot be read yet counts as no match."""
        queries = [self._framed_query(element) for element in elements]
        if not self._reads_native_screen():
            return [False] * len(queries)

        def found(page: Any) -> list[bool]:
            return [
                framed is not None and self._holds(page, element, framed[1], visible)
                for element, framed in zip(elements, queries)
            ]

        try:
            with self.driver.web_context(lambda page: any(found(page))) as driver:
                return found(driver)
        except OpticsError as e:
            raise_if_session_dead(e)
            internal_logger.debug(f"AppiumWeb: no web content to check yet: {e}")
        except WebDriverException as e:
            # A browser still opening a tab, registering its web view or changing the page mid-check fails this way.
            raise_if_session_dead(e)
            internal_logger.debug(f"AppiumWeb: the page could not be read yet: {e.msg}")
        return [False] * len(queries)

    def _holds(self, driver: Any, element: str, query: tuple[str, str], visible: bool) -> bool:
        """Whether the top document or a frame holds a match, with ``visible`` one that shows on the screen."""
        for frame in self._scopes(driver, element, visible):
            matches = self._matches(driver, frame, query)
            if matches and (not visible or any(self._shown(driver, match, frame) for match in matches)):
                return True
        return False

    def _shown(self, driver: Any, match: Any, frame: _Frame) -> bool:
        if not match.is_displayed():
            return False
        if not frame.path:
            return bool(driver.execute_script(_IN_VIEWPORT_JS, match))
        *_, part = driver.execute_script(_FRAMED_RECT_JS, match)
        if frame.view is None or not frame.view.shows(part):
            return False
        driver.switch_to.default_content()
        try:
            viewport = driver.execute_script(_VISUAL_VIEWPORT_JS)
        finally:
            self._enter(driver, frame.path)
        return frame.view.within(viewport).shows(part)

    @staticmethod
    def _dom_query(element: str) -> tuple[str, str] | None:
        element_type = utils.determine_element_type(element)
        if element_type == "CSS":
            return AppiumBy.CSS_SELECTOR, utils.without_prefix(element, "css=")
        if element_type == "XPath":
            xpath = utils.web_xpath(utils.without_prefix(element, "xpath="))
            return None if xpath is None else (AppiumBy.XPATH, xpath)
        return None
