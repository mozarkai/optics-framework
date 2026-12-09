import functools
import json
import re
import shlex
import subprocess  # nosec
import time
import uuid
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from collections.abc import Callable, Iterator, Sequence
from typing import Any, ClassVar, Dict, List, Optional
from lxml import etree  # type: ignore
from urllib.parse import urlsplit, urlunsplit
from appium import webdriver
from appium.common.exceptions import NoSuchContextException
from appium.webdriver.appium_connection import AppiumConnection
from appium.webdriver.webdriver import WebDriver
from appium.webdriver.client_config import AppiumClientConfig
from appium.webdriver.errorhandler import MobileErrorHandler
from selenium.common import WebDriverException
from selenium.webdriver.remote.errorhandler import ErrorHandler
from selenium.common.exceptions import (
    InvalidElementStateException,
    InvalidSelectorException,
    InvalidSessionIdException,
    NoSuchWindowException,
    TimeoutException,
    UnknownMethodException,
)
from appium.webdriver.mobilecommand import MobileCommand
from appium.options.android.uiautomator2.base import UiAutomator2Options
from appium.webdriver.common.appiumby import AppiumBy
from selenium.webdriver.common.action_chains import ActionChains  # type: ignore
from selenium.webdriver.common.actions.action_builder import ActionBuilder  # type: ignore
from selenium.webdriver.common.actions.pointer_input import PointerInput  # type: ignore
from selenium.webdriver.common.actions import interaction  # type: ignore
from selenium.webdriver.common.actions.wheel_input import ScrollOrigin  # type: ignore
from selenium.webdriver.common.keys import Keys  # type: ignore
from selenium.webdriver.remote.command import Command
from optics_framework.common.caller_policy import refuse_private_driver_url, remote_webdriver_connection
from optics_framework.common.driver_interface import DriverInterface, StepObservation
from optics_framework.common.popup_screen import PopupScreen
from optics_framework.common.permissions import android_permissions
from optics_framework.common.logging_config import internal_logger, redact_secret_values
from optics_framework.common import test_context, utils
from optics_framework.common.utils import (
    DEFAULT_APPIUM_URL,
    SESSION_ID_CAPS,
    SpecialKey,
    promote_appium_options,
    redact_url,
    server_address,
    session_to_attach,
)
from optics_framework.common.eventSDK import EventSDK
from optics_framework.engines.drivers.appium_UI_helper import UIHelper
from optics_framework.engines.drivers import appium_browser_view, appium_fields, tv_page_source
from optics_framework.engines.drivers.appium_popup import ANDROID_SYSTEM_PACKAGES, AppiumScreen
from optics_framework.engines.drivers.appium_tv import TvWebApp
from optics_framework.engines.drivers.appium_platforms import (
    PlatformProfile,
    get_profile,
    normalize_platform,
    require_app_at_start,
    session_app,
    supported_platforms,
    supported_on,
    ANDROID,
    IOS,
    DESKTOP,
    MOBILE,
    POINTER,
    TIZEN,
    WEBOS,
    KEYCODE_CHORD,
    KEYCODE_RC_NAMED,
)
from optics_framework.common.error import OpticsError, Code, plain
from optics_framework.common.session_liveness import is_webdriver_server_unreachable, raise_if_session_dead
from optics_framework.common.session_logs import LogRecord, SessionLog
from optics_framework.engines.drivers.appium_logs import LOG_TYPES, SKIP_CAPTURE, AppLogcat, appium_record

_MAX_ERROR_OUTPUT_LINES = 20
_ANDROID_PACKAGE = re.compile(r"[A-Za-z]\w*(?:\.[A-Za-z]\w*)*", re.ASCII)

_CDP_EXECUTE = "opticsExecuteCdp"
# A swipe drags the content with the finger, so on a desktop the wheel turns the other way from the swipe.
_SWIPE_WHEEL = {"up": (0, 1), "down": (0, -1), "left": (1, 0), "right": (-1, 0)}
_SCROLL_WHEEL = {"down": (0, 1), "up": (0, -1), "right": (1, 0), "left": (-1, 0)}
# Android and iOS lift a list row or a draggable view only after a long press (400 to 500 ms by default), so a touch drag
# holds before it moves; a mouse drag moves at once. The pause at the end lets the target take the hover before the drop.
_TOUCH_DRAG_HOLD_S = 1.0
_DRAG_MOVE_MS = 1000
_DROP_PAUSE_S = 0.5
_XA11Y_CHORD = "xa11y: chord"
_XA11Y_TYPE_TEXT = "xa11y: typeText"
_XA11Y_LIST_WINDOWS = "xa11y: listWindows"
_XA11Y_FOCUS_WINDOW = "xa11y: focusWindow"
_XA11Y_CLOSE_WINDOW = "xa11y: closeWindow"
_NUM_PAD_KEYS = {
    **{getattr(SpecialKey, f"NUM_PAD_{n}"): getattr(Keys, f"NUMPAD{n}") for n in range(10)},
    SpecialKey.NUM_PAD_PLUS: Keys.ADD, SpecialKey.NUM_PAD_MINUS: Keys.SUBTRACT,
    SpecialKey.NUM_PAD_MULTIPLY: Keys.MULTIPLY, SpecialKey.NUM_PAD_DIVIDE: Keys.DIVIDE,
    SpecialKey.NUM_PAD_ENTER: Keys.ENTER, SpecialKey.NUM_PAD_DECIMAL: Keys.DECIMAL,
    SpecialKey.NUM_PAD_COMMA: Keys.SEPARATOR, SpecialKey.NUM_PAD_PERIOD: Keys.DECIMAL,
    SpecialKey.NUM_PAD_EQUAL: Keys.EQUALS,
}
# The desktop keys as W3C codes, which a chord and send keys both take; xa11y has no Pause key.
_W3C_KEYS = {
    key: getattr(Keys, key.name) for key in SpecialKey if hasattr(Keys, key.name) and key is not SpecialKey.PAUSE
} | _NUM_PAD_KEYS
_WEB_RECT_JS = "const r = arguments[0].getBoundingClientRect(); return [r.left, r.top, r.width, r.height];"
# An invisible, untouchable box over the visual viewport: its native rect maps the page's CSS pixels to the screen.
# It goes inside an open modal, because WebKit hides everything outside one from accessibility.
_PROBE_JS = (
    "const v = window.visualViewport, p = document.createElement('div');"
    "p.id = arguments[0]; p.setAttribute('role', 'img'); p.setAttribute('aria-label', arguments[0]);"
    "p.style.cssText = `position:fixed;left:${v.offsetLeft}px;top:${v.offsetTop}px;width:${v.width}px;"
    "height:${v.height}px;opacity:0.01;pointer-events:none;z-index:2147483647`;"
    "const modal = [...document.querySelectorAll('dialog:modal,[aria-modal=\"true\"]')]"
    ".filter(e => e.getClientRects().length).pop();"
    "(modal || document.documentElement).appendChild(p); const r = p.getBoundingClientRect();"
    "return [r.left, r.top, r.width, r.height,"
    " [v.offsetLeft, v.offsetTop, v.width, v.height, devicePixelRatio * v.scale]];"
)
_PROBE_REMOVE_JS = "document.getElementById(arguments[0])?.remove();"
_GET_CONTEXTS = "mobile: getContexts"
_SAFARI_VIEW_SERVICE = "com.apple.SafariViewService"
_ONE_PAGE_ON_SCREEN = frozenset({_SAFARI_VIEW_SERVICE, "com.apple.mobilesafari"})
# A zero-size page reports visible too: Firefox runs its translations engine in one.
_PAGE_SHOWN_JS = "return document.visibilityState === 'visible' && innerWidth > 0 && innerHeight > 0;"
_KEYBOARD_TIMEOUT_S = 2.0
_POLL_S = 0.1
_PROBE_TIMEOUT_S = 2.0
_WEB_VIEW_CLASS = {"android": "android.webkit.WebView", "ios": "XCUIElementTypeWebView"}


def _holds(rect: dict[str, Any], x: float, y: float) -> bool:
    return rect["x"] <= x < rect["x"] + rect["width"] and rect["y"] <= y < rect["y"] + rect["height"]


def _web_view_under(native: dict[str, Any], web_views: list[dict[str, Any]]) -> dict[str, Any]:
    """The web view that holds the probe's centre, so a page cannot place a tap outside its own view."""
    centre_x, centre_y = native["x"] + native["width"] / 2, native["y"] + native["height"] / 2
    web_view = next((view for view in web_views if _holds(view, centre_x, centre_y)), None)
    if web_view is None:
        raise OpticsError(Code.E0201, message="Cannot place the web element: no web view on the screen shows the page.")
    return web_view


@dataclass(frozen=True)
class _PageTransform:
    """Page CSS pixels to screen pixels, with the native web view that shows the page."""

    origin_x: float
    origin_y: float
    factor_x: float
    factor_y: float
    web_view: dict[str, int]

    def to_screen(self, rect: dict[str, Any]) -> dict[str, Any]:
        return {
            **rect,
            "x": round(self.origin_x + rect["x"] * self.factor_x),
            "y": round(self.origin_y + rect["y"] * self.factor_y),
            "width": round(rect["width"] * self.factor_x),
            "height": round(rect["height"] * self.factor_y),
        }


def _starts_in_web(caps: dict[str, Any]) -> bool:
    return bool(caps.get("browserName") or caps.get("autoWebview") or caps.get("appium:autoWebview"))


def _page_holds(driver: WebDriver, queries: Sequence[tuple[str, str]]) -> bool:
    try:
        return not queries or any(driver.find_elements(*query) for query in queries)
    except InvalidSelectorException:
        return True  # the lookup that follows reports the bad selector


def _ios_page(context: dict[str, Any]) -> tuple[str, str, str]:
    return context["id"], str(context.get("url", "")), str(context.get("title", ""))


def _ios_context_pid(context: str) -> int | None:
    """Process id in an iOS web context name, ``WEBVIEW_<pid>.<page>``."""
    try:
        return int(context.removeprefix("WEBVIEW_").split(".")[0])
    except ValueError:
        return None


def _is_app_webview_page(page: dict[str, Any]) -> bool:
    """An Android WebView describes its page in JSON (attached, visible, bounds); a browser tab does not."""
    try:
        description = json.loads(page.get("description") or "")
    except ValueError:
        return False
    return isinstance(description, dict) and "attached" in description


def _context_name(webview: dict[str, Any]) -> str | None:
    """Switchable context name of a ``mobile: getContexts`` entry; ``webview`` can be a pid (``WEBVIEW_28005``)."""
    return webview.get("webviewName") or webview.get("webview")


def _summarize_command_output(output: str, max_lines: int = _MAX_ERROR_OUTPUT_LINES) -> str:
    """Cap command output embedded in error messages so one failure can't flood the log."""
    lines = [line for line in (output or "").splitlines() if line.strip()]
    if not lines:
        return "<no output>"
    if len(lines) <= max_lines:
        return "\n".join(lines)
    half = max_lines // 2
    omitted = len(lines) - max_lines
    return "\n".join([*lines[:half], f"… ({omitted} lines omitted)", *lines[-half:]])


_SETTINGS_CAPS = ("settings", "appium:settings")


def _merge_capabilities(defaults: dict[str, Any], caps: dict[str, Any]) -> dict[str, Any]:
    """Overlay ``caps`` on ``defaults``, merging Appium settings key by key."""
    merged = {**defaults, **caps}
    settings: dict[str, Any] = {}
    for source in (defaults, caps):
        for key in _SETTINGS_CAPS:
            if isinstance(source.get(key), dict):
                settings.update(source[key])
    if settings:
        for key in _SETTINGS_CAPS:
            merged.pop(key, None)
        merged["appium:settings"] = settings
    return merged


class _QueryForwardingConnection(AppiumConnection):
    """Re-appends the server URL's query string after each command path."""

    def __init__(self, query: str, client_config: AppiumClientConfig, **kwargs: Any) -> None:
        self._forwarded_query = query
        super().__init__(client_config=client_config, **kwargs)

    def _request(self, method, url, body=None):  # type: ignore[override]
        parts = urlsplit(url)
        query = "&".join(q for q in (parts.query, self._forwarded_query) if q)
        return super()._request(method, urlunsplit(parts._replace(query=query)), body=body)


_JSON_WIRE_NO_SUCH_DRIVER = 6
_JSON_WIRE_UNKNOWN_ERROR = 13


class _HttpStatusErrorHandler(MobileErrorHandler):
    """Raises for every failed HTTP reply, as Selenium's Java client does, not only for one with a W3C ``error``.

    ``MobileErrorHandler`` returns a failed reply with no W3C ``error`` as the command's result, so a page source, a
    screenshot or a found element would be the error body and a tap would pass. BrowserStack's hub answers each
    command on a session it dropped that way: HTTP 404 and a JSON Wire body. Selenium's handler reads its JSON Wire
    status; one that names no particular error and says the session is gone becomes ``InvalidSessionIdException``."""

    def check_response(self, response: dict[str, Any]) -> None:
        super().check_response(response)
        status = response.get("status")
        # A failed reply carries its HTTP status; a 2xx reply is the parsed body, whose JSON Wire status is under 400.
        if not isinstance(status, int) or status < 400:
            return
        # A body that Selenium's handler cannot read is still a failed reply: it is raised below by its HTTP status.
        with suppress(KeyError, AttributeError, TypeError):
            try:
                ErrorHandler.check_response(self, response)
            except WebDriverException as error:
                if type(error) is WebDriverException and _names_no_session(response):
                    raise InvalidSessionIdException(msg=error.msg, stacktrace=error.stacktrace) from error
                raise
        raise WebDriverException(msg=f"The server answered HTTP {status}: {str(response.get('value'))[:300]}")


def _names_no_session(response: dict[str, Any]) -> bool:
    """A JSON Wire reply is for the session it names, so NoSuchDriver (6) or an unnamed error without sessionId has no session."""
    try:
        body = json.loads(response.get("value") or "")
    except (TypeError, ValueError):
        return False
    if not isinstance(body, dict):
        return False
    code = body.get("status")
    if code == _JSON_WIRE_NO_SUCH_DRIVER:
        return True
    return code in (None, _JSON_WIRE_UNKNOWN_ERROR) and "sessionId" in body and not body["sessionId"]


_MISSING_DRIVER = re.compile(r"Could not find a driver for automationName '([^']*)'")
_APP_HINT = "Make sure that the app is installed on the device and that its package name or bundle id is correct."
_LAUNCH_SETTLE_S = 5.0
_LAUNCH_POLL_S = 0.5
_IOS_HOME = "com.apple.springboard"


def _command_executor_and_config(
    server_url: str,
    timeout: int,
    *,
    remote: bool = False,
    addresses: tuple[str, ...] = (),
) -> tuple[str | AppiumConnection, AppiumClientConfig | None]:
    """The ``command_executor`` and ``client_config`` to hand ``webdriver.Remote``.

    A connection built here holds its own client config, so none is returned with it.
    """
    if "?" not in server_url and "#" not in server_url:
        cfg = AppiumClientConfig(remote_server_addr=server_url, timeout=timeout)
        if remote:
            return remote_webdriver_connection(AppiumConnection, server_url, addresses, client_config=cfg), None
        return server_url, cfg
    parts = urlsplit(server_url)
    base_url = urlunsplit(parts._replace(query="", fragment=""))
    cfg = AppiumClientConfig(remote_server_addr=base_url, timeout=timeout)
    if remote:
        return remote_webdriver_connection(_QueryForwardingConnection, server_url, addresses, parts.query, cfg), None
    connection = _QueryForwardingConnection(parts.query, cfg)
    return connection, None


def _on_tv(method: Callable[..., Any]) -> Callable[..., Any]:
    """Runs the TV web app's method of the same name when the session is a TV."""
    @functools.wraps(method)
    def wrapper(self: "Appium", *args: Any, **kwargs: Any) -> Any:
        tv = self._tv_app()
        return method(self, *args, **kwargs) if tv is None else getattr(tv, method.__name__)(*args, **kwargs)

    wrapper._runs_on_tv = True  # type: ignore[attr-defined]
    return wrapper


def _wheel(driver: WebDriver, x: float, y: float, dx: float, dy: float) -> None:
    ActionChains(driver).scroll_from_origin(ScrollOrigin.from_viewport(int(x), int(y)), int(dx), int(dy)).perform()


def _part_inside(rect: dict, area: dict) -> dict | None:
    if not (rect["x"] < area["x"] + area["width"] and rect["x"] + rect["width"] > area["x"]
            and rect["y"] < area["y"] + area["height"] and rect["y"] + rect["height"] > area["y"]):
        return None
    left, top = max(rect["x"], area["x"]), max(rect["y"], area["y"])
    right = min(rect["x"] + rect["width"], area["x"] + area["width"])
    bottom = min(rect["y"] + rect["height"], area["y"] + area["height"])
    return {"x": left, "y": top, "width": right - left, "height": bottom - top}


def largest_part(rect: dict, areas: list[dict]) -> dict | None:
    """The part of the rect inside the area that holds most of it, the first such area on a tie; None if no area holds any."""
    parts = [part for area in areas if (part := _part_inside(rect, area)) is not None]
    return max(parts, key=lambda part: part["width"] * part["height"], default=None)


class Appium(DriverInterface):
    DEPENDENCY_TYPE = "driver_sources"
    NAME = "appium"
    # appium-xa11y-driver says this when text went out after the field lost keyboard focus.
    TYPED_ELSEWHERE = "lost keyboard focus while the text was typed"
    NOT_INITIALIZED = "Appium driver is not initialized. Please start the session first."
    MOBILE_TYPE_COMMAND = "mobile: type"
    IOS_SPECIAL_KEYS = {
        SpecialKey.ENTER: "\n",
        SpecialKey.TAB: "\t",
        SpecialKey.BACKSPACE: "\b",
        SpecialKey.SPACE: " ",
    }
    MOBILE_PREFIX = "mobile:"
    NATIVE_CONTEXT = "NATIVE_APP"
    BROWSER_SESSION_CONTEXT = "CHROMIUM"
    ANDROID_BROWSER_PACKAGES = {"chrome": "com.android.chrome"}
    MOBILE_CLEAR = "mobile: clear"
    CAP_APP_PACKAGE = "appium:appPackage"
    CAP_APP_PACKAGE_LEGACY = "appPackage"
    CAP_PLATFORM_NAME = "platformName"
    CAP_APPIUM_PLATFORM_NAME = "appium:platformName"
    CAP_BUNDLE_ID = "bundleId"
    CAP_APPIUM_BUNDLE_ID = "appium:bundleId"
    CAP_APP_ACTIVITY = "appActivity"
    CAP_APPIUM_APP_ACTIVITY = "appium:appActivity"
    CAP_SESSION_ID = "sessionId"
    CAP_APPIUM_SESSION_ID = "appium:sessionId"
    CAP_EXISTING_SESSION_ID = "existingSessionId"
    CAP_APPIUM_EXISTING_SESSION_ID = "appium:existingSessionId"
    PLATFORM_ANDROID = "android"
    PLATFORM_IOS = "ios"
    COMMAND_NEW_SESSION = "newSession"
    RESPONSE_VALUE = "value"
    RESPONSE_CAPABILITIES = "capabilities"
    CONFIG_URL = "url"
    CONFIG_CAPABILITIES = "capabilities"
    DEFAULT_APPIUM_URL = DEFAULT_APPIUM_URL
    CONNECTION_TIMEOUT = 300
    VERSION_NAME_PREFIX = "versionName="
    KEY_PLATFORMNAME = "platformname"
    CAP_UDID = "udid"
    CAP_APPIUM_UDID = "appium:udid"
    CAP_SESSION_DEVICE_UDID = "deviceUDID"
    KEYCODE_MAP = {
        # Basic keys
        SpecialKey.ENTER: 66,
        SpecialKey.TAB: 61,
        SpecialKey.BACKSPACE: 67,
        SpecialKey.SPACE: 62,
        SpecialKey.ESCAPE: 111,

        # Mobile/System specific keys
        SpecialKey.BACK: 4,
        SpecialKey.HOME: 3,
        SpecialKey.MENU: 82,
        SpecialKey.VOLUME_UP: 24,
        SpecialKey.VOLUME_DOWN: 25,
        SpecialKey.POWER: 26,
        SpecialKey.CAMERA: 27,
        SpecialKey.SEARCH: 84,
    }


    def __init__(self, config: Optional[Dict[str, Any]] = None, event_sdk: Optional[EventSDK] = None) -> None:
        self.driver: Optional[WebDriver] = None
        if event_sdk is None:
            internal_logger.debug("No EventSDK instance provided to Appium driver.")
            raise OpticsError(Code.E0101, message="Appium driver requires an EventSDK instance.")
        self.event_sdk: EventSDK = event_sdk
        if config is None:
            internal_logger.debug(
                f"No configuration provided for {self.DEPENDENCY_TYPE}: {self.NAME}"
            )
            raise OpticsError(Code.E0104, message="Appium driver not enabled in config")

        self.appium_server_url: str = str(config.get(self.CONFIG_URL, self.DEFAULT_APPIUM_URL))

        self.capabilities: Dict[str, Any] = promote_appium_options(config.get(self.CONFIG_CAPABILITIES, {}))
        if not self.capabilities:
            internal_logger.debug("No capabilities found in config")
            raise OpticsError(Code.E0104, message="Appium capabilities not found in config")

        # UI Tree handling
        self.ui_helper: Optional[UIHelper] = None
        self.initialized: bool = True
        self._known_web_contexts: dict[tuple[str, str], tuple[str, int]] = {}
        self._frozen_web_contexts: set[tuple[str, str, str]] = set()
        self._launch_starts_app = False
        self._connect_kept_app = False
        self._tv: tuple[str, TvWebApp] | None = None
        self._ios_web_context: str | None = None
        self._attached_tabs: list[str] = []
        self._page_unlisted = False
        self._logs = SessionLog()
        self._app_logcat: dict[str, AppLogcat] = {}

    def _require_driver(self) -> WebDriver:
        """Helper to ensure self.driver is initialized, else raise error."""
        if self.driver is None:
            internal_logger.debug(self.NOT_INITIALIZED)
            raise OpticsError(Code.E0101, message=self.NOT_INITIALIZED)
        # Once any non-keep-alive command uses the connected session, a later Launch App must not restart the app.
        self._launch_starts_app = False
        return self.driver

    def _session_capabilities(self) -> dict[str, Any]:
        """Live session capabilities, falling back to the configured ones."""
        caps: dict[str, Any] = {}
        if self.driver is not None:
            try:
                caps = self.driver.capabilities or {}
            except Exception:
                caps = {}
        return caps or self.capabilities or {}

    def _active_platform(self) -> str:
        """Normalized platformName from live or configured capabilities."""
        caps = self._session_capabilities()
        platform = caps.get(self.CAP_PLATFORM_NAME) or caps.get(self.CAP_APPIUM_PLATFORM_NAME)
        if not platform:
            for key, value in caps.items():
                if key.lower() == self.KEY_PLATFORMNAME:
                    platform = value
                    break
        return normalize_platform(platform)

    def native_ui_platform(self) -> str | None:
        """``android`` or ``ios`` in a native phone session; None on TVs and in iOS browser or web view sessions."""
        platform = self._active_platform()
        if platform == ANDROID:
            return platform  # browser and autoWebview sessions are parked in NATIVE_APP on creation
        return platform if platform in MOBILE and not _starts_in_web(self._session_capabilities()) else None

    def is_web_ui(self) -> bool:
        """Whether the app is a web page in the session's own context (a TV), so its DOM is the element tree."""
        profile = get_profile(self._active_platform())
        return bool(profile and profile.web_ui)

    def is_web_page(self) -> bool:
        """Whether the session's own context returns an HTML page source (TV web app or iOS web/browser session)."""
        return self.native_ui_platform() is None and (self.is_web_ui() or _starts_in_web(self._session_capabilities()))

    def supports(self, capability: str) -> bool:
        method = getattr(type(self), capability)
        platform, allowed = self._active_platform(), getattr(method, "_supported_platforms", None)
        if allowed and platform and platform not in allowed:
            return self.is_web_ui() and getattr(method, "_runs_on_tv", False)
        return super().supports(capability)

    def can_native_screenshot(self) -> bool:
        profile = get_profile(self._active_platform())
        return profile is None or profile.native_screenshot

    def _tv_app(self) -> TvWebApp | None:
        """The element keywords of a TV web app; a new session starts without the focus marker the last app used."""
        if not self.is_web_ui():
            return None
        driver = self._require_driver()
        if self._tv is None or self._tv[0] != driver.session_id:
            self._tv = (str(driver.session_id), TvWebApp(driver.execute_script, self.press_keycode, self.event_sdk))
        return self._tv[1]

    def _require_profile(self) -> PlatformProfile:
        profile = get_profile(self._active_platform())
        if profile is None:
            raise OpticsError(
                Code.E0104,
                message=f"No Appium platform profile matches the configured "
                        f"'platformName'. Supported: {supported_platforms()}.",
            )
        return profile

    def _cleanup_existing_driver(self) -> None:
        """Quit and clear current driver if present."""
        if self.driver is None:
            return
        old_session_id = self.driver.session_id
        internal_logger.info(f"Cleaning up old driver with session_id: {old_session_id}")
        try:
            internal_logger.info("Cleaning up existing driver before starting new session")
            self.driver.quit()
        except Exception as cleanup_error:
            internal_logger.warning(f"Failed to clean up existing driver: {cleanup_error}")
        finally:
            self.driver = None

    def _apply_app_identifier_caps(
        self,
        caps: Dict[str, Any],
        app_package: Optional[str],
        app_activity: Optional[str],
    ) -> None:
        """Update caps with app_package/app_activity; mutate caps in place."""
        if app_package:
            platform = caps.get(self.CAP_PLATFORM_NAME) or caps.get(self.CAP_APPIUM_PLATFORM_NAME)
            profile = get_profile(platform) if platform else None
            if profile is not None:
                for cap_key in profile.app_id_caps:
                    caps[cap_key] = app_package
            elif not platform:
                caps[self.CAP_APP_PACKAGE_LEGACY] = caps[self.CAP_APP_PACKAGE] = app_package
                caps[self.CAP_BUNDLE_ID] = caps[self.CAP_APPIUM_BUNDLE_ID] = app_package
            else:
                internal_logger.warning(f"Unknown platform '{platform}', cannot set app identifier.")
        if app_activity:
            caps[self.CAP_APP_ACTIVITY] = caps[self.CAP_APPIUM_APP_ACTIVITY] = app_activity

    def _try_attach_or_clear_session_caps(
        self, all_caps: Dict[str, Any], event_name: Optional[str]
    ) -> Optional[str]:
        """If capabilities contain an existing session id, try to attach; return session_id or None."""
        existing_sid = session_to_attach(all_caps)
        if not existing_sid:
            return None
        internal_logger.info(
            f"Existing Appium session id detected in capabilities: {existing_sid}. Attempting to attach to existing session."
        )
        try:
            attached = self.attach_to_session(
                existing_sid, executor_url=self.appium_server_url, event_name=event_name
            )
            return attached.session_id
        except Exception as attach_error:
            internal_logger.warning(f"Failed to attach to existing session {existing_sid}: {attach_error}")
            internal_logger.info("Falling back to creating a new Appium session.")
            for key in SESSION_ID_CAPS:
                all_caps.pop(key, None)
            return None

    def _session_config(self) -> Any:
        return getattr(getattr(self.event_sdk, "config_handler", None), "config", None)

    def _is_remote_caller(self) -> bool:
        return getattr(self._session_config(), "remote_caller", False) is True

    def _create_new_driver_session(self, options: Any, event_name: Optional[str]) -> str:
        """Create Remote driver, set self.driver and ui_helper; return session_id. Raises on failure."""
        addresses = refuse_private_driver_url(self._session_config(), self.NAME, self.appium_server_url)
        if event_name:
            self.event_sdk.capture_event(event_name)
        internal_logger.debug(
            f"Starting Appium session with capabilities: {redact_secret_values(options.to_capabilities())}"
        )
        internal_logger.debug(
            f"Connection/session-creation timeout: {self.CONNECTION_TIMEOUT}s"
        )
        command_executor, client_config = _command_executor_and_config(
            self.appium_server_url,
            self.CONNECTION_TIMEOUT,
            remote=self._is_remote_caller(),
            addresses=addresses,
        )
        try:
            self.driver = webdriver.Remote(
                command_executor, options=options, client_config=client_config
            )  # type: ignore
            if self.driver is None:
                raise OpticsError(Code.E0102, message="Failed to create Appium WebDriver instance")
            self.driver.error_handler = _HttpStatusErrorHandler()
            new_session_id = self.driver.session_id
            internal_logger.info(f"NEW Appium session created with session_id: {new_session_id}")
            opened = test_context.driver_session_opened.get()
            if opened is not None:
                opened(new_session_id)
            self.ui_helper = UIHelper(self)
            if self._active_platform() == ANDROID and _starts_in_web(options.to_capabilities()):
                # Web lookups enter the web per call, so a browser or autoWebview session goes back to native.
                self.driver.switch_to.context(self.NATIVE_CONTEXT)
            return new_session_id
        except OpticsError:
            self.driver = None
            raise
        except Exception as e:
            internal_logger.debug(f"Failed to create new Appium session: {e}")
            self.driver = None
            if self._is_remote_caller():
                raise OpticsError(Code.E0102, message=self._session_error(e)) from None
            raise OpticsError(Code.E0102, message=self._session_error(e), cause=e) from e

    def _session_error(self, error: Exception) -> str:
        missing = _MISSING_DRIVER.search(str(error))
        if self._is_remote_caller():
            if missing is not None:
                return f"The Appium server has no driver for automationName '{missing[1]}'."
            return "Appium could not start a session; check the server logs for details."
        if missing is None:
            return f"Appium could not start a session: {plain(error)}"
        return (
            f"The Appium server at {self.appium_server_url} has no driver for automationName '{missing[1]}'. "
            "Install the driver for that server. If it is installed, the server uses a different APPIUM_HOME, "
            f"or another Appium server uses this port. Appium said: {plain(error)}"
        )

    def start_session(
        self,
        app_package: Optional[str] = None,
        app_activity: Optional[str] = None,
        event_name: Optional[str] = None,
    ) -> str:
        """
        Start the Appium session if not already started, incorporating custom capabilities.
        Optionally override appPackage and appActivity capabilities for Android.

        Returns:
            str: The session ID of the running Appium session.
        """
        self._cleanup_existing_driver()
        # A new session starts a new log: Launch App after Close And Terminate App reuses this driver.
        self._logs = SessionLog()
        self._app_logcat = {}
        all_caps = self.capabilities.copy() if self.capabilities else {}
        self._apply_app_identifier_caps(all_caps, app_package, app_activity)

        attached_sid = self._try_attach_or_clear_session_caps(all_caps, event_name=event_name)
        if attached_sid is not None:
            self.apply_permissions()
            return attached_sid

        options, default_options = self._get_platform_and_options(all_caps)
        require_app_at_start(all_caps)
        final_caps = _merge_capabilities(default_options, all_caps)
        internal_logger.debug(f"Final capabilities being applied: {redact_secret_values(final_caps)}")
        for key, value in final_caps.items():
            options.set_capability(key, value)
        held = self._hold_launch_for_permissions(options, final_caps)

        session_id = self._create_new_driver_session(options, event_name=event_name)
        self.apply_permissions()
        if held:
            self._start_held_app(*held)
        return session_id

    def _configured_permissions(self) -> dict:
        config = getattr(getattr(self.event_sdk, "config_handler", None), "config", None)
        permissions = getattr(config, "permissions", None)
        return permissions if isinstance(permissions, dict) else {}

    def _is_android(self, caps: dict[str, Any]) -> bool:
        return normalize_platform(caps.get(self.CAP_PLATFORM_NAME) or caps.get(self.CAP_APPIUM_PLATFORM_NAME)) == ANDROID

    def _hold_launch_for_permissions(self, options: Any, caps: dict[str, Any]) -> Optional[tuple[str, Optional[str], bool]]:
        """On Android, keep the session from opening the app until its permissions are set, so no prompt can come
        first. Returns the package and activity to start afterwards, or None when nothing is held: a caller that
        turned ``autoLaunch`` off launches the app itself, and ``autoWebview`` needs the app open as the session starts."""
        package = caps.get(self.CAP_APP_PACKAGE_LEGACY) or caps.get(self.CAP_APP_PACKAGE)
        auto_launch = caps.get("autoLaunch", caps.get("appium:autoLaunch", True))
        if not self._configured_permissions() or not self._is_android(caps) or not package or not auto_launch or _starts_in_web(caps):
            return None
        options.set_capability("appium:autoLaunch", False)
        activity = caps.get("appActivity") or caps.get("appium:appActivity")
        return package, activity, caps.get("appWaitForLaunch", caps.get("appium:appWaitForLaunch", True))

    def _start_held_app(self, package: str, activity: Optional[str], wait: bool) -> None:
        driver = self._require_driver()
        if activity:
            # In front before launch_app checks it, so the check never reopens the package's default activity.
            # The device's shell reads the intent, and would take "$Inner" in a class name for a variable.
            # A device server can report appActivity as the whole component, package included.
            intent = (activity if "/" in activity else f"{package}/{activity}").replace("$", "\\$")
            driver.execute_script("mobile: startActivity", {"intent": intent, "wait": wait})
            if not wait:
                self._settled_front(driver, package)
        else:
            driver.activate_app(package)

    def apply_permissions(self) -> None:
        """Grant or revoke each configured permission for the app under test on Android; on iOS it only warns."""
        permissions = self._configured_permissions()
        if not permissions:
            return
        if self._active_platform() != ANDROID:
            internal_logger.warning(
                "'permissions' sets Android permissions only. On iOS answer system prompts with the "
                "appium:settings[autoClickAlertSelector] capability."
            )
            return
        caps = self._session_capabilities()
        package = caps.get(self.CAP_APP_PACKAGE_LEGACY) or caps.get(self.CAP_APP_PACKAGE)
        if not package:
            internal_logger.warning("'permissions' is set but the capabilities have no appPackage, so none were applied.")
            return
        driver = self._require_driver()
        for name, decision in permissions.items():
            action = "grant" if decision == "allow" else "revoke"
            for permission in android_permissions(name):
                try:
                    driver.execute_script(
                        "mobile: changePermissions", {"action": action, "appPackage": package, "permissions": [permission]}
                    )
                except Exception as e:  # noqa: BLE001 - one permission the app lacks must not stop the others
                    internal_logger.warning(f"Could not {action} {permission} for {package}: {e}")

    def popup_screen(self, source: Optional[str]) -> PopupScreen:
        return AppiumScreen(source)

    @supported_on(IOS)
    def read_alert(self) -> Optional[tuple[str, list[str]]]:
        """The text and button labels of the system alert on screen, or None. The page source leaves such alerts out."""
        driver = self._require_driver()
        try:
            buttons = driver.execute_script("mobile: alert", {"action": "getButtons"})
            return driver.switch_to.alert.text, [str(b) for b in buttons or []]
        except Exception as e:  # noqa: BLE001 - no alert open is an error to the driver and the common case
            internal_logger.debug(f"No system alert on screen: {e}")
            return None

    @supported_on(IOS)
    def answer_alert(self, button: str) -> None:
        """Press ``button`` (by its label) on the system alert on screen, such as a permission prompt."""
        self._require_driver().execute_script("mobile: alert", {"action": "accept", "buttonLabel": button})

    def get_session_id(self) -> Optional[str]:
        """Return the current Appium session id, if a session is active."""
        try:
            return self.driver.session_id if self.driver else None
        except Exception:
            return None

    def get_driver_session_id(self) -> Optional[str]:
        """DriverInterface-compliant getter for Appium session id."""
        return self.get_session_id()

    def update_appium_settings(self, settings: Dict[str, Any]) -> None:
        """Change Appium settings of the running session, such as ``autoClickAlertSelector`` on iOS."""
        self._require_driver().update_settings(settings)

    @staticmethod
    def is_dead_session_error(exc: BaseException) -> bool:
        return isinstance(exc, InvalidSessionIdException) or is_webdriver_server_unreachable(exc)

    def connect(self) -> Optional[tuple[str, str]]:
        caps = self.capabilities or {}
        session_id = self.start_session()
        # The start of a session that Optics attaches to, or that opens in a web page, leaves the app as it runs.
        self._connect_kept_app = session_id == session_to_attach(caps) or _starts_in_web(caps)
        self._launch_starts_app = True
        platform = self._active_platform()
        phone = self._get_android_device_serial() if platform == ANDROID else self._get_ios_device_udid()
        return (server_address(self.appium_server_url), str(phone)) if phone and platform in MOBILE else None

    def keep_alive(self) -> None:
        if self.driver is not None:
            self.driver.get_window_size()

    def observe_repeat_step(self) -> StepObservation | None:
        if self.driver is None:
            return None
        platform = self.native_ui_platform()
        if platform is None:
            platform = "html" if self.is_web_page() else self._active_platform()
        return StepObservation(f"appium_{platform}", self.driver.page_source)

    def _is_session_alive(self) -> bool:
        if self.driver is None:
            return False
        try:
            self.driver.get_window_size()
        except Exception as e:
            if self.is_dead_session_error(e):
                internal_logger.debug(
                    "Cached Appium session %s is no longer active on the server.",
                    self.get_session_id(),
                )
                return False
        return True

    def _normalize_args(self, args: tuple) -> list:
        """
        Normalize args - unwrap lists containing a single dict (common from JSON parsing).

        :param args: Original arguments tuple
        :return: Normalized arguments list
        """
        normalized_args = []
        for arg in args:
            if isinstance(arg, list) and len(arg) == 1 and isinstance(arg[0], dict):
                normalized_args.append(arg[0])
            else:
                normalized_args.append(arg)
        return normalized_args

    def _execute_script_with_args(self, driver: WebDriver, script: str, normalized_args: list) -> Any:
        """
        Execute script with normalized arguments.

        :param driver: Appium WebDriver instance
        :param script: Script to execute
        :param normalized_args: Normalized arguments list
        :return: Script execution result
        """
        if len(normalized_args) == 0:
            return driver.execute_script(script)
        if len(normalized_args) == 1:
            return driver.execute_script(script, normalized_args[0])
        return driver.execute_script(script, list(normalized_args))

    def _handle_script_execution_error(self, script: str, e: Exception) -> None:
        """
        Handle script execution errors with helpful messages.

        :param script: The script that failed
        :param e: The exception that occurred
        :raises OpticsError: For unsupported mobile commands
        """
        error_msg = str(e)
        is_not_implemented = "Method is not implemented" in error_msg or "NotImplementedError" in error_msg

        if is_not_implemented and script.startswith(self.MOBILE_PREFIX):
            internal_logger.debug(
                f"Mobile command '{script}' is not supported by the current Appium driver. "
                f"This command may not be available for UIAutomator2, or the command name may be incorrect. "
                f"Available mobile commands vary by driver. For pressing keys, consider using press_keycode() method directly."
            )
            raise OpticsError(
                Code.E0401,
                message=f"Mobile command '{script}' is not supported. The command may not exist for UIAutomator2 driver, "
                        f"or the driver doesn't support the generic execute command. "
                        f"For pressing keys, use press_keycode() method instead.",
                cause=e
            ) from e

    def execute_script(self, script: str, *args, event_name: Optional[str] = None) -> Any:
        """
        Execute JavaScript/script in the current Appium context.

        For mobile commands (starting with "mobile:"), uses execute_script() with dict parameters.
        For JavaScript code, uses execute_script() with the provided arguments.

        :param script: The JavaScript code or script command to execute.
        :type script: str
        :param *args: Optional arguments to pass to the script.
        :param event_name: The event triggering the script execution, if any.
        :type event_name: Optional[str]
        :return: The result of the script execution.
        :rtype: Any
        """
        driver = self._require_driver()

        if event_name:
            self.event_sdk.capture_event(event_name)

        normalized_args = self._normalize_args(args)

        try:
            result = self._execute_script_with_args(driver, script, normalized_args)
            internal_logger.debug(f"Executed script: {script[:100]}...")  # Log first 100 chars
            internal_logger.debug(f"Script execution result: {result}")
            return result
        except Exception as e:
            self._handle_script_execution_error(script, e)
            raise

    def _get_options_for_attach(self) -> Any:
        """Return options for session attachment; fall back to UiAutomator2Options if platform unknown."""
        try:
            options, _ = self._get_platform_and_options(self.capabilities or {})
            return options
        except Exception:
            return UiAutomator2Options()

    def _populate_attached_driver_capabilities(self, driver: WebDriver) -> None:
        """Fetch capabilities from the attached session and set them on the driver if possible."""
        try:
            resp = driver.execute(MobileCommand.GET_SESSION, None)
            value = resp.get(self.RESPONSE_VALUE, {}) if isinstance(resp, dict) else {}
            capabilities = value.get(self.RESPONSE_CAPABILITIES, value)
            if not isinstance(capabilities, dict):
                return
            live = {name.removeprefix("appium:") for name in capabilities}
            configured = {k: v for k, v in (self.capabilities or {}).items() if k.removeprefix("appium:") not in live}
            capabilities = {**configured, **capabilities}
            if hasattr(driver, "caps"):
                driver.caps = capabilities
            if hasattr(driver, "capabilities"):
                driver.capabilities = capabilities
        except Exception as e:
            internal_logger.debug(f"Could not retrieve capabilities from existing session: {e}")

    def attach_to_session(self, session_id: str, executor_url: Optional[str] = None, event_name: Optional[str] = None) -> WebDriver:
        """
        Attach this driver instance to an existing Appium session.

        This allows connecting Optics to an already running Appium session so that
        keywords can be executed without creating a new session.

        Args:
            session_id: The target Appium session id to attach to.
            executor_url: Appium server URL. Defaults to configured `self.appium_server_url`.
            event_name: Optional event name to record when attaching.

        Returns:
            A WebDriver instance bound to the existing session.

        Raises:
            OpticsError: If attach fails.
        """
        if not session_id:
            raise OpticsError(Code.E0104, message="A non-empty session_id is required to attach.")

        self._cleanup_existing_driver()
        executor = executor_url or self.appium_server_url
        if not executor:
            raise OpticsError(Code.E0104, message="Appium server URL is not configured.")
        addresses = refuse_private_driver_url(self._session_config(), self.NAME, executor)

        command_executor, client_config = _command_executor_and_config(
            executor, self.CONNECTION_TIMEOUT, remote=self._is_remote_caller(), addresses=addresses
        )

        class SessionAttachmentWebDriver(webdriver.Remote):
            def __init__(
                self,
                command_executor: str | AppiumConnection,
                options: Any,
                target_session_id: str,
                client_config: Optional[AppiumClientConfig] = None,
            ) -> None:
                self._target_session_id = target_session_id
                super().__init__(
                    command_executor=command_executor,
                    options=options,
                    client_config=client_config,
                )

            def execute(self, command: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
                if command == Appium.COMMAND_NEW_SESSION:
                    return {
                        Appium.RESPONSE_VALUE: {
                            Appium.CAP_SESSION_ID: self._target_session_id,
                            Appium.RESPONSE_CAPABILITIES: {},
                        },
                    }
                return super().execute(command, params)

        try:
            options = self._get_options_for_attach()
            attached_driver = SessionAttachmentWebDriver(
                command_executor=command_executor,
                options=options,
                target_session_id=session_id,
                client_config=client_config,
            )
            attached_driver.session_id = session_id
            attached_driver.error_handler = _HttpStatusErrorHandler()
            self._populate_attached_driver_capabilities(attached_driver)

            self.driver = attached_driver
            self.ui_helper = UIHelper(self)
            if event_name:
                self.event_sdk.capture_event(event_name)
            internal_logger.info(f"Attached to existing Appium session with session_id: {session_id}")
            return attached_driver
        except OpticsError:
            self.driver = None
            raise
        except Exception as e:
            internal_logger.debug(f"Failed to attach to existing Appium session {session_id}: {e}")
            self.driver = None
            if self._is_remote_caller():
                raise OpticsError(Code.E0102, message=f"Failed to attach to existing Appium session: {session_id}") from None
            raise OpticsError(
                Code.E0102,
                message=f"Failed to attach to existing Appium session: {session_id} due to: {plain(e)}",
                cause=e,
            ) from e

    def _get_platform_and_options(self, all_caps: Dict[str, Any]) -> tuple[Any, Dict[str, Any]]:
        """Helper to determine platform, create options, and set defaults."""
        platform = all_caps.get(self.CAP_PLATFORM_NAME) or all_caps.get(self.CAP_APPIUM_PLATFORM_NAME)

        if not platform:
            # Fallback for case-insensitivity, though keys are usually case-sensitive
            for key in all_caps:
                if key.lower() == self.KEY_PLATFORMNAME:
                    platform = all_caps[key]
                    break
            if not platform:
                raise OpticsError(Code.E0104, message=f"'{self.CAP_PLATFORM_NAME}' capability is required.")

        internal_logger.debug(f"Appium Server URL: {self.appium_server_url}")
        internal_logger.debug(f"All capabilities from config: {redact_secret_values(all_caps)}")

        profile = get_profile(platform)
        if profile is None:
            raise OpticsError(
                Code.E0104,
                message=f"Unsupported platform: {platform}. Supported: {supported_platforms()}.",
            )
        options = profile.options_factory()
        if _starts_in_web(all_caps):
            return options, dict(profile.default_options)
        return options, {**profile.default_options, **profile.native_session_options}

    def force_terminate_app(self, app_name: str, event_name: Optional[str] = None) -> None:
        """
        Forcefully terminates the specified application.

        :param app_name: The name of the application to terminate.
        :param event_name: The event triggering the forced termination, if any.
        """
        if not self.driver:
            internal_logger.debug(self.NOT_INITIALIZED)
            return

        if event_name:
            self.event_sdk.capture_event(event_name)

        internal_logger.debug(f"Force terminating app: {app_name}")
        try:
            if self._is_desktop():
                self._app_command(self.driver, "terminate_app", app_name)
            else:
                self.driver.terminate_app(app_name)
            internal_logger.info(f"Successfully terminated app: {app_name}")
        except Exception as e:
            raise OpticsError(Code.E0401, message=f"Failed to force terminate app '{app_name}': {plain(e)}", cause=e) from e

    def terminate(self, event_name: Optional[str] = None) -> None:
        """End the Appium session if active."""
        if self.driver:

            current_session_id = self.driver.session_id
            internal_logger.debug(
                f"Terminating Appium session with session_id: {current_session_id}"
            )
            if event_name:
                self.event_sdk.capture_event(event_name)
            try:
                self.driver.quit()
            except Exception as e:
                internal_logger.warning(f"Failed to end Appium session {current_session_id}: {e}")
            finally:
                self.driver = None

    @supported_on(*MOBILE, TIZEN, WEBOS)
    def get_app_version(self, app_package: Optional[str] = None) -> str:
        """
        Get the version of the currently configured application.

        :param app_package: Optional package name / bundle ID override. When provided,
            this takes precedence over the value in capabilities.
        """
        platform = (
            self.capabilities.get(self.CAP_PLATFORM_NAME)
            or self.capabilities.get(self.CAP_APPIUM_PLATFORM_NAME)
            or ""
        )
        platform_lower = str(platform).strip().lower()

        if platform_lower == self.PLATFORM_ANDROID:
            return self._get_android_app_version(app_package_override=app_package)
        if platform_lower == self.PLATFORM_IOS:
            return self._get_ios_app_version(bundle_id_override=app_package)
        return str(self.capabilities.get("appVersion", "unknown"))

    def _get_android_device_serial(self) -> Optional[str]:
        # Prefer the serial set by UiAutomator2 in session capabilities after connection
        if self.driver is not None:
            session_serial = self.driver.capabilities.get(self.CAP_SESSION_DEVICE_UDID)
            if session_serial:
                return str(session_serial)
        # Fall back to user-configured capability values
        return (
            self.capabilities.get(self.CAP_APPIUM_UDID)
            or self.capabilities.get(self.CAP_UDID)
            or None
        )

    def _get_ios_device_udid(self) -> Optional[str]:
        # XCUITest exposes the connected device UDID in session capabilities
        if self.driver is not None:
            session_udid = self.driver.capabilities.get(self.CAP_UDID)
            if session_udid:
                return str(session_udid)
        return (
            self.capabilities.get(self.CAP_APPIUM_UDID)
            or self.capabilities.get(self.CAP_UDID)
        )

    def _android_app_package(self, override: Optional[str]) -> str:
        app_package = (
            self.capabilities.get(self.CAP_APP_PACKAGE_LEGACY)
            or self.capabilities.get(self.CAP_APP_PACKAGE)
            or override
        )
        if not app_package:
            raise OpticsError(Code.E0104, message=f"Missing required capability: appPackage or {self.CAP_APP_PACKAGE}. ")
        if not _ANDROID_PACKAGE.fullmatch(str(app_package)):
            raise OpticsError(
                Code.E0104,
                message=f"{app_package!r} is not an Android package name such as com.example.app.",
            )
        return str(app_package)

    def _get_android_app_version(self, app_package_override: Optional[str] = None) -> str:
        app_package = self._android_app_package(app_package_override)
        device_serial = self._get_android_device_serial()

        adb_cmd = ["adb"]
        if device_serial:
            adb_cmd.extend(["-s", device_serial])

        # adb joins shell arguments into one command line for the device shell.
        dumpsys_cmd = adb_cmd + ["shell", "pm", "dump", shlex.quote(app_package)]

        output = ""
        try:
            internal_logger.info(f"Executing adb command: {' '.join(dumpsys_cmd)}")
            output = subprocess.check_output(  # nosec B603 - package name validated and quoted for the device shell
                dumpsys_cmd,
                stderr=subprocess.STDOUT,
                text=True
            )
            for line in output.splitlines():
                if self.VERSION_NAME_PREFIX in line:
                    appver = line.split(self.VERSION_NAME_PREFIX)[-1].strip()
                    internal_logger.info(f"App version: {appver}")
                    return appver

        except Exception as e:
            output = getattr(e, "output", "") or output
            internal_logger.info(f"Error executing adb command {dumpsys_cmd}: {e}")
            raise OpticsError(
                Code.E0401,
                message=(
                    f"Error executing adb command {dumpsys_cmd}: {e}. "
                    f"Output:\n{_summarize_command_output(output)}"
                ),
                details=str(e),
                cause=e
            ) from e

        raise OpticsError(
            Code.E0401,
            message=(
                f"Could not find versionName for package: {app_package} in "
                f"'{' '.join(dumpsys_cmd)}' output.\n"
                f"Output:\n{_summarize_command_output(output)}"
            )
        )

    def _get_ios_app_version(self, bundle_id_override: Optional[str] = None) -> str:
        bundle_id = (
            self.capabilities.get(self.CAP_BUNDLE_ID)
            or self.capabilities.get(self.CAP_APPIUM_BUNDLE_ID)
            or bundle_id_override
        )
        if not bundle_id:
            raise OpticsError(
                Code.E0104,
                message=f"Missing required capability: bundleId or {self.CAP_APPIUM_BUNDLE_ID}. Can't find iOS version.",
            )

        device_udid = self._get_ios_device_udid()
        cmd = ["ideviceinstaller"]
        if device_udid:
            cmd.extend(["-u", device_udid])
        cmd.append("-l")

        output = ""
        try:
            internal_logger.info(f"Executing ideviceinstaller command: {' '.join(cmd)}")
            output = subprocess.check_output(cmd, stderr=subprocess.STDOUT, text=True)  # nosec - static trusted args; udid sourced from session caps
        except FileNotFoundError as e:
            raise OpticsError(
                Code.E0401,
                message="ideviceinstaller not found on PATH. Please install it via 'brew install ideviceinstaller'.",
                details=str(e),
                cause=e,
            ) from e
        except Exception as e:
            raise OpticsError(
                Code.E0401,
                message=(
                    f"ideviceinstaller command failed: {e}. "
                    f"Output:\n{_summarize_command_output(output)}"
                ),
                details=str(e),
                cause=e,
            ) from e

        for line in output.splitlines():
            stripped = line.strip()
            if not stripped or ', ' not in stripped:
                continue
            # Format: bundleId, "CFBundleVersion", "CFBundleDisplayName"
            parts = [p.strip() for p in stripped.split(', ', 2)]
            if len(parts) >= 2 and parts[0].strip() == bundle_id.strip():
                version = parts[1].strip('"')
                internal_logger.info(f"iOS app version for {bundle_id}: {version}")
                return version

        raise OpticsError(
            Code.E0401,
            message=(
                f"Could not find bundle '{bundle_id}' in ideviceinstaller output.\n"
                f"Output:\n{_summarize_command_output(output)}"
            ),
        )

    def initialise_setup(self) -> None:
        """Initialize the Appium setup by starting the session."""
        self.start_session()
        internal_logger.debug("Appium setup initialized.")

    def launch_app(
        self,
        app_identifier: Optional[str] = None,
        app_activity: Optional[str] = None,
        event_name: Optional[str] = None,
    ) -> str:
        """Launch the app, or open a URL or deep link in the app that handles it, starting a session if none is alive."""
        session_id = self.get_session_id()
        alive = self._is_session_alive()
        starts_app = self._is_first_launch_after_connect(alive, event_name)
        if app_identifier and self._is_deeplink(app_identifier):
            if not alive:
                session_id = self.start_session(event_name=event_name)
            self._open_deeplink(self._require_driver(), app_identifier)
            return session_id
        if not alive:
            session_id = self.start_session(
                app_package=app_identifier,
                app_activity=app_activity,
                event_name=event_name,
            )
            self._show_started_app(app_identifier or self._own_app())
        elif starts_app:
            self._first_launch(app_identifier, app_activity)
        else:
            # With no app named, bring back the session's own app: launch_other_app may have put another in front.
            self._bring_to_front(app_identifier or self._own_app())

        internal_logger.debug(f"Launched application with event: {event_name}")
        return session_id if session_id else None

    def _own_app(self) -> Optional[str]:
        """The app the session names; a TV has no other app to come back from, and its driver takes no activate command."""
        return None if self.is_web_ui() else session_app(self._session_capabilities())

    def _is_first_launch_after_connect(self, alive: bool, event_name: Optional[str]) -> bool:
        """True once, on the session that ``connect`` started: this launch does what the start of a session does for
        its app, so it also captures the event that the start of a session captures."""
        first = alive and self._launch_starts_app
        self._launch_starts_app = False
        if first and event_name:
            self.event_sdk.capture_event(event_name)
        return first

    def _first_launch(self, app_identifier: Optional[str], app_activity: Optional[str]) -> None:
        app = app_identifier or self._own_app()
        if self._connect_kept_app:
            self._show_started_app(app)
        elif app:
            self._start_app_again(app, app_activity)

    def _start_app_again(self, app: str, app_activity: Optional[str]) -> None:
        """Open the app as the start of a session does: stopped first when the platform's reset option asks, then at its activity."""
        caps = self._session_capabilities()
        android = self._active_platform() == ANDROID
        if android and not caps.get("skipUnlock", caps.get("appium:skipUnlock")):
            self._unlock_screen()
        if android:
            stop_first = not caps.get("dontStopAppOnReset", caps.get("appium:dontStopAppOnReset"))
        else:
            stop_first = bool(caps.get("forceAppLaunch", caps.get("appium:forceAppLaunch")))
        if stop_first:
            self.force_terminate_app(app)
        activity = app_activity or self._own_activity(app, caps)
        if activity and android:
            self._start_held_app(app, activity, caps.get("appWaitForLaunch", caps.get("appium:appWaitForLaunch", True)))
            self._show_started_app(app)
        else:
            self._bring_to_front(app)

    def _unlock_screen(self) -> None:
        """The start of an Android session unlocks the screen, and the phone can lock while it waits for its first step."""
        driver = self._require_driver()
        if driver.execute_script("mobile: isLocked"):
            driver.execute_script("mobile: unlock")

    def _own_activity(self, app: str, caps: dict[str, Any]) -> Optional[str]:
        if app != self._own_app():
            return None
        return caps.get(self.CAP_APP_ACTIVITY) or caps.get(self.CAP_APPIUM_APP_ACTIVITY)

    def _show_started_app(self, app: Optional[str]) -> None:
        """An attached session, or autoLaunch off, can leave another app in front of the one the session names."""
        if not app or self._active_platform() not in MOBILE:
            return
        front = self._front_app(self._require_driver())
        if front != app and not (front and self._shows_system_prompt(front)):
            self._bring_to_front(app)

    def _bring_to_front(self, app: Optional[str]) -> None:
        if not app:
            return
        try:
            self._activate_app(self._require_driver(), app)
        except OpticsError:
            raise
        except Exception as exc:
            raise OpticsError(Code.E0401, message=f"Could not open {app}", cause=exc, hint=_APP_HINT) from exc

    def launch_other_app(
            self,
            app_name: str,
            event_name: Optional[str] = None,
    ) -> None:
        """Launch application or deep link."""

        # This step is the one that starts a session in a project that does not connect first.
        self._launch_starts_app = False
        # If no driver, start session but avoid double-counting the event
        if self.driver is None:
            self.start_session(event_name=event_name)
            capture_event_here = False
        else:
            capture_event_here = True

        driver = self._require_driver()

        # Only capture event here if session was already active
        if event_name and capture_event_here:
            self.event_sdk.capture_event(event_name)

        try:
            if self._is_deeplink(app_name):
                self._open_deeplink(driver, app_name)
                return

            self._activate_app(driver, app_name)
            internal_logger.debug(f"Activated app: {app_name}")

        except OpticsError:
            # Preserve original OpticsError without wrapping
            raise
        except Exception as exc:
            raise OpticsError(Code.E0401, message=f"Could not open {app_name}", cause=exc, hint=_APP_HINT) from exc


    def get_driver(self) -> Optional[WebDriver]:
        """Return the Appium driver instance."""
        return self.driver

    # APPIUM api wrappers
    @supported_on(*POINTER)
    def click_element(self, element: Any, event_name: Optional[str] = None) -> None:
        """
        Click on the specified element using Appium's click method.
        """
        timestamp = self.event_sdk.get_current_time_for_events()
        try:
            element.click()
            if event_name:
                self.event_sdk.capture_event_with_time_input(event_name, timestamp)
                internal_logger.debug(f"Clicked on element: {element} at {timestamp}")
        except Exception as e:
            internal_logger.debug(e)

    @supported_on(*POINTER)
    def tap_at_coordinates(self, x: int, y: int, event_name: Optional[str] = None) -> None:
        """
        Simulates a tap gesture at the specified screen coordinates using Appium's `tap` method.
        """
        driver = self._require_driver()
        timestamp = self.event_sdk.get_current_time_for_events()
        try:
            driver.tap([(x, y)], 100)
        except WebDriverException as e:
            raise_if_session_dead(e)
            raise OpticsError(Code.E0401, message=f"Failed to tap at ({x}, {y})", cause=e) from e
        if event_name:
            self.event_sdk.capture_event_with_time_input(event_name, timestamp)
        internal_logger.debug(f"Tapped at coordinates ({x}, {y})")

    @supported_on(*POINTER)
    def swipe(
        self,
        x_coor: int,
        y_coor: int,
        direction: str,
        swipe_length: int,
        event_name: Optional[str] = None
    ) -> None:
        if self._is_desktop():
            return self._swipe_as_wheel(int(x_coor), int(y_coor), direction, int(swipe_length), event_name)
        return self._swipe_by_touch(x_coor, y_coor, direction, swipe_length, event_name)

    def _swipe_by_touch(
        self, x_coor: int, y_coor: int, direction: str, swipe_length: int, event_name: Optional[str]
    ) -> None:
        driver = self._require_driver()

        x_coor = int(x_coor)
        y_coor = int(y_coor)
        swipe_length = int(swipe_length)

        end_x: int = x_coor
        end_y: int = y_coor

        if direction == "up":
            end_y = y_coor - swipe_length
        elif direction == "down":
            end_y = y_coor + swipe_length
        elif direction == "left":
            end_x = x_coor - swipe_length
        elif direction == "right":
            end_x = x_coor + swipe_length
        else:
            internal_logger.error(f"Unknown swipe direction: {direction}")
            return

        platform = (
            self.capabilities.get(self.CAP_PLATFORM_NAME)
            or self.capabilities.get(self.CAP_APPIUM_PLATFORM_NAME)
        )

        timestamp = self.event_sdk.get_current_time_for_events()

        try:
            # The standard driver.swipe() is flaky on iOS, so we're using a script for getting consistent results
            if str(platform).lower() == self.PLATFORM_IOS:
                internal_logger.debug(
                    f"iOS swipe (W3C) from ({x_coor},{y_coor}) to ({end_x},{end_y})"
                )
                actions = ActionBuilder(
                    driver,
                    mouse=PointerInput(interaction.POINTER_TOUCH, "touch")
                )
                actions.pointer_action.move_to_location(x_coor, y_coor)
                actions.pointer_action.pointer_down()
                actions.pointer_action.pause(0.4)   # Pausing before next action is important due to API latency
                actions.pointer_action.move_to_location(end_x, end_y)
                actions.pointer_action.pointer_up()
                actions.perform()
            else:
                internal_logger.debug(
                    f"Android swipe from ({x_coor},{y_coor}) to ({end_x},{end_y})"
                )
                driver.swipe(x_coor, y_coor, end_x, end_y, 1000)

            if event_name:
                self.event_sdk.capture_event_with_time_input(event_name, timestamp)

        except Exception as e:
            raise_if_session_dead(e)
            internal_logger.debug(
                f"Failed swipe from ({x_coor},{y_coor}) to ({end_x},{end_y}): {e}"
            )

    @supported_on(*POINTER)
    def swipe_percentage(
        self,
        x_percentage: int,
        y_percentage: int,
        direction: str,
        swipe_length_percentage: int,
        event_name: Optional[str] = None
    ) -> None:
        area = self.app_area()
        width = area["width"]
        height = area["height"]
        start_x = area["x"] + int(width * x_percentage / 100)
        start_y = area["y"] + int(height * y_percentage / 100)
        swipe_length: int
        if direction in ("up", "down"):
            swipe_length = int(height * swipe_length_percentage / 100)
        elif direction in ("left", "right"):
            swipe_length = int(width * swipe_length_percentage / 100)
        else:
            internal_logger.error(f"Unknown swipe direction: {direction}")
            return
        self.swipe(start_x, start_y, direction, swipe_length, event_name=event_name)

    @supported_on(*POINTER)
    def swipe_element(
        self,
        element: Any,
        direction: str,
        swipe_length: int,
        event_name: Optional[str] = None
    ) -> None:
        if not self._is_desktop():
            return self._swipe_element_by_touch(element, direction, swipe_length, event_name)
        part = self._visible_part(element)
        x, y = part["x"] + part["width"] // 2, part["y"] + part["height"] // 2
        return self._swipe_as_wheel(x, y, str(direction).lower(), int(swipe_length), event_name)

    def _swipe_element_by_touch(
        self, element: Any, direction: str, swipe_length: int, event_name: Optional[str]
    ) -> None:
        driver = self._require_driver()
        location = element.location
        swipe_length = int(swipe_length)
        size = element.size
        start_x: int = location["x"]
        start_y: int = location["y"]
        end_x: int
        end_y: int
        dir_lower = direction.lower() if isinstance(direction, str) else direction
        if dir_lower in ("up", "down"):
            start_x = location["x"] + size["width"] // 2
            end_x = start_x
            end_y = start_y + swipe_length if dir_lower == "down" else start_y - swipe_length
        elif dir_lower in ("left", "right"):
            start_y = location["y"] + size["height"] // 2
            end_y = start_y
            end_x = start_x + swipe_length if dir_lower == "right" else start_x - swipe_length
        else:
            internal_logger.error(f"Unknown swipe direction: {direction}")
            return
        timestamp = self.event_sdk.get_current_time_for_events()
        try:
            internal_logger.debug(
                f"Swiping (W3C Action) from ({start_x}, {start_y}) to ({end_x}, {end_y})"
            )
            try:
                # Use ActionChains + ActionBuilder with a touch pointer for W3C actions
                actions = ActionChains(driver)
                actions.w3c_actions = ActionBuilder(driver, mouse=PointerInput(interaction.POINTER_TOUCH, "touch"))
                # Move to start location, press, move to end location, then release
                actions.w3c_actions.pointer_action.move_to_location(int(start_x), int(start_y))
                actions.w3c_actions.pointer_action.pointer_down()
                actions.w3c_actions.pointer_action.pause(0.2)
                actions.w3c_actions.pointer_action.move_to_location(int(end_x), int(end_y))
                actions.w3c_actions.pointer_action.pause(0.2)
                actions.w3c_actions.pointer_action.pointer_up()
                actions.perform()

                if event_name:
                    self.event_sdk.capture_event_with_time_input(event_name, timestamp)
            except Exception as w3c_e:
                raise_if_session_dead(w3c_e)
                # Fallback: log and continue (keeps previous behavior of not raising)
                internal_logger.debug(
                    f"W3C Action swipe failed from ({start_x}, {start_y}) to ({end_x}, {end_y}): {w3c_e}"
                )
        except Exception as e:
            raise_if_session_dead(e)
            internal_logger.debug(
                f"Failed to perform TouchAction swipe from ({start_x}, {start_y}) to ({end_x}, {end_y}): {e}"
            )

    @supported_on(*POINTER)
    def scroll(
        self,
        direction: str,
        duration: int = 1000,
        event_name: Optional[str] = None
    ) -> None:
        driver = self._require_driver()
        fractions = utils.SCROLL_FRACTIONS.get(direction)
        if fractions is None:
            internal_logger.error(f"Scroll direction '{direction}' not supported.")
            return
        if self._is_desktop():
            return self._wheel_scroll(driver, direction, event_name)
        window_size = driver.get_window_size()
        width = window_size["width"]
        height = window_size["height"]
        start_x, start_y, end_x, end_y = (
            int(fraction * size)
            for fraction, size in zip(fractions, (width, height, width, height))
        )
        timestamp = self.event_sdk.get_current_time_for_events()
        try:
            internal_logger.debug(
                f"Scrolling {direction} from ({start_x}, {start_y}) to ({end_x}, {end_y})"
            )
            driver.swipe(start_x, start_y, end_x, end_y, duration)
            if event_name:
                self.event_sdk.capture_event_with_time_input(event_name, timestamp)
        except Exception as e:
            raise_if_session_dead(e)
            internal_logger.debug(f"Failed to scroll {direction}: {e}")

    @_on_tv
    @supported_on(*POINTER)
    def enter_text_element(self, element: Any, text: str | SpecialKey, event_name: Optional[str] = None) -> None:
        if event_name:
            self.event_sdk.capture_event(event_name)

        if isinstance(text, SpecialKey):
            self._press_special_key_in(element, text)
        else:
            internal_logger.debug(f"Entering text into element: {element}")
            field = self._field_for(element)
            try:
                field.send_keys(utils.strip_sensitive_prefix(str(text)))
            except InvalidElementStateException as e:
                # Text typed after the field lost focus can be in another control, so no fallback types it again.
                if self._is_desktop() and self.TYPED_ELSEWHERE in (e.msg or ""):
                    raise OpticsError(Code.E0405, message=e.msg, cause=e) from e
                raise

    def _press_special_key_in(self, element: Any, key: SpecialKey) -> None:
        keycode = self.KEYCODE_MAP.get(key)
        if self._is_desktop():
            self._press_desktop_key_in(element, key)
        elif keycode:
            internal_logger.debug(f"Pressing SpecialKey in element: {key}. Keycode: {keycode}")
            self._require_driver().press_keycode(keycode)
        else:
            internal_logger.warning(f"Unknown special key in element: {key}")
            internal_logger.debug(f"Unknown special key in element, treating as text: {key}")
            element.send_keys(utils.strip_sensitive_prefix(str(key)))

    @_on_tv
    @supported_on(*POINTER)
    def clear_text_element(self, element: Any, event_name: Optional[str] = None) -> None:
        if event_name:
            self.event_sdk.capture_event(event_name)
        internal_logger.debug(f"Clearing text in element: {element}")
        self._field_for(element).clear()

    @staticmethod
    def _takes_text(element: Any) -> bool:
        """A text field by its class, or a desktop control that the driver marks editable, such as a combo box."""
        class_name = element.get_attribute("className") or element.get_attribute("type") or ""
        return appium_fields.is_field(class_name) or element.get_attribute("editable") == "true"

    def _field_for(self, element: Any) -> Any:
        """The field a located caption names, so a label locator types into its input."""
        try:
            if self._takes_text(element):
                return element
            driver = self._require_driver()
            root = etree.fromstring(driver.page_source.encode("utf-8"))
            caption = appium_fields.node_at(root, element.rect, element.text or "")
            field = appium_fields.field_for(root, caption) if caption is not None else None
            if field is None:
                return element
            internal_logger.info(f"'{element.text}' is not a text field; using the field it names.")
            return driver.find_element(AppiumBy.XPATH, appium_fields.absolute_xpath(field))
        except (WebDriverException, etree.XMLSyntaxError) as e:
            if self.is_dead_session_error(e):
                raise
            internal_logger.debug(f"Looking for the field next to {element} failed: {e}")
            return element

    def _is_ios(self) -> bool:
        return self._active_platform() == self.PLATFORM_IOS

    def _press_target(self, element: Any) -> Any:
        """The switch inside an iOS switch row: a tap on the row lands on its label and changes nothing."""
        if not self._is_ios() or element.tag_name != "XCUIElementTypeSwitch":
            return element
        inner = element.find_elements(AppiumBy.CLASS_NAME, "XCUIElementTypeSwitch")
        return inner[-1] if inner else element

    def _is_desktop(self) -> bool:
        return self._active_platform() in DESKTOP

    def _activate_app(self, driver: WebDriver, app_id: str) -> None:
        if not self._is_desktop():
            driver.activate_app(app_id)
            self._wait_until_in_front(driver, app_id)
            return
        self._app_command(driver, "activate_app", app_id)

    def _front_app(self, driver: WebDriver) -> Optional[str]:
        """Package or bundle id of the app in front of a phone; None when this read failed."""
        try:
            if self._active_platform() == ANDROID:
                return driver.current_package
            return driver.execute_script("mobile: activeAppInfo").get("bundleId")
        except Exception as e:
            raise_if_session_dead(e)
            internal_logger.debug(f"Could not read the app in front: {e}")
        return None

    def _shows_system_prompt(self, front: str) -> bool:
        """A permission prompt or system alert over the app, which a popup rule or the next step may answer."""
        return front in ANDROID_SYSTEM_PACKAGES or (front == _IOS_HOME and self.read_alert() is not None)

    def _wait_until_in_front(self, driver: WebDriver, app_id: str) -> None:
        """The activate call returns before the app is in front, and some devices report success for an app that closed."""
        if self._active_platform() not in MOBILE:
            return
        front, settled = self._settled_front(driver, app_id)
        if not settled:
            shown = f"'{front}' is in front: the app closed or did not open" if front else "the app in front could not be read"
            raise OpticsError(Code.E0401, message=f"Launched '{app_id}', but {shown}")

    def _settled_front(self, driver: WebDriver, app_id: str) -> tuple[Optional[str], bool]:
        """The app in front, and whether it became app_id or a system prompt within the settle time."""
        deadline = time.monotonic() + _LAUNCH_SETTLE_S
        while True:
            front = self._front_app(driver)
            if front is not None and (front == app_id or self._shows_system_prompt(front)):
                return front, True
            if time.monotonic() >= deadline:
                return front, False
            time.sleep(_LAUNCH_POLL_S)

    @staticmethod
    def _app_command(driver: WebDriver, route: str, app_id: str) -> None:
        """The client sends app commands as 'mobile:' scripts, which the Xa11y driver does not serve, so use the Appium route."""
        name = f"optics_{route}"
        driver.command_executor.add_command(name, "POST", f"/session/$sessionId/appium/device/{route}")
        driver.execute(name, {"appId": app_id})

    @staticmethod
    def _desktop_key(key: SpecialKey) -> str:
        if key not in _W3C_KEYS:
            raise OpticsError(Code.E0105, message=f"A desktop has no '{key.value}' key.")
        return _W3C_KEYS[key]

    def _press_desktop_key_in(self, element: Any, key: SpecialKey) -> None:
        """Send keys focuses the field first; a chord would go to whatever has focus."""
        self._field_for(element).send_keys(self._desktop_key(key))

    def _type_desktop(self, driver: WebDriver, text: str | SpecialKey) -> None:
        """A key is a chord of its W3C code; text goes to the control with keyboard focus."""
        if isinstance(text, SpecialKey):
            driver.execute_script(_XA11Y_CHORD, {"keys": self._desktop_key(text)})
        else:
            driver.execute_script(_XA11Y_TYPE_TEXT, {"text": utils.strip_sensitive_prefix(str(text))})

    def _wheel_scroll(self, driver: WebDriver, direction: str, event_name: Optional[str]) -> None:
        """Scroll the app's window with the mouse wheel; a touch swipe would select text on a desktop."""
        bounds = self.app_area()
        dx, dy = _SCROLL_WHEEL[direction]
        _wheel(
            driver, bounds["x"] + bounds["width"] / 2, bounds["y"] + bounds["height"] / 2,
            dx * bounds["width"] * 0.6, dy * bounds["height"] * 0.6,
        )
        if event_name:
            self.event_sdk.capture_event(event_name)

    def app_areas(self) -> list[dict]:
        """Where the user sees the app: the viewport, or on a desktop (whole screen) each app window, the active one first."""
        driver = self._require_driver()
        if not self._is_desktop():
            return [{"x": 0, "y": 0, **driver.get_window_size()}]
        windows = sorted((w for w in driver.execute_script(_XA11Y_LIST_WINDOWS) if w.get("bounds")), key=lambda w: not w.get("active"))
        if not windows:
            raise OpticsError(Code.E0401, message="The app has no window on the screen.")
        return [w["bounds"] for w in windows]

    def app_area(self) -> dict:
        """The rect that percentages are of: the viewport, or the app's active window."""
        return self.app_areas()[0]

    @supported_on(*DESKTOP)
    def window_titles(self) -> list[str]:
        windows = self._require_driver().execute_script(_XA11Y_LIST_WINDOWS)
        return [w.get("name") or "" for w in sorted(windows, key=lambda w: not w.get("active"))]

    @supported_on(*DESKTOP)
    def switch_window(self, title: str) -> None:
        self._require_driver().execute_script(_XA11Y_FOCUS_WINDOW, {"name": title})

    @supported_on(*DESKTOP)
    def close_window(self, title: Optional[str] = None) -> None:
        self._require_driver().execute_script(_XA11Y_CLOSE_WINDOW, {"name": title} if title else {})

    def _visible_part(self, element: Any) -> dict:
        """The part of the element in the app window that holds it; a long text view reaches far below the screen."""
        part = largest_part({**element.location, **element.size}, self.app_areas())
        if part is None:
            raise OpticsError(Code.E0401, message="The element is outside every window of the app.")
        return part

    def _swipe_as_wheel(self, x: int, y: int, direction: str, length: int, event_name: Optional[str]) -> None:
        if direction not in _SWIPE_WHEEL:
            internal_logger.error(f"Unknown swipe direction: {direction}")
            return
        dx, dy = _SWIPE_WHEEL[direction]
        _wheel(self._require_driver(), x, y, dx * length, dy * length)
        if event_name:
            self.event_sdk.capture_event(event_name)

    def _enter_text_ios(self, driver: WebDriver, text: str | SpecialKey) -> None:
        """XCUITest has no 'mobile: type' or keycodes; type into the element that has keyboard focus.

        With nothing focused this raises: 'mobile: keys' answers 200 there but types nothing, which
        would let the keyword pass without entering any text.
        """
        if isinstance(text, SpecialKey):
            keys = self.IOS_SPECIAL_KEYS.get(text)
            if keys is None:
                raise OpticsError(Code.E0401, message=f"Special key '{text.value}' is not supported on iOS")
        else:
            keys = utils.strip_sensitive_prefix(str(text))
        try:
            focused = driver.switch_to.active_element
        except WebDriverException as e:
            raise OpticsError(
                Code.E0401, message="No element has keyboard focus on iOS; tap the field before entering text", cause=e
            ) from e
        focused.send_keys(keys)
        if not isinstance(text, SpecialKey):
            self._wait_for_keyboard(driver)

    @staticmethod
    def _wait_for_keyboard(driver: WebDriver) -> None:
        """Return once the keyboard is on screen and still: iOS can raise it a second after typing, moving the page."""
        bottom = driver.get_window_size()["height"]
        deadline = time.monotonic() + _KEYBOARD_TIMEOUT_S
        last = None
        while time.monotonic() < deadline:
            keyboards = driver.find_elements(AppiumBy.CLASS_NAME, "XCUIElementTypeKeyboard")
            if not keyboards:
                return
            top = keyboards[0].rect["y"]
            if top < bottom and top == last:
                return
            last = top
            time.sleep(_POLL_S)

    @supported_on(*POINTER)
    def enter_text(self, text: str | SpecialKey, event_name: Optional[str] = None) -> None:
        driver = self._require_driver()
        if event_name:
            self.event_sdk.capture_event(event_name)

        if self._is_ios():
            self._enter_text_ios(driver, text)
            return
        if self._is_desktop():
            self._type_desktop(driver, text)
            return

        if isinstance(text, SpecialKey):
            keycode = self.KEYCODE_MAP.get(text)
            if keycode:
                internal_logger.debug(
                    f"Pressing Detected SpecialKey: {text}. Keycode: {keycode}"
                )
                internal_logger.debug(f"Pressing SpecialKey: {text}")
                driver.press_keycode(keycode)
            else:
                internal_logger.warning(f"Unknown special key: {text}")
                internal_logger.debug(f"Unknown special key, treating as text: {text}")
                text_to_send = utils.strip_sensitive_prefix(str(text))
                driver.execute_script(self.MOBILE_TYPE_COMMAND, {"text": text_to_send})
        else:
            text_to_send = utils.strip_sensitive_prefix(str(text))
            internal_logger.debug(f"Entering {len(text_to_send)} characters")
            driver.execute_script(self.MOBILE_TYPE_COMMAND, {"text": text_to_send})

    @supported_on(*POINTER)
    def clear_text(self, event_name: Optional[str] = None) -> None:
        driver = self._require_driver()
        if event_name:
            self.event_sdk.capture_event(event_name)
        internal_logger.debug("Clearing text input")
        select_all = self._require_profile().select_all_chord
        if select_all:
            driver.execute_script(_XA11Y_CHORD, {"keys": select_all})
            driver.execute_script(_XA11Y_CHORD, {"keys": "backspace"})
            return
        driver.execute_script(self.MOBILE_CLEAR)

    def press_keycode(self, keycode: str, event_name: Optional[str] = None) -> None:
        driver = self._require_driver()
        if event_name:
            self.event_sdk.capture_event(event_name)
        internal_logger.debug(f"Pressing keycode: {keycode}")
        profile = self._require_profile()
        if profile.keycode_strategy == KEYCODE_RC_NAMED:
            rc_key = profile.resolve_rc_key(utils.strip_sensitive_prefix(str(keycode)))
            payload = {"key": rc_key, **profile.rc_extra_payload}
            internal_logger.debug(f"{profile.rc_command} -> {payload}")
            driver.execute_script(profile.rc_command, payload)
        elif profile.keycode_strategy == KEYCODE_CHORD:
            driver.execute_script(_XA11Y_CHORD, {"keys": utils.strip_sensitive_prefix(str(keycode))})
        else:
            driver.press_keycode(int(utils.strip_sensitive_prefix(keycode)))

    def _handle_special_key_keyboard_input(self, driver: WebDriver, text: SpecialKey) -> None:
        """Send a SpecialKey via keycode or mobile:type fallback."""
        keycode = self.KEYCODE_MAP.get(text)
        if keycode is not None:
            internal_logger.debug(f"Pressing Detected SpecialKey: {text}. Keycode: {keycode}")
            internal_logger.debug(f"Pressing SpecialKey: {text}")
            driver.press_keycode(keycode)
            return
        internal_logger.warning(f"Unknown special key: {text}")
        internal_logger.debug(f"Unknown special key, treating as text: {text}")
        driver.execute_script(
            self.MOBILE_TYPE_COMMAND, {"text": utils.strip_sensitive_prefix(str(text))}
        )

    def _handle_string_keyboard_input(self, driver: WebDriver, text_value: str) -> None:
        """Type a string character-by-character, flushing unmapped chars via mobile:type."""
        text_value = utils.strip_sensitive_prefix(text_value)
        internal_logger.debug(f"Entering {len(text_value)} characters using keyboard (per-char)")
        buffer: List[str] = []
        for ch in text_value:
            keycode = self.get_char_as_keycode(ch)
            if keycode is not None:
                self._flush_keyboard_buffer(driver, buffer)
                self._press_keycode_or_type_char(driver, ch, keycode)
            else:
                buffer.append(ch)
        self._flush_keyboard_buffer(driver, buffer)

    def _flush_keyboard_buffer(self, driver: WebDriver, buffer: List[str]) -> None:
        """Send buffered chars via mobile:type and clear the buffer."""
        if not buffer:
            return
        driver.execute_script(self.MOBILE_TYPE_COMMAND, {"text": "".join(buffer)})
        buffer.clear()

    def _press_keycode_or_type_char(self, driver: WebDriver, ch: str, keycode: int) -> None:
        """Press keycode for char, or fall back to mobile:type on failure."""
        metastate = 1 if ch.isupper() else None
        try:
            if metastate is not None:
                driver.press_keycode(int(keycode), metastate=metastate)
            else:
                driver.press_keycode(int(keycode))
        except Exception:
            internal_logger.debug("press_keycode failed for a character, falling back to script typing")
            driver.execute_script(self.MOBILE_TYPE_COMMAND, {"text": ch})

    @supported_on(*POINTER)
    def enter_text_using_keyboard(
        self,
        text: str | SpecialKey,
        event_name: Optional[str] = None
    ) -> None:
        driver = self._require_driver()
        try:
            timestamp = self.event_sdk.get_current_time_for_events()
            if self._is_ios():
                self._enter_text_ios(driver, text)
            elif self._is_desktop():
                self._type_desktop(driver, text)
            elif isinstance(text, SpecialKey):
                self._handle_special_key_keyboard_input(driver, text)
            else:
                self._handle_string_keyboard_input(driver, str(text))
            if event_name:
                self.event_sdk.capture_event_with_time_input(event_name, timestamp)
        except OpticsError:
            raise
        except Exception as e:
            raise OpticsError(Code.E0401, message=f"Error during text input: {plain(e)}", cause=e) from e

    def get_char_as_keycode(self, char: str) -> Optional[int]:
        # Basic lowercase mapping; extend as needed
        mapping = {
            "a": 29,
            "b": 30,
            "c": 31,
            "d": 32,
            "e": 33,
            "f": 34,
            "g": 35,
            "h": 36,
            "i": 37,
            "j": 38,
            "k": 39,
            "l": 40,
            "m": 41,
            "n": 42,
            "o": 43,
            "p": 44,
            "q": 45,
            "r": 46,
            "s": 47,
            "t": 48,
            "u": 49,
            "v": 50,
            "w": 51,
            "x": 52,
            "y": 53,
            "z": 54,
            "0": 7,
            "1": 8,
            "2": 9,
            "3": 10,
            "4": 11,
            "5": 12,
            "6": 13,
            "7": 14,
            "8": 15,
            "9": 16,
            " ": 62,
            "\n": 66,  # Enter key
        }

        # Handle lowercase input so uppercase letters map to correct keycodes
        return mapping.get(char.lower())

    @supported_on(*MOBILE)
    def go_back(self, event_name: Optional[str] = None) -> None:
        """iOS has no system back: XCUITest taps a navigation bar button, and when the screen has
        none it only logs, which would let the keyword pass without going back.
        """
        driver = self._require_driver()
        if self._is_ios() and not driver.find_elements(
            AppiumBy.IOS_CLASS_CHAIN, "**/XCUIElementTypeNavigationBar/XCUIElementTypeButton"
        ):
            raise OpticsError(
                Code.E0401, message="No navigation bar back button on this iOS screen; Go Back has nothing to tap"
            )
        if event_name:
            self.event_sdk.capture_event(event_name)
        driver.back()

    @supported_on(*MOBILE)
    def rotate(self, orientation: str, event_name: Optional[str] = None) -> None:
        driver = self._require_driver()
        if event_name:
            self.event_sdk.capture_event(event_name)
        driver.orientation = orientation

    @supported_on(*MOBILE)
    def background_app(self, seconds: float, event_name: Optional[str] = None) -> None:
        driver = self._require_driver()
        if event_name:
            self.event_sdk.capture_event(event_name)
        driver.background_app(seconds)

    @supported_on(*MOBILE)
    def get_clipboard_text(self) -> str:
        """Read plaintext from the Android or iOS clipboard (emulator, simulator or device)."""
        driver = self._require_driver()
        try:
            text = driver.get_clipboard_text()
        except Exception as e:
            raise_if_session_dead(e)
            raise OpticsError(
                Code.E0401, message=f"Could not read the clipboard: {plain(e)}", cause=e
            ) from e
        return "" if text is None else str(text)

    @supported_on(*MOBILE)
    def set_clipboard_text(self, text: str, event_name: Optional[str] = None) -> None:
        """Write plaintext to the Android or iOS clipboard (emulator, simulator or device)."""
        driver = self._require_driver()
        if event_name:
            self.event_sdk.capture_event(event_name)
        try:
            driver.set_clipboard_text(text)
        except Exception as e:
            raise_if_session_dead(e)
            raise OpticsError(
                Code.E0401, message=f"Could not set the clipboard: {plain(e)}", cause=e
            ) from e

    @_on_tv
    @supported_on(*POINTER)
    def get_text_element(self, element: Any) -> str:
        # XCUITest has no "text" attribute and raises for it; its own text read gives the value, else the label.
        text = element.text if self._is_ios() else element.get_attribute("text")
        # A field of a web page has an empty text read: what it holds is in its value.
        if text is None or (text == "" and self.is_web_page()):
            try:
                value = element.get_attribute("value")
            except WebDriverException:
                value = None
            text = text if value is None else value
        if text is None:
            raise OpticsError(Code.E0401, message="The element has no text")
        return text

    @supported_on(*POINTER)
    def is_element_checked(self, element: Any) -> bool:
        # UiAutomator2 maps is_selected() to "selected", not "checked"; XCUITest switches report value 1/0.
        if self._is_ios():
            return str(element.get_attribute("value")).lower() in ("1", "true")
        return str(element.get_attribute("checked")).lower() == "true"

    # helper functions
    def pixel_2_appium(self, x: int, y: int, screenshot: Any) -> Optional[tuple[int, int]]:
        driver = self._require_driver()
        if not x or not y:
            return None
        window_size = driver.get_window_size()
        screen_width = window_size["width"]
        screen_height = window_size["height"]
        internal_logger.debug(f"Appium Window Size: {screen_width, screen_height}")
        screenshot_height, screenshot_width = screenshot.shape[:2]
        internal_logger.debug(f"screenshot size: {screenshot_width, screen_height}")
        scaled_x = int(x * screen_width / screenshot_width)
        scaled_y = int(y * screen_height / screenshot_height)
        internal_logger.debug(f"scaled values : {scaled_x, scaled_y}")
        return scaled_x, scaled_y

    # action keywords

    @_on_tv
    @supported_on(*POINTER)
    def press_element(self, element: Any, repeat: int, event_name: Optional[str] = None) -> None:
        timestamp = None
        for _ in range(repeat):
            try:
                timestamp = self.event_sdk.get_current_time_for_events()
                self._press_target(element).click()
            except Exception as e:
                raise_if_session_dead(e)
                raise OpticsError(Code.E0401, message=f"Error occurred while clicking on element: {plain(e)}", cause=e) from e
        if event_name and timestamp is not None:
            self.event_sdk.capture_event_with_time_input(event_name, timestamp)
            internal_logger.debug("Clicked on element: %s at %s", element, timestamp)

    @supported_on(*POINTER)
    def press_coordinates(self, coor_x: int, coor_y: int, event_name: Optional[str] = None) -> None:
        """
        Press an element by absolute coordinates.

        Args:
            self.tap_at_coordinates(coor_x, coor_y, event_name)
            coor_y (int): The y-coordinate to press.
            repeat (int): The number of times to repeat the press.
            event_name (str | None): The name of the event to trigger, if any.
        """
        coor_x, coor_y = int(coor_x), int(coor_y)
        internal_logger.debug(f"Pressing at coordinates: ({coor_x}, {coor_y})")
        self.tap_at_coordinates(coor_x, coor_y, event_name=event_name)

    @supported_on(*POINTER)
    def press_percentage_coordinates(
        self,
        percentage_x: float,
        percentage_y: float,
        repeat: int,
        event_name: Optional[str] = None
    ) -> None:
        percentage_x, percentage_y = int(percentage_x), int(percentage_y)
        area = self.app_area()
        x = area["x"] + int(area["width"] * percentage_x / 100)
        y = area["y"] + int(area["height"] * percentage_y / 100)
        for _ in range(repeat):
            internal_logger.debug(
                f"Pressing at percentage coordinates: ({percentage_x}%, {percentage_y}%)"
            )
            self.press_coordinates(x, y, event_name=event_name)

    @supported_on(*POINTER)
    def press_xpath_using_coordinates(self, xpath: str, event_name: Optional[str] = None) -> None:
        """
        Press an element by its XPath using the bounding box coordinates.
        Can be used as a fallback method when interacting with element is not possible.
        Args:
            xpath (str): The XPath of the element to press.
            event_name (str | None): The name of the event to trigger, if any.
        """
        if self.ui_helper is None:
            raise OpticsError(Code.E0101, message="UIHelper is not initialized.")
        bbox = self.ui_helper.get_bounding_box_for_xpath(xpath)
        if bbox:
            # Unpack bbox as ((x1, y1), (x2, y2))
            (x1, y1), (x2, y2) = bbox
            x_centre = (x1 + x2) // 2
            y_centre = (y1 + y2) // 2
            self.tap_at_coordinates(x_centre, y_centre, event_name=event_name)
        else:
            internal_logger.debug(
                f"Bounding box not found for element with xpath: {xpath}"
            )

    @supported_on(*POINTER)
    def long_press(self, target: Any, seconds: float, event_name: Optional[str] = None) -> None:
        x, y = self._gesture_point(target)
        actions = self._pointer_actions()
        actions.pointer_action.move_to_location(x, y).pointer_down().pause(seconds).pointer_up()
        internal_logger.debug(f"Long pressing at ({x}, {y}) for {seconds}s")
        self._perform_gesture(actions, "long press", event_name)

    @supported_on(*POINTER)
    def drag(self, source: Any, target: Any, event_name: Optional[str] = None) -> None:
        (x, y), (to_x, to_y) = self._gesture_point(source), self._gesture_point(target)
        actions = self._pointer_actions()
        pointer = actions.pointer_action
        pointer.move_to_location(x, y).pointer_down().pause(0 if self._is_desktop() else _TOUCH_DRAG_HOLD_S)
        pointer.source.create_pointer_move(duration=_DRAG_MOVE_MS, x=to_x, y=to_y, origin="viewport")
        pointer.pause(_DROP_PAUSE_S).pointer_up()
        internal_logger.debug(f"Dragging from ({x}, {y}) to ({to_x}, {to_y})")
        self._perform_gesture(actions, "drag", event_name)

    def _gesture_point(self, located: Any) -> tuple[int, int]:
        """Where a gesture touches ``located``: a point as it is, an element at the centre of its visible part."""
        if isinstance(located, tuple):
            return int(located[0]), int(located[1])
        part = self._visible_part(located)
        return part["x"] + part["width"] // 2, part["y"] + part["height"] // 2

    def _pointer_actions(self) -> ActionBuilder:
        """W3C actions of one pointer: a finger on a phone, the mouse on a desktop, where a touch would select text."""
        kind, name = (interaction.POINTER_MOUSE, "mouse") if self._is_desktop() else (interaction.POINTER_TOUCH, "finger")
        return ActionBuilder(self._require_driver(), mouse=PointerInput(kind, name), duration=0)

    def _perform_gesture(self, actions: ActionBuilder, gesture: str, event_name: Optional[str]) -> None:
        timestamp = self.event_sdk.get_current_time_for_events()
        try:
            actions.perform()
        except WebDriverException as e:
            raise_if_session_dead(e)
            # The actions may have stopped after the press: let go of what the server still holds down.
            with suppress(WebDriverException):
                actions.clear_actions()
            raise OpticsError(Code.E0401, message=f"The {gesture} failed: {plain(e)}", cause=e) from e
        if event_name:
            self.event_sdk.capture_event_with_time_input(event_name, timestamp)

    def appium_find_element(self, element: str) -> Optional[Any]:
        element_type: str = utils.determine_element_type(element)
        if self.driver is None:
            internal_logger.error(self.NOT_INITIALIZED)
            return None
        if element_type == "XPath":
            return self.driver.find_element(AppiumBy.XPATH, element)
        elif element_type == "Text":
            return self.driver.find_element(AppiumBy.ACCESSIBILITY_ID, element)
        else:
            internal_logger.error(f"Unknown element type: {element_type}")
            return None

    def _is_deeplink(self, value: str) -> bool:
        return isinstance(value, str) and "://" in value

    @supported_on(*MOBILE)
    @contextmanager
    def web_context(self, queries: Sequence[tuple[str, str]] = ()) -> Iterator[WebDriver]:
        """Run the body in the foreground app's front web page, on iOS the first holding a ``queries`` match; then go native."""
        driver = self._require_driver()
        try:
            if self._is_ios():
                self._enter_ios_web_context(driver, queries)
            else:
                self._enter_android_web_context(driver)
            yield driver
        finally:
            try:
                driver.switch_to.context(self.NATIVE_CONTEXT)
            except WebDriverException as e:
                raise_if_session_dead(e)
                raise OpticsError(
                    Code.E0106,
                    message="The session could not return to the native context after reading the web page; "
                            "start a new session.",
                    cause=e,
                ) from e

    def _enter_android_web_context(self, driver: WebDriver) -> None:
        package = driver.current_package
        if not self._reenter_web_context(driver, package):
            context, page_url, app_webviews = self._foreground_web_context(driver, package)
            try:
                try:
                    driver.switch_to.context(context)
                except NoSuchContextException:
                    # A browserName session exposes its browser under one fixed context name.
                    if self.BROWSER_SESSION_CONTEXT not in driver.contexts:
                        raise
                    context = self.BROWSER_SESSION_CONTEXT
                    driver.switch_to.context(context)
            except WebDriverException as e:
                # Seen with Samsung Internet, whose DevTools socket chromedriver cannot attach to.
                reason = e.msg.splitlines()[0] if e.msg else type(e).__name__
                raise OpticsError(
                    Code.E0201,
                    message=f"Cannot read the web page shown by '{package}': {reason}. Web locators work "
                            "in Chrome and in WebViews with debugging enabled; use text locators or OCR here.",
                    cause=e,
                ) from e
            self._focus_window(driver, page_url)
            self._known_web_contexts[(driver.session_id, package)] = (context, app_webviews)

    def _enter_ios_web_context(self, driver: WebDriver, queries: Sequence[tuple[str, str]] = ()) -> None:
        """Enter the visible page of the app in front: its WKWebView, a Safari sheet (SafariViewService) or Safari."""
        pid = driver.execute_script("mobile: activeAppInfo").get("pid")
        listed = [
            context for context in driver.execute_script(_GET_CONTEXTS) or []
            if str(context.get("id", "")).startswith("WEBVIEW_")
        ]
        self._frozen_web_contexts &= {_ios_page(context) for context in listed}
        candidates = sorted(
            (
                context for context in listed
                if _ios_page(context) not in self._frozen_web_contexts
                and (context.get("bundleId") == _SAFARI_VIEW_SERVICE or _ios_context_pid(context["id"]) == pid)
            ),
            key=lambda context: (context.get("bundleId") != _SAFARI_VIEW_SERVICE, context["id"] != self._ios_web_context),
        )
        fallback = None
        for context in candidates:
            try:
                driver.switch_to.context(context["id"])
                if not self._attached_tab_visible(driver):
                    continue
                if context.get("bundleId") in _ONE_PAGE_ON_SCREEN or _page_holds(driver, queries):
                    self._ios_web_context = context["id"]
                    return
                fallback = fallback or context["id"]
            except TimeoutException:
                # A page left behind by a closed view answers nothing until webviewAtomWaitTimeout; skip it until
                # its address or title changes, as a live page that was only busy loading does.
                self._frozen_web_contexts.add(_ios_page(context))
            except WebDriverException as e:
                raise_if_session_dead(e)
                internal_logger.debug(f"Appium: cannot read web context {context['id']}: {e.msg}")
        if fallback is not None:
            driver.switch_to.context(fallback)
            self._ios_web_context = fallback
            return
        raise OpticsError(
            Code.E0201,
            message="No visible web content in the app in front. An app's WKWebView is automatable only when the app "
                    "sets isInspectable; on a real device, also turn on Web Inspector and Remote Automation in "
                    "Settings > Apps > Safari > Advanced.",
        )

    def _reenter_web_context(self, driver: WebDriver, package: str) -> bool:
        """Re-enter ``package``'s known web context, skipping ``mobile: getContexts``, which hangs on frozen apps."""
        known = self._known_web_contexts.get((driver.session_id, package))
        if known is None:
            return False
        context, app_webviews = known
        try:
            driver.switch_to.context(context)
            handles = driver.window_handles
            # Once the attached tab closes (NoSuchWindowException), only Chrome's page list says which tab it shows.
            if driver.current_window_handle not in handles:
                return False
            if len(handles) > 1 and (app_webviews or not self._attached_tab_visible(driver)):
                return False
        except WebDriverException:
            return False
        return True

    def _foreground_web_context(self, driver: WebDriver, package: str) -> tuple[str, str | None, int]:
        """The foreground package's web context, its front page URL (pages list most recent first), and app WebView count."""
        owned = [
            webview for webview in driver.execute_script(_GET_CONTEXTS) or []
            if _context_name(webview) and webview.get("pages")
            and ((webview.get("info") or {}).get("Android-Package") == package
                 or _context_name(webview) == f"WEBVIEW_{package}")
        ]
        if owned:
            app_webviews = sum(_is_app_webview_page(page) for webview in owned for page in webview["pages"])
            return _context_name(owned[0]), owned[0]["pages"][0].get("url"), app_webviews
        raise OpticsError(
            Code.E0201,
            message=f"No web content found in the foreground app '{package}'. An app's "
                    "WebView is automatable only when the app enables WebView debugging.",
        )

    def _focus_window(self, driver: WebDriver, page_url: str | None) -> None:
        """Focus the tab showing the front page, matched by URL in the DevTools target list, which has no tab order."""
        handles = driver.window_handles
        attached = self._attach_open_tab(driver, handles)
        if len(handles) < 2 or not page_url:
            return
        driver.command_executor.add_command(_CDP_EXECUTE, "POST", "/session/$sessionId/goog/cdp/execute")
        targets = driver.execute(_CDP_EXECUTE, {"cmd": "Target.getTargets", "params": {}})["value"]["targetInfos"]
        matches = [
            target["targetId"] for target in targets
            if target.get("url") == page_url and target.get("targetId") in handles
        ]
        if len(matches) > 1 and attached in matches:
            # Same-URL tabs (a reopened Custom Tab link): keep the attached one only if it is the visible one.
            matches = [attached] if self._attached_tab_visible(driver) else [h for h in matches if h != attached]
        if len(matches) != 1:
            reason = "several tabs show" if matches else "no tab shows"
            raise OpticsError(
                Code.E0201,
                message=f"Cannot tell which browser tab is on screen: {reason} '{page_url}'. "
                        "Close the other tabs, or open the page once.",
            )
        if matches[0] != attached:
            driver.switch_to.window(matches[0])
            self._attached_tabs.append(matches[0])

    def _attach_open_tab(self, driver: WebDriver, handles: list[str]) -> str:
        """The attached tab, or once it closed, the most recently attached one still open."""
        try:
            attached = driver.current_window_handle
        except NoSuchWindowException:
            # DevTools commands need an open tab. Chrome goes back to the tab it showed before the closed one, so
            # this is usually the one in front; switching to any other brings it forward until the URL match.
            attached = next((h for h in reversed(self._attached_tabs) if h in handles), handles[0])
            driver.switch_to.window(attached)
        self._attached_tabs = [h for h in self._attached_tabs if h in handles and h != attached] + [attached]
        return attached

    @staticmethod
    def _attached_tab_visible(driver: WebDriver) -> bool:
        return driver.execute_script(_PAGE_SHOWN_JS) is True

    def web_element_screen_rect(self, element: Any) -> dict[str, int]:
        """Device-screen rectangle of an element found inside :meth:`web_context`."""
        driver = self._require_driver()
        left, top, width, height = driver.execute_script(_WEB_RECT_JS, element)
        transform = self._web_transform(driver)
        rect = transform.to_screen({"x": left, "y": top, "width": width, "height": height})
        # The page reports its own geometry, so it must not move a tap onto native controls.
        if not _holds(transform.web_view, rect["x"] + rect["width"] // 2, rect["y"] + rect["height"] // 2):
            raise OpticsError(
                Code.E0201,
                message="Cannot place the web element: its centre is outside the web view that shows the page.",
            )
        return rect

    def web_rects_to_screen(self, rects: list[dict[str, Any] | None]) -> list[dict[str, Any] | None]:
        """Unclamped screen rects of page boxes."""
        transform = self._web_transform(self._require_driver())
        return [None if rect is None else transform.to_screen(rect) for rect in rects]

    def _web_transform(self, driver: WebDriver) -> _PageTransform:
        """Screen origin and screen units per CSS pixel of the page, from a probe or, for an unlisted page, the browser's views."""
        label = f"optics-probe-{uuid.uuid4().hex}"
        context = driver.current_context
        *box, viewport = driver.execute_script(_PROBE_JS, label)
        platform = "ios" if self._is_ios() else "android"
        # Some Chrome builds report an image's aria-label as its text rather than its content description.
        query = (AppiumBy.ACCESSIBILITY_ID, label) if platform == "ios" else (
            AppiumBy.ANDROID_UIAUTOMATOR, f'new UiSelector().description("{label}");new UiSelector().text("{label}")'
        )
        try:
            driver.switch_to.context(self.NATIVE_CONTEXT)
            try:
                rects, web_views = self._native_probe(driver, query, platform)
                if self._page_unlisted:
                    # A modal with a transform moves the probe inside it, so take the viewport's own box.
                    box = viewport[:4]
                    rects = web_views = self._unlisted_viewport(driver, *viewport[2:])
            finally:
                driver.switch_to.context(context)
        finally:
            driver.execute_script(_PROBE_REMOVE_JS, label)
        left, top, width, height = box
        if len(rects) != 1 or not width or not height:
            raise OpticsError(
                Code.E0201,
                message="Cannot place the web element: the page is not in the screen's accessibility tree.",
            )
        native = rects[0]
        web_view = _web_view_under(native, web_views)
        factor_x, factor_y = native["width"] / width, native["height"] / height
        return _PageTransform(
            native["x"] - left * factor_x, native["y"] - top * factor_y, factor_x, factor_y, web_view
        )

    def _native_probe(
        self, driver: WebDriver, query: tuple[str, str], platform: str,
    ) -> tuple[list[dict[str, int]], list[dict[str, int]]]:
        """The probe's native rects and the web views on the screen."""
        # Showing the browser again did not list this page, so no probe is there to wait for.
        if self._page_unlisted and self._in_browser(driver, platform) and not self._web_views(driver, platform):
            return [], []
        rects = self._probe_rects(driver, query)
        shown_again = not rects and self._in_browser(driver, platform)
        if shown_again:
            # Chrome drops the page from the accessibility tree when a tab is activated just after the
            # one in front closed, until the browser is shown again.
            driver.execute_script("mobile: backgroundApp", {"seconds": 0})
            rects = self._probe_rects(driver, query)
        web_views = self._web_views(driver, platform)
        self._page_unlisted = shown_again and not web_views
        return rects, web_views

    def _in_browser(self, driver: WebDriver, platform: str) -> bool:
        return platform == "android" and driver.current_package in self.ANDROID_BROWSER_PACKAGES.values()

    @staticmethod
    def _web_views(driver: WebDriver, platform: str) -> list[dict[str, int]]:
        return [e.rect for e in driver.find_elements(AppiumBy.CLASS_NAME, _WEB_VIEW_CLASS[platform])]

    def _unlisted_viewport(
        self, driver: WebDriver, width: float, height: float, pixel_ratio: float,
    ) -> list[dict[str, int]]:
        """Screen rect of the visual viewport of a browser page that Android does not list, from the browser's own views."""
        root = etree.fromstring(driver.page_source.encode("utf-8"))
        area = appium_browser_view.page_area(root, tuple(self.ANDROID_BROWSER_PACKAGES.values()))
        viewport = area and appium_browser_view.viewport_in(area, width, height, pixel_ratio)
        return [viewport] if viewport else []

    @staticmethod
    def _probe_rects(driver: WebDriver, query: tuple[str, str]) -> list[dict[str, int]]:
        deadline = time.monotonic() + _PROBE_TIMEOUT_S
        # Android lists a new node in its accessibility tree a moment after the page adds it.
        while not (rects := [element.rect for element in driver.find_elements(*query)]):
            if time.monotonic() >= deadline:
                break
            time.sleep(_POLL_S)
        return rects

    def _open_deeplink(
            self,
            driver: WebDriver,
            deeplink: str,
    ) -> None:

        platform = (
                self.capabilities.get(self.CAP_PLATFORM_NAME)
                or self.capabilities.get(self.CAP_APPIUM_PLATFORM_NAME)
        )

        if not platform:
            raise OpticsError(
                Code.E0104,
                message="platformName capability missing",
            )

        platform = str(platform).lower()

        if platform == self.PLATFORM_ANDROID:
            self._open_android_deeplink(driver, deeplink)
            return

        if platform == self.PLATFORM_IOS:
            self._open_ios_deeplink(driver, deeplink)
            return

        raise OpticsError(
            Code.E0104,
            message=f"Unsupported platform: {platform}",
        )

    def _open_android_deeplink(
            self,
            driver: WebDriver,
            deeplink: str,
    ) -> None:

        args = {"url": deeplink}
        # A browser session opens web links in its own browser, not the device default.
        browser = self.ANDROID_BROWSER_PACKAGES.get(str(self._session_capabilities().get("browserName", "")).lower())
        if browser and urlsplit(deeplink).scheme in ("http", "https"):
            args["package"] = browser
        try:
            driver.execute_script("mobile: deepLink", args)
        except WebDriverException as e:
            raise OpticsError(Code.E0401, message=f"Failed to open '{deeplink}': {e.msg}", cause=e) from e
        internal_logger.debug(f"Android deep link launched: {deeplink}")

    def _open_ios_deeplink(
            self,
            driver: WebDriver,
            deeplink: str,
    ) -> None:

        driver.execute_script(
            "mobile: launchApp",
            {"bundleId": "com.apple.mobilesafari"},
        )

        driver.get(deeplink)

        internal_logger.debug(
            f"iOS deep link launched: {deeplink}"
        )

    def page_source(self) -> str:
        """The UI tree as XML. A TV answers HTML, so its DOM is snapshotted into the same shape instead."""
        driver = self._require_driver()
        return tv_page_source.page_source(driver.execute_script) if self.is_web_ui() else driver.page_source

    @supported_on(*MOBILE)
    def read_logs(self, since_last_call: bool = False) -> list[LogRecord]:
        """logcat on Android, Android TV included, and the system and crash logs on iOS, as the Appium server captured
        them; each read hands out only the lines that came after the last one, so they are kept here."""
        driver = self._require_driver()
        platform = self._active_platform()
        if platform not in LOG_TYPES:
            raise OpticsError(Code.E0105, message="Get Logs needs a session whose platformName is Android or iOS.")
        self._logs.drain(lambda: self._device_logs(driver, platform))
        return self._logs.read(since_last_call)

    def _device_logs(self, driver: WebDriver, platform: str) -> list[LogRecord]:
        """Every log type the platform has that the server can read; E0105 when it can read none of them."""
        records: list[LogRecord] = []
        refused: list[str] = []
        for kind in LOG_TYPES[platform]:
            try:
                entries = driver.execute(Command.GET_LOG, {"type": kind})[self.RESPONSE_VALUE]
            except WebDriverException as e:
                raise_if_session_dead(e)
                refused.append(f"{kind}: {e.msg}")
                continue
            records.extend(self._app_lines(kind, [appium_record(kind, entry) for entry in entries or ()]))
        if len(refused) == len(LOG_TYPES[platform]):
            raise OpticsError(Code.E0105, message=(
                f"The Appium server keeps no device log for this session ({'; '.join(refused)}). "
                f"Remove {SKIP_CAPTURE[platform]} from the capabilities if it is set."
            ))
        for reason in refused:
            internal_logger.debug(f"[Get Logs] Skipped a log type the server could not read: {reason}")
        return records

    def _app_lines(self, kind: str, records: list[LogRecord]) -> list[LogRecord]:
        """Logcat cut to the lines of the app the session names; the whole device's when it names none."""
        app = self._own_app() if kind == "logcat" else None
        if not app:
            return records
        return self._app_logcat.setdefault(app, AppLogcat(app)).lines(records)

    # the Appium server holds the session, so any process that reaches the same server can attach to it
    supports_session_migration: ClassVar[bool] = True
    REATTACH_HANDLE = "reattach_handle"

    def get_reattach_params(self) -> dict[str, Any]:
        session_id = self.get_session_id()
        if not session_id:
            raise OpticsError(Code.E0101, message="There is no live Appium session to hand over.")
        # the server URL stays in the session's driver config: it can carry credentials, and the handle is enough
        return {self.REATTACH_HANDLE: session_id}

    def reattach(self, params: dict[str, Any]) -> str:
        session_id = params.get(self.REATTACH_HANDLE)
        if not isinstance(session_id, str) or not session_id:
            raise OpticsError(Code.E0104, message=f"Reattach needs the '{self.REATTACH_HANDLE}' of a live Appium session.")
        held = self.get_session_id()
        if held and held != session_id:
            # attaching quits the session this driver holds, which may be the one a test is still running on
            raise OpticsError(Code.E0102, message=f"This driver still holds Appium session {held}; detach it first.")
        if held != session_id:
            self.attach_to_session(session_id, executor_url=self.appium_server_url)
        # neither attaching nor a held id asks the server, and a held session may have hit its newCommandTimeout
        try:
            self.driver.get_window_size()
        except OpticsError:
            self.driver = None
            raise
        except InvalidSessionIdException as e:
            self.driver = None
            # a remote caller gets no word of the server's reply, as when its session starts
            cause = None if self._is_remote_caller() else e
            raise OpticsError(
                Code.E0102,
                message=f"Appium session {session_id} is gone from {redact_url(self.appium_server_url)}; "
                        "no new session was started in its place.",
                cause=cause,
            ) from cause
        except (NoSuchWindowException, UnknownMethodException):
            pass  # the server answered for this session: it has it, with no window open or without this command
        except Exception as e:  # nothing else proves the session still runs or is gone: keep it for the next request
            self.driver = None
            cause = None if self._is_remote_caller() else e
            raise OpticsError(
                Code.E0101,
                message=f"Could not ask {redact_url(self.appium_server_url)} whether Appium session {session_id} "
                        "still runs; send the request again.",
                cause=cause,
            ) from cause
        internal_logger.info("Reattached to Appium session %s.", session_id)
        return session_id

    def detach(self) -> None:
        """Drop this client and keep the session on the server; Appium ends it after its ``newCommandTimeout``."""
        if self.driver is None:
            return
        internal_logger.info("Detached from Appium session %s; it stays open on the server.", self.get_session_id())
        self.driver = None
        self.event_sdk.send_all_events()
