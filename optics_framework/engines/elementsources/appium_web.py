import contextlib
import time
from typing import Any, Iterator
from appium.webdriver.common.appiumby import AppiumBy
from selenium.common.exceptions import WebDriverException
from selenium.webdriver.remote.command import Command
from optics_framework.common import utils
from optics_framework.common.elementsource_interface import ElementSourceInterface, ScreenPoint
from optics_framework.common.error import Code, ElementNotFound, OpticsError
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.session_liveness import raise_if_session_dead
from optics_framework.common.strategies import drop_held_frames, view_held
from optics_framework.common.page_masking import masked_page
from optics_framework.engines.elementsources.playwright_page_source import BOUNDS_JS, SUGGEST_LOCATORS_JS, WebDomInspector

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
_TYPING_FIELD = (
    "textarea, [contenteditable]:not([contenteditable=false]), input:not([type=checkbox], [type=radio], [type=button],"
    " [type=submit], [type=reset], [type=file], [type=range], [type=color], [type=image], [type=hidden])"
)
# iOS can raise the keyboard a second after typing ends, scrolling the page; until then the viewport is near full height.
_KEYBOARD_PENDING_JS = (
    "const a = document.activeElement, v = window.visualViewport;"
    f"return !!v && !!a && a !== arguments[0] && v.height > innerHeight * 0.8 && a.matches('{_TYPING_FIELD}');"
)
# Android raises it seconds after typing ends, with no sign that it is on its way, over a target measured meanwhile.
# Focusing a field or typing starts an interaction; while a typing field other than the target keeps focus, the first
# lookup of each interaction waits for the keyboard.
_ANDROID_KEYBOARD_DUE_JS = (
    "if (!window.__opticsInteraction) { window.__opticsInteraction = 1;"
    " const next = () => { window.__opticsInteraction += 1; };"
    " document.addEventListener('focusin', next, true); document.addEventListener('input', next, true); }"
    "const a = document.activeElement, waited = window.__opticsWaited;"
    f"return !!window.visualViewport && !!a && a !== arguments[0] && a.matches('{_TYPING_FIELD}')"
    " && !(waited && waited.field === a && waited.interaction === window.__opticsInteraction);"
)
# Until a keyboard is up and the viewport and the target's rect have held still for the quiet time, or for the cap. The
# field keeps focus. The interaction counts as waited for as it was when the wait began, so typing meanwhile arms another.
# ``moved``: the viewport or the target ended the wait elsewhere than it began, so what a screen held before is stale.
_ANDROID_KEYBOARD_SETTLE_JS = (
    "const target = arguments[0], capMs = arguments[1], quietMs = arguments[2], done = arguments[arguments.length - 1];"
    "const field = document.activeElement, interaction = window.__opticsInteraction, v = window.visualViewport;"
    "const start = performance.now(), geometry = () => { const r = target.getBoundingClientRect();"
    " return [v.width, v.height, v.offsetLeft, v.offsetTop, v.pageLeft, v.pageTop, r.left, r.top, r.width, r.height]"
    ".map(Math.round).join(' '); };"
    "const first = geometry(); let last = first, still = start;"
    "(function look() {"
    " const now = performance.now(), seen = geometry();"
    " if (seen !== last) { last = seen; still = now; }"
    " const up = v.height < innerHeight * 0.8;"
    " const reason = up && now - still >= quietMs ? 'settled' : now - start >= capMs ? 'timeout' : '';"
    " if (!reason) { setTimeout(look, 50); return; }"
    " window.__opticsWaited = {field, interaction};"
    " done({reason, ms: Math.round(now - start), moved: last !== first});"
    "})();"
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
# A bound, not a measured limit. On a GitHub-hosted emulator the keyboard came 1.2 to 6 s after typing, and the wait
# began 1 to 2 s after typing.
_ANDROID_KEYBOARD_WAIT_MS = 6000
_ANDROID_KEYBOARD_QUIET_MS = 500
_SCRIPT_TIMEOUT_MARGIN_MS = 10000


@contextlib.contextmanager
def _script_timeout_at_least(driver: Any, ms: int) -> Iterator[None]:
    """The session's script timeout raised to ``ms`` for the block when it is lower, and restored after, even on error."""
    previous = driver.execute(Command.GET_TIMEOUTS)["value"].get("script")
    raised = previous is not None and previous < ms
    if raised:
        driver.execute(Command.SET_TIMEOUTS, {"script": ms})
    try:
        yield
    finally:
        if raised:
            driver.execute(Command.SET_TIMEOUTS, {"script": previous})


class AppiumWeb(ElementSourceInterface, WebDomInspector):
    """Finds CSS and DOM XPath locators in the foreground browser or WebView and returns screen coordinates, so actions stay native."""

    REQUIRED_DRIVER_TYPE = "appium"
    SUPPLEMENTS_SCREEN_ELEMENTS = True

    def __init__(self, driver: Any = None):
        self.driver = driver

    def capture(self):
        raise NotImplementedError("AppiumWeb does not capture screenshots.")

    def get_interactive_elements(self, filter_config: list[str] | None = None, compact: bool = False) -> list:
        """The whole web page the app in front shows, in screen coordinates; out-of-view elements are ``offscreen``."""
        if not self._reads_native_screen():
            return []
        with self.driver.web_context() as driver:
            self.tree, _ = masked_page(driver.page_source)
            return self._web_interactive_elements(filter_config, compact)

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
        return self.driver.web_rects_to_screen(rects), found or [None] * len(xpaths)

    def can_locate(self, element: str) -> bool:
        return self._dom_query(element) is not None and self._reads_native_screen()

    def _reads_native_screen(self) -> bool:
        # A browser or autoWebview session already reads the page through the native sources; leaving it
        # through web_context would drop it to NATIVE_APP.
        return self.driver is not None and self.driver.native_ui_platform() is not None

    def locate(self, element: str, index: int | None = None) -> ScreenPoint | None:
        if not self.can_locate(element):
            return None
        query = self._dom_query(element)
        with self.driver.web_context([query]) as driver:
            matches = driver.find_elements(*query)
            position = index or 0
            if not matches:
                raise ElementNotFound(element)
            if not 0 <= position < len(matches):
                raise OpticsError(
                    Code.E0201,
                    message=f"'{element}' matched {len(matches)} web element(s); index {position} is out of range.",
                )
            target = matches[position]
            if not target.is_displayed():
                raise OpticsError(Code.E0201, message=f"'{element}' is in the page but not displayed.")
            platform = self.driver.native_ui_platform()
            if platform == "ios":
                self._await_keyboard(driver, target)
            if view_held():
                if not driver.execute_script(_CENTER_IN_VIEWPORT_JS, target):
                    raise ElementNotFound(element)  # in the page, but the screen must stay where it is
            else:
                # Android's late keyboard moves the page as a scroll does: waited for only where the page may move.
                keyboard_moved = platform == "android" and self._await_android_keyboard(driver, target)
                moved = driver.execute_script(_CENTER_JS, target)
                if self._uncover(driver, target) or moved or keyboard_moved:
                    drop_held_frames()
            rect = self._settled_rect(target)
            text, reachable, enabled, checked = driver.execute_script(_TEXT_REACH_AND_STATE_JS, target)
        return ScreenPoint(
            rect["x"] + rect["width"] // 2, rect["y"] + rect["height"] // 2,
            text=text, covered=not reachable, enabled=enabled, checked=checked,
        )

    @staticmethod
    def _await_keyboard(driver: Any, target: Any) -> None:
        deadline = time.monotonic() + _SETTLE_TIMEOUT_S
        while time.monotonic() < deadline and driver.execute_script(_KEYBOARD_PENDING_JS, target):
            time.sleep(_SETTLE_INTERVAL_S)

    @staticmethod
    def _await_android_keyboard(driver: Any, target: Any) -> bool:
        """Wait, once per interaction with the focused field, for a keyboard Android may still raise over ``target``;
        whether the viewport or ``target`` moved meanwhile."""
        if not driver.execute_script(_ANDROID_KEYBOARD_DUE_JS, target):
            return False
        try:
            with _script_timeout_at_least(driver, _ANDROID_KEYBOARD_WAIT_MS + _SCRIPT_TIMEOUT_MARGIN_MS):
                result = driver.execute_async_script(
                    _ANDROID_KEYBOARD_SETTLE_JS, target, _ANDROID_KEYBOARD_WAIT_MS, _ANDROID_KEYBOARD_QUIET_MS
                )
        except WebDriverException as e:
            # A page that navigates away ends the wait; the target is measured, or found gone, next. Whatever the page
            # did meanwhile is unknown, so it counts as moved.
            raise_if_session_dead(e)
            internal_logger.debug(f"AppiumWeb: the wait for Android's keyboard ended early: {e.msg}")
            return True
        internal_logger.debug(f"AppiumWeb: waited for Android's keyboard: {result}")
        return result["moved"]

    @staticmethod
    def _uncover(driver: Any, target: Any) -> bool:
        """Close the on-screen keyboard when it covers ``target`` at the end of the page, where scrolling cannot;
        whether it did."""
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
        queries = [self._dom_query(element) for element in elements]
        if not self._reads_native_screen():
            return [False] * len(queries)
        check = self._is_visible if visible else self._is_present
        try:
            with self.driver.web_context([query for query in queries if query is not None]) as driver:
                return [query is not None and check(driver, query) for query in queries]
        except OpticsError as e:
            raise_if_session_dead(e)
            internal_logger.debug(f"AppiumWeb: no web content to check yet: {e}")
        except WebDriverException as e:
            # A browser still opening a tab, registering its web view or changing the page mid-check fails this way.
            raise_if_session_dead(e)
            internal_logger.debug(f"AppiumWeb: the page could not be read yet: {e.msg}")
        return [False] * len(queries)

    @staticmethod
    def _is_present(driver: Any, query: tuple[str, str]) -> bool:
        return bool(driver.find_elements(*query))

    @staticmethod
    def _is_visible(driver: Any, query: tuple[str, str]) -> bool:
        return any(
            match.is_displayed() and driver.execute_script(_IN_VIEWPORT_JS, match)
            for match in driver.find_elements(*query)
        )

    @staticmethod
    def _dom_query(element: str) -> tuple[str, str] | None:
        element_type = utils.determine_element_type(element)
        if element_type == "CSS":
            return AppiumBy.CSS_SELECTOR, utils.without_prefix(element, "css=")
        if element_type == "XPath":
            xpath = utils.web_xpath(utils.without_prefix(element, "xpath="))
            return None if xpath is None else (AppiumBy.XPATH, xpath)
        return None
