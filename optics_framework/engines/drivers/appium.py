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
from pathlib import Path
from typing import Any, Dict, List, NoReturn, Optional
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
from optics_framework.common.driver_interface import DriverInterface, StepObservation, nth_press
from optics_framework.common.popup_screen import PopupScreen
from optics_framework.common.permissions import android_permissions
from optics_framework.common.logging_config import execution_logger, internal_logger, redact_secret_values
from optics_framework.common import test_context, utils
from optics_framework.common.utils import (
    DEFAULT_APPIUM_URL,
    SESSION_ID_CAPS,
    SpecialKey,
    promote_appium_options,
    server_address,
    session_to_attach,
)
from optics_framework.common.eventSDK import EventSDK
from optics_framework.engines.drivers.appium_UI_helper import UIHelper
from optics_framework.engines.drivers.appium_failure_recording import AndroidFailureRecording
from optics_framework.engines.drivers import appium_browser_view, appium_fields, tv_page_source
from optics_framework.engines.drivers.appium_network import (
    AppiumNetwork, TRANSPORT_TIMEOUTS, can_keep_chromedriver, command_deadline, enable_performance_log,
    execute_cdp, network_action, remaining_command_time, UNSUPPORTED_CAPTURE,
)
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
from optics_framework.common.error import OpticsError, Code, PartlyActed, plain
from optics_framework.common.session_liveness import is_webdriver_server_unreachable, raise_if_session_dead, restarting
from optics_framework.common.session_logs import LogRecord, SessionLog
from optics_framework.engines.drivers.appium_logs import LOG_TYPES, SKIP_CAPTURE, AppLogcat, appium_record

_MAX_ERROR_OUTPUT_LINES = 20
_ANDROID_PACKAGE = re.compile(r"[A-Za-z]\w*(?:\.[A-Za-z]\w*)*", re.ASCII)
# Chrome on Android draws a page's alert, confirm and prompt over the tab, in the native tree; the page cannot be
# reached until it is answered, and chromedriver loses it once the session goes native, so it is answered there.
_CHROME_ID = "com.android.chrome:id/"
_CHROME_JS_DIALOG = _CHROME_ID + "tab_modal_dialog_container"
# Chrome draws the dialog shortly after the tap that opens it (Chrome 158 on Android 16: 0.34-0.40 s), and a look into
# the page before then makes Chrome drop the tab; so a tap on a Chrome page waits about twice that for one.
_CHROME_DIALOG_SHOW_S = 0.8
_CHROME_DIALOG_POLL_S = 0.1
_IDLE_SETTING = "waitForIdleTimeout"

_CAPTURE_PREPARE_S = 10
_CAPTURE_RESTORE_S = 3
_DIRECTIONS = {"up": (0, -1), "down": (0, 1), "left": (-1, 0), "right": (1, 0)}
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
# What appium-xa11y-driver tells, in its session reply, about a session that keeps the app behind other windows.
_XA11Y_BACKGROUND = "xa11y:background"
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


_IDEVICEINSTALLER_USAGE_ERROR = 2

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
    """Keep server URL queries and apply a deadline to network capture commands."""

    def __init__(self, query: str, client_config: AppiumClientConfig, **kwargs: Any) -> None:
        self._forwarded_query = query
        super().__init__(client_config=client_config, **kwargs)

    def _request(self, method, url, body=None):  # type: ignore[override]
        if self._forwarded_query:
            parts = urlsplit(url)
            query = "&".join(q for q in (parts.query, self._forwarded_query) if q)
            url = urlunsplit(parts._replace(query=query))
        remaining = remaining_command_time()
        if remaining is None:
            return super()._request(method, url, body=body)
        original_timeout = self._client_config.timeout
        self._client_config.timeout = remaining
        try:
            return super()._request(method, url, body=body)
        finally:
            self._client_config.timeout = original_timeout


_JSON_WIRE_NO_SUCH_DRIVER = 6
_JSON_WIRE_UNKNOWN_ERROR = 13


class _HttpStatusErrorHandler(MobileErrorHandler):
    """Raise on every failed HTTP reply (not only W3C ``error`` payloads), matching Selenium Java.

    ``MobileErrorHandler`` otherwise returns non-W3C 4xx bodies (like BrowserStack dropped-session 404s) as command results.
    """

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
_CONNECTIVITY = ("wifi", "data", "airplaneMode")


def _command_executor_and_config(
    server_url: str,
    timeout: int,
    *,
    remote: bool = False,
    addresses: tuple[str, ...] = (),
    capture_responses: bool = False,
) -> tuple[str | AppiumConnection, AppiumClientConfig | None]:
    """Return ``(command_executor, client_config)``; ``client_config`` is ``None`` when the executor owns it."""
    if not capture_responses and "?" not in server_url and "#" not in server_url:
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


def _swipe_unit(direction: Any) -> tuple[int, int] | None:
    """Turn a direction into a unit ``(dx, dy)`` vector, or log and return ``None`` if unknown."""
    unit = _DIRECTIONS.get(direction) if isinstance(direction, str) else None
    if unit is None:
        internal_logger.error(f"Unknown swipe direction: {direction}")
    return unit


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


UIA2_SERVER_GONE = "instrumentation process is not running"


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
        SpecialKey.ENTER: 66,
        SpecialKey.TAB: 61,
        SpecialKey.BACKSPACE: 67,
        SpecialKey.SPACE: 62,
        SpecialKey.ESCAPE: 111,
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
        self._held_session = False
        self._attached = False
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

        capabilities = promote_appium_options(dict(config.get(self.CONFIG_CAPABILITIES) or {}))
        self._record_on_failure = capabilities.pop("record_on_failure", False)
        capabilities.pop("appium:record_on_failure", None)
        if not isinstance(self._record_on_failure, bool):
            raise OpticsError(Code.E0501, message="capabilities.record_on_failure must be true or false.")
        self._failure_recording: AndroidFailureRecording | None = None

        self.capabilities: Dict[str, Any] = capabilities
        self._capture_responses = self.capabilities.get("capture_responses", False)
        if not isinstance(self._capture_responses, bool):
            raise OpticsError(Code.E0501, message="Appium capability capture_responses must be a boolean")
        self._network_action_active = False
        self._network = AppiumNetwork() if self._capture_responses else None
        if not self.capabilities:
            internal_logger.debug("No capabilities found in config")
            raise OpticsError(Code.E0104, message="Appium capabilities not found in config")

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
        self._session_server_url: str = self.appium_server_url
        # Wi-Fi, mobile data and airplane mode before Set Network first changed them, by _network_owner; terminate restores.
        self._network_before: dict[tuple[str, str, str], dict[str, bool]] = {}
        self._dialog_answer: tuple[bool, str | None] = (False, None)
        self._dialog_message: str | None = None

    def _require_driver(self) -> WebDriver:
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

    @classmethod
    def _platform_capability(cls, caps: dict[str, Any]) -> Any:
        return caps.get(cls.CAP_PLATFORM_NAME) or caps.get(cls.CAP_APPIUM_PLATFORM_NAME)

    @classmethod
    def _platform_capability_any_case(cls, caps: dict[str, Any]) -> Any:
        """``platformName`` as a session start reads it: the two standard keys first, then the key in any letter case."""
        platform = cls._platform_capability(caps)
        return platform or next((value for key, value in caps.items() if key.lower() == cls.KEY_PLATFORMNAME), platform)

    def _active_platform(self) -> str:
        """Normalized platformName from live or configured capabilities."""
        return normalize_platform(self._platform_capability_any_case(self._session_capabilities()))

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
        if capability == "wait_for_response":
            return self._android_network_enabled()
        method = getattr(type(self), capability)
        platform, allowed = self._active_platform(), getattr(method, "_supported_platforms", None)
        if allowed and platform and platform not in allowed:
            return self.is_web_ui() and getattr(method, "_runs_on_tv", False)
        return super().supports(capability)

    def can_native_screenshot(self) -> bool:
        profile = get_profile(self._active_platform())
        return profile is None or profile.native_screenshot

    def background(self) -> dict[str, Any] | None:
        """What the desktop driver gives a session whose app stays behind other windows; None for any other session."""
        told = self._session_capabilities().get(_XA11Y_BACKGROUND)
        return told if isinstance(told, dict) else None

    def screenshots_off(self) -> str | None:
        """Why this session gives no screenshot; None when it gives one."""
        told = self.background()
        if told is None or told.get("screenshots") is not False:
            return None
        return f"The driver gives no screenshot of an app that stays behind other windows: {told.get('reason') or 'it gave no reason'}"

    def session_notes(self) -> list[str]:
        if self.background() is None:
            return []
        off = self.screenshots_off()
        vision = f"{off}. Text and image search on a screenshot do not run." if off else "Screenshots show only the app."
        return [f"The app stays behind other windows (background: true); the pointer and the app in front are not used. {vision}"]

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
        """Quit and clear current driver if present, with the network Set Network changed put back first."""
        if self._network is not None:
            self._network = AppiumNetwork()
        if self.driver is None:
            return
        old_session_id = self.driver.session_id
        internal_logger.info(f"Cleaning up old driver with session_id: {old_session_id}")
        self._restore_network(self.driver)
        try:
            internal_logger.info("Cleaning up existing driver before starting new session")
            if self._failure_recording is not None:
                self._failure_recording.stop()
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
        if app_package:
            platform = self._platform_capability(caps)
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
            capture_responses=self._capture_responses,
        )
        try:
            self.driver = webdriver.Remote(
                command_executor, options=options, client_config=client_config
            )  # type: ignore
            if self.driver is None:
                raise OpticsError(Code.E0102, message="Failed to create Appium WebDriver instance")
            self._session_server_url = self.appium_server_url
            self._held_session = True
            self._attached = False
            self.driver.error_handler = _HttpStatusErrorHandler()
            new_session_id = self.driver.session_id
            internal_logger.info(f"NEW Appium session created with session_id: {new_session_id}")
            for note in self.session_notes():
                execution_logger.info(note)
            opened = test_context.driver_session_opened.get()
            if opened is not None:
                opened(new_session_id)
            self.ui_helper = UIHelper(self)
            if self._active_platform() == ANDROID and _starts_in_web(options.to_capabilities()):
                # Web lookups enter the web per call, so a browser or autoWebview session goes back to native.
                self.driver.switch_to.context(self.NATIVE_CONTEXT)
            if self._failure_recording is not None and self._active_platform() == ANDROID:
                self._failure_recording.start(self.driver)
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
        """Start (or attach to) an Appium session and return its session ID."""
        self._cleanup_existing_driver()
        # A new session starts a new log: Launch App after Close And Terminate App reuses this driver.
        self._logs = SessionLog()
        self._app_logcat = {}
        all_caps = self.capabilities.copy() if self.capabilities else {}
        all_caps.pop("capture_responses", None)
        if self._capture_responses and self._is_android(all_caps) and can_keep_chromedriver(all_caps):
            enable_performance_log(all_caps)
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
        return normalize_platform(self._platform_capability_any_case(caps)) == ANDROID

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
            raise_if_session_dead(e)
            internal_logger.debug(f"No system alert on screen: {e}")
            return None

    @supported_on(IOS)
    def answer_alert(self, button: str) -> None:
        """Press ``button`` (by its label) on the system alert on screen, such as a permission prompt."""
        try:
            self._require_driver().execute_script("mobile: alert", {"action": "accept", "buttonLabel": button})
        except Exception as e:
            raise_if_session_dead(e)
            raise OpticsError(
                Code.E0401, message=f"Could not press '{button}' on the system alert: {plain(e)}", cause=e
            ) from e

    def get_session_id(self) -> Optional[str]:
        try:
            return self.driver.session_id if self.driver else None
        except Exception:
            return None

    def get_driver_session_id(self) -> Optional[str]:
        return self.get_session_id()

    def update_appium_settings(self, settings: Dict[str, Any]) -> None:
        """Change Appium settings of the running session, such as ``autoClickAlertSelector`` on iOS."""
        self._require_driver().update_settings(settings)

    @staticmethod
    def is_dead_session_error(exc: BaseException) -> bool:
        # A phone that drops off USB kills the UiAutomator2 server; Appium keeps the session, but no command can reach the phone.
        return (
            isinstance(exc, InvalidSessionIdException)
            or is_webdriver_server_unreachable(exc)
            or (isinstance(exc, WebDriverException) and UIA2_SERVER_GONE in (exc.msg or ""))
        )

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
        """Normalize args - unwrap lists containing a single dict (common from JSON parsing)."""
        normalized_args = []
        for arg in args:
            if isinstance(arg, list) and len(arg) == 1 and isinstance(arg[0], dict):
                normalized_args.append(arg[0])
            else:
                normalized_args.append(arg)
        return normalized_args

    def _execute_script_with_args(self, driver: WebDriver, script: str, normalized_args: list) -> Any:
        if len(normalized_args) == 0:
            return driver.execute_script(script)
        if len(normalized_args) == 1:
            return driver.execute_script(script, normalized_args[0])
        return driver.execute_script(script, list(normalized_args))

    def _handle_script_execution_error(self, script: str, e: Exception) -> None:
        """Raise ``OpticsError`` (E0401) for unsupported ``mobile:`` commands."""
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

    @network_action
    def execute_script(self, script: str, *args, event_name: Optional[str] = None) -> Any:
        driver = self._require_driver()

        if event_name:
            self.event_sdk.capture_event(event_name)

        normalized_args = self._normalize_args(args)

        try:
            result = self._execute_script_with_args(driver, script, normalized_args)
            internal_logger.debug(f"Executed script: {script[:100]}...")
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
        try:
            resp = driver.execute(MobileCommand.GET_SESSION, None)
            value = resp.get(self.RESPONSE_VALUE, {}) if isinstance(resp, dict) else {}
            capabilities = value.get(self.RESPONSE_CAPABILITIES, value)
            if not isinstance(capabilities, dict):
                return
            live = {name.removeprefix("appium:") for name in capabilities} | {self.CAP_SESSION_DEVICE_UDID}
            configured = {k: v for k, v in (self.capabilities or {}).items() if k.removeprefix("appium:") not in live}
            capabilities = {**configured, **capabilities}
            if hasattr(driver, "caps"):
                driver.caps = capabilities
            if hasattr(driver, "capabilities"):
                driver.capabilities = capabilities
        except Exception as e:
            internal_logger.debug(f"Could not retrieve capabilities from existing session: {e}")

    def attach_to_session(self, session_id: str, executor_url: Optional[str] = None, event_name: Optional[str] = None) -> WebDriver:
        """Attach to an existing Appium session, defaulting ``executor_url`` to ``self.appium_server_url``; raises ``OpticsError`` if attaching fails."""
        if not session_id:
            raise OpticsError(Code.E0104, message="A non-empty session_id is required to attach.")

        self._cleanup_existing_driver()
        executor = executor_url or self.appium_server_url
        if not executor:
            raise OpticsError(Code.E0104, message="Appium server URL is not configured.")
        addresses = refuse_private_driver_url(self._session_config(), self.NAME, executor)

        command_executor, client_config = _command_executor_and_config(
            executor,
            self.CONNECTION_TIMEOUT,
            remote=self._is_remote_caller(),
            addresses=addresses,
            capture_responses=self._capture_responses,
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
            self._session_server_url = executor
            self._held_session = True
            self._attached = True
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
        platform = self._platform_capability_any_case(all_caps)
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
        self._held_session = False
        self._attached = False
        if self._network is not None:
            self._network = AppiumNetwork()
        if self.driver:

            current_session_id = self.driver.session_id
            internal_logger.debug(
                f"Terminating Appium session with session_id: {current_session_id}"
            )
            if event_name:
                self.event_sdk.capture_event(event_name)
            try:
                self._restore_network(self.driver)
                if self._failure_recording is not None:
                    self._failure_recording.stop()
                self.driver.quit()
            except Exception as e:
                internal_logger.warning(f"Failed to end Appium session {current_session_id}: {e}")
            finally:
                self.driver = None

    @supported_on(*MOBILE, TIZEN, WEBOS)
    def get_app_version(self, app_package: Optional[str] = None) -> str:
        platform_lower = normalize_platform(self._platform_capability(self.capabilities))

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
        return (
            self.capabilities.get(self.CAP_APPIUM_UDID)
            or self.capabilities.get(self.CAP_UDID)
            or None
        )

    def _get_ios_device_udid(self) -> Optional[str]:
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

    def _ideviceinstaller(self, *arguments: str) -> str:
        device_udid = self._get_ios_device_udid()
        cmd = ["ideviceinstaller", *(["-u", device_udid] if device_udid else []), *arguments]
        try:
            internal_logger.info(f"Executing ideviceinstaller command: {' '.join(cmd)}")
            return subprocess.check_output(cmd, stderr=subprocess.STDOUT, text=True)  # nosec - argument list, no shell; udid sourced from session caps
        except FileNotFoundError as e:
            raise OpticsError(
                Code.E0401,
                message="ideviceinstaller not found on PATH. Please install it via 'brew install ideviceinstaller'.",
                cause=e,
            ) from e
        except Exception as e:
            output = _summarize_command_output(getattr(e, "output", ""))
            raise OpticsError(
                Code.E0401, message=f"ideviceinstaller command failed: {plain(e)} Output:\n{output}", cause=e
            ) from e

    def _ios_app_listing(self, bundle_id: str) -> str:
        # ideviceinstaller 1.2.0 replaced -l with the list command; each refuses the other's form as a usage error.
        try:
            return self._ideviceinstaller(
                "list", "--all", "-b", bundle_id, "-a", "CFBundleIdentifier", "-a", "CFBundleShortVersionString"
            )
        except OpticsError as refused:
            if getattr(refused.__cause__, "returncode", None) != _IDEVICEINSTALLER_USAGE_ERROR:
                raise
        return self._ideviceinstaller("-l")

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

        output = self._ios_app_listing(bundle_id.strip())

        for line in output.splitlines():
            stripped = line.strip()
            if not stripped or ', ' not in stripped:
                continue
            # Format: bundleId, "CFBundleShortVersionString"; from -l: bundleId, "CFBundleVersion", "CFBundleDisplayName"
            parts = [p.strip() for p in stripped.split(', ', 2)]
            if len(parts) >= 2 and parts[0].strip() == bundle_id.strip():
                version = parts[1].strip('"').strip()
                if not version:
                    break
                internal_logger.info(f"iOS app version for {bundle_id}: {version}")
                return version

        raise OpticsError(
            Code.E0401,
            message=(
                f"Could not find a version for '{bundle_id}' in ideviceinstaller output.\n"
                f"Output:\n{_summarize_command_output(output)}"
            ),
        )

    def initialise_setup(self) -> None:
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
                with restarting(self._held_session):
                    session_id = self.start_session(event_name=event_name)
            self._arm_network_capture()
            self._open_deeplink(self._require_driver(), app_identifier)
            return session_id
        self._arm_network_capture()
        if not alive:
            with restarting(self._held_session):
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
        """True once on the session ``connect`` started, so this launch owns session-start event capture."""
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

    @network_action
    def launch_other_app(
            self,
            app_name: str,
            event_name: Optional[str] = None,
    ) -> None:
        # This step is the one that starts a session in a project that does not connect first.
        self._launch_starts_app = False
        # If no driver, start session but avoid double-counting the event
        if self.driver is None:
            self.start_session(event_name=event_name)
            capture_event_here = False
        else:
            capture_event_here = True

        driver = self._require_driver()

        if event_name and capture_event_here:
            self.event_sdk.capture_event(event_name)

        try:
            if self._is_deeplink(app_name):
                self._open_deeplink(driver, app_name)
                return

            self._activate_app(driver, app_name)
            internal_logger.debug(f"Activated app: {app_name}")

        except OpticsError:
            raise
        except Exception as exc:
            raise OpticsError(Code.E0401, message=f"Could not open {app_name}", cause=exc, hint=_APP_HINT) from exc

    def get_driver(self) -> Optional[WebDriver]:
        return self.driver

    @supported_on(*POINTER)
    @network_action
    def tap_at_coordinates(self, x: int, y: int, event_name: Optional[str] = None) -> None:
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
    @network_action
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
        self._require_driver()
        x_coor, y_coor, swipe_length = int(x_coor), int(y_coor), int(swipe_length)
        if not (unit := _swipe_unit(direction)):
            return
        end = (x_coor + unit[0] * swipe_length, y_coor + unit[1] * swipe_length)
        platform = self._platform_capability(self.capabilities)
        # Standard driver.swipe() is flaky on iOS, so pause before moving for consistent results.
        hold_s, move_ms = (0.4, 250) if str(platform).lower() == self.PLATFORM_IOS else (None, 1000)
        self._run_touch_swipe((x_coor, y_coor), end, hold_s=hold_s, move_ms=move_ms, event_name=event_name)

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
        width, height = area["width"], area["height"]
        start_x = area["x"] + int(width * x_percentage / 100)
        start_y = area["y"] + int(height * y_percentage / 100)
        if not (unit := _swipe_unit(direction)):
            return
        axis = abs(unit[0]) * width + abs(unit[1]) * height
        self.swipe(start_x, start_y, direction, int(axis * swipe_length_percentage / 100), event_name=event_name)

    @supported_on(*POINTER)
    @network_action
    def swipe_element(
        self,
        element: Any,
        direction: str,
        swipe_length: int,
        event_name: Optional[str] = None
    ) -> None:
        direction = str(direction).lower()
        if not self._is_desktop():
            return self._swipe_element_by_touch(element, direction, swipe_length, event_name)
        part = self._visible_part(element)
        x, y = part["x"] + part["width"] // 2, part["y"] + part["height"] // 2
        return self._swipe_as_wheel(x, y, direction, int(swipe_length), event_name)

    def _swipe_element_by_touch(
        self, element: Any, direction: str, swipe_length: int, event_name: Optional[str]
    ) -> None:
        self._require_driver()
        location, swipe_length, size = element.location, int(swipe_length), element.size
        if not (unit := _swipe_unit(direction)):
            return
        ux, uy = unit
        start = (location["x"] + abs(uy) * (size["width"] // 2), location["y"] + abs(ux) * (size["height"] // 2))
        end = (start[0] + ux * swipe_length, start[1] + uy * swipe_length)
        self._run_touch_swipe(start, end, hold_s=0.2, release_s=0.2, event_name=event_name)

    @supported_on(*POINTER)
    @network_action
    def scroll(self, direction: str, duration: int = 1000, event_name: Optional[str] = None) -> None:
        driver = self._require_driver()
        fractions = utils.SCROLL_FRACTIONS.get(direction)
        if fractions is None:
            internal_logger.error(f"Scroll direction '{direction}' not supported.")
            return
        if self._is_desktop():
            return self._wheel_scroll(driver, direction, event_name)
        win = driver.get_window_size()
        sx, sy, ex, ey = (int(f * s) for f, s in zip(fractions, (win["width"], win["height"], win["width"], win["height"])))
        self._run_touch_swipe((sx, sy), (ex, ey), move_ms=duration, event_name=event_name)

    @_on_tv
    @supported_on(*POINTER)
    @network_action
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
    @network_action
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
        dx, dy = _DIRECTIONS[direction]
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
        # A swipe drags content with the finger, so on a desktop the wheel turns the other way from the swipe.
        if not (unit := _swipe_unit(direction)):
            return
        _wheel(self._require_driver(), x, y, -unit[0] * length, -unit[1] * length)
        if event_name:
            self.event_sdk.capture_event(event_name)

    def _enter_text_ios(self, driver: WebDriver, text: str | SpecialKey) -> None:
        """Type into the focused element on iOS; raises if nothing is focused because ``mobile: keys`` otherwise silently returns 200."""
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
    @network_action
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
    @network_action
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

    @network_action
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
        if not buffer:
            return
        driver.execute_script(self.MOBILE_TYPE_COMMAND, {"text": "".join(buffer)})
        buffer.clear()

    def _press_keycode_or_type_char(self, driver: WebDriver, ch: str, keycode: int) -> None:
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
    @network_action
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
            "\n": 66,
        }

        return mapping.get(char.lower())

    @supported_on(*MOBILE)
    @network_action
    def go_back(self, event_name: Optional[str] = None) -> None:
        """Navigate back; on iOS verifies a nav-bar button exists because XCUITest silently logs when none does."""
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
    @network_action
    def rotate(self, orientation: str, event_name: Optional[str] = None) -> None:
        driver = self._require_driver()
        if event_name:
            self.event_sdk.capture_event(event_name)
        driver.orientation = orientation

    @supported_on(*MOBILE)
    @network_action
    def background_app(self, seconds: float, event_name: Optional[str] = None) -> None:
        driver = self._require_driver()
        if event_name:
            self.event_sdk.capture_event(event_name)
        driver.background_app(seconds)

    @supported_on(ANDROID)
    @network_action
    def set_network(self, state: str, event_name: Optional[str] = None) -> None:
        """Offline turns Wi-Fi and mobile data off. Online turns airplane mode off and turns back on the radios that
        were on before the first change, or both when neither was. A device that adb reaches over Wi-Fi loses the
        session when Wi-Fi goes off, so drive it over USB."""
        driver = self._require_driver()
        device = self._network_owner(driver)
        before = self._network_before.get(device)
        try:
            if before is None:
                before = self._read_connectivity(driver)
            if event_name:
                self.event_sdk.capture_event(event_name)
            driver.execute_script("mobile: setConnectivity", self._connectivity_for(state, before))
        except WebDriverException as e:
            if before and self.is_dead_session_error(e):
                self._network_before.setdefault(device, before)
            raise_if_session_dead(e)
            raise OpticsError(Code.E0401, message=f"Could not set the network {state}: {plain(e)}", cause=e) from e
        if before:
            self._network_before.setdefault(device, before)

    @staticmethod
    def _read_connectivity(driver: WebDriver) -> dict[str, bool]:
        raw = driver.execute_script("mobile: getConnectivity", {})
        if not isinstance(raw, dict):
            return {}
        return {name: bool(on) for name, on in raw.items() if name in _CONNECTIVITY}

    @staticmethod
    def _connectivity_for(state: str, before: dict[str, bool]) -> dict[str, bool]:
        if state == "offline":
            return {"wifi": False, "data": False}
        wifi, data = before.get("wifi", False), before.get("data", False)
        if not (wifi or data):
            wifi = data = True
        return {"airplaneMode": False, "wifi": wifi, "data": data}

    def _restore_network(self, driver: WebDriver) -> None:
        """Put Wi-Fi, mobile data and airplane mode back as they were before Set Network first changed them.

        A restore that fails, as on a session that died, keeps the saved state on this driver instance, so a later
        session on the same driver reporting the same device at the same server puts it back; a session on another
        device or server, or one that reported no ``deviceUDID``, leaves it alone."""
        device = self._network_owner(driver)
        before = self._network_before.get(device)
        if not before:
            return
        try:
            driver.execute_script("mobile: setConnectivity", before)
        except Exception as e:  # the session must still quit
            internal_logger.warning(f"Could not restore the device's network to {before}: {plain(e)}")
            return
        del self._network_before[device]

    @supported_on(*MOBILE)
    def get_clipboard_text(self) -> str:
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

    @_on_tv
    @supported_on(*POINTER)
    @network_action
    def press_element(self, element: Any, repeat: int, event_name: Optional[str] = None) -> None:
        timestamp = None
        for done in range(repeat):
            try:
                timestamp = self.event_sdk.get_current_time_for_events()
                with nth_press(done, repeat):
                    self._press_target(element).click()
            except PartlyActed:
                raise
            except Exception as e:
                raise_if_session_dead(e)
                raise OpticsError(Code.E0401, message=f"Error occurred while clicking on element: {plain(e)}", cause=e) from e
        if event_name and timestamp is not None:
            self.event_sdk.capture_event_with_time_input(event_name, timestamp)
            internal_logger.debug("Clicked on element: %s at %s", element, timestamp)

    @supported_on(*POINTER)
    def press_coordinates(self, coor_x: int, coor_y: int, event_name: Optional[str] = None) -> None:
        coor_x, coor_y = int(coor_x), int(coor_y)
        internal_logger.debug(f"Pressing at coordinates: ({coor_x}, {coor_y})")
        self.tap_at_coordinates(coor_x, coor_y, event_name=event_name)
        self._await_chrome_dialog()

    @supported_on(*POINTER)
    @network_action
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
    @network_action
    def long_press(self, target: Any, seconds: float, event_name: Optional[str] = None) -> None:
        x, y = self._gesture_point(target)
        actions = self._pointer_sequence(self._pointer_actions(), (x, y), hold_s=seconds)
        internal_logger.debug(f"Long pressing at ({x}, {y}) for {seconds}s")
        self._perform_gesture(actions, "long press", event_name)

    @supported_on(*POINTER)
    @network_action
    def drag(self, source: Any, target: Any, event_name: Optional[str] = None) -> None:
        (x, y), (to_x, to_y) = self._gesture_point(source), self._gesture_point(target)
        hold_s = 0 if self._is_desktop() else _TOUCH_DRAG_HOLD_S
        actions = self._pointer_sequence(
            self._pointer_actions(), (x, y), (to_x, to_y), hold_s=hold_s, move_ms=_DRAG_MOVE_MS, release_s=_DROP_PAUSE_S,
        )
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

    @staticmethod
    def _pointer_sequence(
        actions: ActionBuilder, start: tuple[int, int], end: tuple[int, int] | None = None, *,
        hold_s: float | None = None, move_ms: int = 250, release_s: float | None = None,
    ) -> ActionBuilder:
        """Add a press, an optional hold, move and pause, and a release to the pointer of ``actions``."""
        pointer = actions.pointer_action
        pointer.move_to_location(int(start[0]), int(start[1])).pointer_down()
        if hold_s is not None:
            pointer.pause(hold_s)
        if end is not None:
            pointer.source.create_pointer_move(duration=move_ms, x=int(end[0]), y=int(end[1]), origin="viewport")
        if release_s is not None:
            pointer.pause(release_s)
        pointer.pointer_up()
        return actions

    def _run_touch_swipe(
        self, start: tuple[int, int], end: tuple[int, int], *,
        hold_s: float | None = None, move_ms: int = 250, release_s: float | None = None, event_name: Optional[str] = None,
    ) -> None:
        timestamp = self.event_sdk.get_current_time_for_events()
        try:
            internal_logger.debug(f"Swiping from {start} to {end}")
            touch = ActionBuilder(self._require_driver(), mouse=PointerInput(interaction.POINTER_TOUCH, "touch"))
            self._pointer_sequence(touch, start, end, hold_s=hold_s, move_ms=move_ms if move_ms > 0 else 250, release_s=release_s).perform()
            if event_name:
                self.event_sdk.capture_event_with_time_input(event_name, timestamp)
        except Exception as e:
            raise_if_session_dead(e)
            internal_logger.debug(f"Failed swipe from {start} to {end}: {e}")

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

    def _is_deeplink(self, value: str) -> bool:
        return isinstance(value, str) and "://" in value

    def _android_network_enabled(self) -> bool:
        return (
            self._capture_responses and self._active_platform() == ANDROID
            and can_keep_chromedriver(self._session_capabilities())
        )

    def _arm_network_capture(self) -> None:
        network = self._network
        if network is None or self.driver is None:
            return
        network.action_started()
        if not self._android_network_enabled():
            return
        try:
            with self.web_context(deadline=time.monotonic() + _CAPTURE_PREPARE_S) as driver:
                network.arm(driver)
        except (OpticsError, WebDriverException, *TRANSPORT_TIMEOUTS) as error:
            raise_if_session_dead(error)
            # A native screen or unsupported log transport must leave the action usable.
            network.action_started()

    def _raise_unsupported_capture(self, cause: Exception) -> NoReturn:
        if self._is_remote_caller():
            raise OpticsError(Code.E0105, message=UNSUPPORTED_CAPTURE) from None
        raise OpticsError(Code.E0105, message=UNSUPPORTED_CAPTURE, cause=cause) from cause

    def _require_android_network(self) -> AppiumNetwork:
        if self._active_platform() != ANDROID:
            raise OpticsError(Code.E0105, message=UNSUPPORTED_CAPTURE)
        if not self._capture_responses:
            raise OpticsError(Code.E0105, message=f"{UNSUPPORTED_CAPTURE} Set capture_responses: true in Appium capabilities.")
        network = self._network
        if network is None or not can_keep_chromedriver(self._session_capabilities()):
            raise OpticsError(
                Code.E0105,
                message=f"{UNSUPPORTED_CAPTURE} Leave recreateChromeDriverSessions at its default of false.",
            )
        return network

    def wait_for_response(
        self, url: str, method: str | None, status: int | None, timeout_s: float,
    ) -> dict[str, Any]:
        network = self._require_android_network()
        self._require_driver()
        # Even a zero-second wait needs one command exchange to read the browser's buffer.
        deadline = time.monotonic() + (timeout_s or _CAPTURE_RESTORE_S)
        try:
            with self.web_context(deadline=deadline) as driver:
                return network.wait(driver, url, method, status, timeout_s, deadline)
        except OpticsError as error:
            if error.code != Code.E0201:
                raise
            self._raise_unsupported_capture(error)
        except TRANSPORT_TIMEOUTS as error:
            raise_if_session_dead(error)
            raise OpticsError(Code.E0401, message="Appium did not read the browser response within the timeout") from None
        except WebDriverException as error:
            raise_if_session_dead(error)
            self._raise_unsupported_capture(error)

    @supported_on(*MOBILE)
    @contextmanager
    def web_context(
        self, queries: Sequence[tuple[str, str]] = (), *, deadline: float | None = None,
    ) -> Iterator[WebDriver]:
        """Run in the foreground app's front web page, then return to the native context."""
        driver = self._require_driver()
        try:
            with command_deadline(deadline):
                if self._is_ios():
                    self._enter_ios_web_context(driver, queries)
                else:
                    self._enter_android_web_context(driver)
                yield driver
        finally:
            restore_by = time.monotonic() + _CAPTURE_RESTORE_S if deadline is not None else None
            try:
                with command_deadline(restore_by):
                    driver.switch_to.context(self.NATIVE_CONTEXT)
            except (WebDriverException, *TRANSPORT_TIMEOUTS) as e:
                raise_if_session_dead(e)
                raise OpticsError(
                    Code.E0106,
                    message="The session could not return to the native context after reading the web page; "
                            "start a new session.",
                    cause=e,
                ) from e

    @supported_on(ANDROID)
    def handle_dialogs(self, accept: bool, text: Optional[str] = None) -> None:
        """Answer the alert, confirm and prompt dialogs of a page in Chrome as said, from the next look into a page."""
        self._dialog_answer = (accept, text)

    @supported_on(ANDROID)
    def dialog_message(self) -> Optional[str]:
        """The message of the last page dialog; one still open in Chrome is answered first."""
        self._answer_chrome_dialog(self._require_driver())
        return self._dialog_message

    def _await_chrome_dialog(self) -> None:
        """After a tap on a Chrome page this session reads, wait for a dialog the tap opens and answer it."""
        driver = self._require_driver()
        chrome = self.ANDROID_BROWSER_PACKAGES["chrome"]
        if (driver.session_id, chrome) not in self._known_web_contexts or driver.current_package != chrome:
            return
        # Each lookup would first wait for the screen to idle (1 s by default), longer than the dialog takes to come.
        idle = driver.get_settings().get(_IDLE_SETTING)
        driver.update_settings({_IDLE_SETTING: 0})
        try:
            deadline = time.monotonic() + _CHROME_DIALOG_SHOW_S
            while not self._answer_chrome_dialog(driver) and time.monotonic() < deadline:
                time.sleep(_CHROME_DIALOG_POLL_S)
        finally:
            if idle is not None:
                driver.update_settings({_IDLE_SETTING: idle})

    def _answer_chrome_dialog(self, driver: WebDriver) -> bool:
        """Answer the page dialog Chrome shows, as Handle Dialogs last said (dismiss until then), keep its message, and
        say whether there was one.
        A tab-modal dialog counts only with a message and no field but Chrome's prompt field, so a sign-in box or
        another dialog of Chrome's own is left alone."""
        dialogs = driver.find_elements(AppiumBy.ID, _CHROME_JS_DIALOG)
        if not dialogs:
            return False
        dialog = dialogs[0]
        message = "\n".join(e.text for e in dialog.find_elements(AppiumBy.ID, _CHROME_ID + "message_paragraph"))
        fields = dialog.find_elements(AppiumBy.CLASS_NAME, "android.widget.EditText")
        prompts = dialog.find_elements(AppiumBy.ID, _CHROME_ID + "js_modal_dialog_prompt")
        ok = dialog.find_elements(AppiumBy.ID, _CHROME_ID + "positive_button")
        if not message or not ok or len(fields) != len(prompts):
            return False
        accept, text = self._dialog_answer
        if accept and text is not None and prompts:
            prompts[0].clear()
            prompts[0].send_keys(text)
        # An alert has only OK, which is how it is dismissed.
        cancel = dialog.find_elements(AppiumBy.ID, _CHROME_ID + "negative_button")
        (ok[0] if accept or not cancel else cancel[0]).click()
        self._dialog_message = message
        internal_logger.info("[Appium] %s page dialog: %s", "Accepting" if accept else "Dismissing", message)
        return True

    def _enter_android_web_context(self, driver: WebDriver) -> None:
        self._answer_chrome_dialog(driver)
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
        targets = execute_cdp(driver, "Target.getTargets")["targetInfos"]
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
        platform = self._platform_capability(self.capabilities)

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
    def read_logs(self, since_last_call: bool = False, own_only: bool = False) -> list[LogRecord]:
        """Read Android logcat or iOS syslog/crashlog, buffering lines here because Appium returns only new lines per read."""
        driver = self._require_driver()
        platform = self._active_platform()
        if platform not in LOG_TYPES:
            raise OpticsError(Code.E0105, message="Get Logs needs a session whose platformName is Android or iOS.")
        self._logs.drain(lambda: self._device_logs(driver, platform, own_only))
        return self._logs.read(since_last_call)

    def _device_logs(self, driver: WebDriver, platform: str, own_only: bool) -> list[LogRecord]:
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
            records.extend(self._app_lines(kind, [appium_record(kind, entry) for entry in entries or ()], own_only))
        if len(refused) == len(LOG_TYPES[platform]):
            raise OpticsError(Code.E0105, message=(
                f"The Appium server keeps no device log for this session ({'; '.join(refused)}). "
                f"Remove {SKIP_CAPTURE[platform]} from the capabilities if it is set."
            ))
        for reason in refused:
            internal_logger.debug(f"[Get Logs] Skipped a log type the server could not read: {reason}")
        return records

    def _app_lines(self, kind: str, records: list[LogRecord], own_only: bool) -> list[LogRecord]:
        """Logcat cut to the lines of the app the session names; the whole device's when it names none."""
        app = self._own_app() if kind == "logcat" else None
        if not app:
            return records
        return self._app_logcat.setdefault(app, AppLogcat(app)).lines(records, own_only)

    def unscoped_logs(self) -> Optional[str]:
        platform = self._active_platform()
        if platform == self.PLATFORM_IOS:
            return "the iOS system and crash logs hold every app on the device"
        if platform == self.PLATFORM_ANDROID and not self._own_app():
            return "the session names no app (appium:appPackage), so logcat holds every app on the device"
        return None

    def start_run_artifacts(self, output_dir: str) -> Callable[[bool], list[Path]] | None:
        if not self._record_on_failure or self._active_platform() != ANDROID:
            return None
        recording = self._failure_recording = AndroidFailureRecording(output_dir)
        if self.driver is not None and not self._attached:
            recording.start(self.driver)

        def finish(failed: bool) -> list[Path]:
            try:
                return recording.finish(failed)
            finally:
                if self._failure_recording is recording:
                    self._failure_recording = None

        return finish

    def _network_owner(self, driver: WebDriver) -> tuple[str, str, str]:
        """The device at the session's Appium server. A session that reports no ``deviceUDID`` owns only what it saved
        itself: a configured udid does not prove which phone an attached session is on."""
        endpoint = server_address(self._session_server_url)
        serial = (driver.capabilities or {}).get(self.CAP_SESSION_DEVICE_UDID)
        return ("device", endpoint, str(serial)) if serial else ("session", endpoint, str(driver.session_id))
