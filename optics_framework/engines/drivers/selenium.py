import contextlib
from contextlib import suppress
from functools import wraps
import importlib
import ipaddress
import json
import re
import sys

from selenium import webdriver
from selenium.common.exceptions import (
    ElementClickInterceptedException,
    ElementNotInteractableException,
    InvalidSessionIdException,
    NoSuchElementException,
    NoSuchWindowException,
    TimeoutException,
    WebDriverException,
)
from selenium.webdriver.chrome.options import Options as ChromeOptions
from selenium.webdriver.chromium.options import ChromiumOptions
from selenium.webdriver.edge.options import Options as EdgeOptions
from selenium.webdriver.firefox.options import Options as FirefoxOptions
from selenium.webdriver.remote.command import Command
from selenium.webdriver.remote.file_detector import LocalFileDetector, UselessFileDetector
from selenium.webdriver.remote.remote_connection import RemoteConnection
try:
    from selenium.webdriver.remote.client_config import ClientConfig as _SeleniumClientConfig
except ImportError:  # selenium < 4.25 (pyproject.toml allows >=4.10.0)
    _SeleniumClientConfig = None  # type: ignore[assignment, misc]
from selenium.webdriver.common.actions.action_builder import ActionBuilder
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.common.virtual_authenticator import VirtualAuthenticatorOptions
from selenium.webdriver.support.ui import Select
from typing import Any, Dict, Optional
from urllib.parse import urlsplit
from optics_framework.common import test_context
from optics_framework.common.caller_policy import (
    refuse_local_resource,
    refuse_private_driver_url,
    refuse_private_navigation,
    refuse_private_websocket,
    remote_webdriver_connection,
)
from optics_framework.common.utils import TEXT_OR_VALUE_JS, SpecialKey, strip_sensitive_prefix
from optics_framework.common.driver_interface import DriverInterface, StepObservation, nth_press
from optics_framework.common.session_liveness import is_webdriver_server_unreachable, raise_if_session_dead
from optics_framework.common.session_logs import LogRecord, SessionLog, log_record
from optics_framework.common.logging_config import execution_logger, internal_logger, redact_secret_values
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.error import Code, NotActed, OpticsError, plain
from optics_framework.common.network_capture import network_action
from optics_framework.engines.drivers import mac_front
from optics_framework.engines.drivers.selenium_network import BidiNetworkSource, bidi_execute, has_bidi_network

# The pause at the end of a drag lets the target take the hover before the drop.
_DROP_PAUSE_S = 0.3
_UNKNOWN_BROWSER = "this browser"
_EDGE = "microsoftedge"
_BIDI_WAIT = {"normal": "complete", "eager": "interactive", "none": "none"}

_BROWSER_LEVELS = {"SEVERE": "error", "WARNING": "warning", "INFO": "info"}
_BROWSER_SOURCES = {"console-api": "console", "javascript": "pageerror"}
# chromedriver puts "<url> <line>:<column> " before a console message, then writes each argument as JSON, or as its
# description when it has no JSON value, joined by spaces. Only a message that is one whole string is unquoted: the
# arguments of another cannot be told apart, so it is kept as sent, and Get Logs masks a secret in it as JSON writes it.
_BROWSER_PREFIX = re.compile(r"^\S+ \d+:\d+ ")


def _console_text(message: str) -> str:
    try:
        unquoted = json.loads(message)
    except ValueError:
        return message
    return unquoted if isinstance(unquoted, str) else message


def _browser_record(entry: dict[str, Any]) -> LogRecord:
    message = _BROWSER_PREFIX.sub("", str(entry.get("message", "")), count=1)
    source = str(entry.get("source") or "browser")
    if source == "console-api":
        # An uncaught error's text is as the page wrote it, quotes and all.
        message = _console_text(message)
    at = entry.get("timestamp")
    return log_record(
        _BROWSER_SOURCES.get(source, source), _BROWSER_LEVELS.get(str(entry.get("level")), "debug"), message,
        at / 1000 if isinstance(at, (int, float)) else None,
    )


_CHROMIUM_CONNECTIONS = {
    "chrome": ("selenium.webdriver.chrome.remote_connection", "ChromeRemoteConnection", "goog", "chrome"),
    "edge": ("selenium.webdriver.edge.remote_connection", "EdgeRemoteConnection", "ms", "MicrosoftEdge"),
    "microsoftedge": ("selenium.webdriver.edge.remote_connection", "EdgeRemoteConnection", "ms", "MicrosoftEdge"),
}


def _remote_connection_spec(browser_name: str) -> tuple[type, dict[str, Any]]:
    """Browser-specific RemoteConnection subclass and extra kwargs so vendor commands (e.g. Chrome setPermissions) stay registered."""
    if browser_name in _CHROMIUM_CONNECTIONS:
        mod_name, cls_name, vendor_prefix, name = _CHROMIUM_CONNECTIONS[browser_name]
        try:
            module = importlib.import_module(mod_name)
            return getattr(module, cls_name), {}
        except ImportError:
            from selenium.webdriver.chromium.remote_connection import ChromiumRemoteConnection
            return ChromiumRemoteConnection, {"vendor_prefix": vendor_prefix, "browser_name": name}
    if browser_name == "firefox":
        with suppress(ImportError):
            from selenium.webdriver.firefox.remote_connection import FirefoxRemoteConnection
            return FirefoxRemoteConnection, {}
    return RemoteConnection, {}


def _remote_command_executor(browser_name: str, server_url: str, addresses: tuple[str, ...]) -> Any:
    conn_cls, extra = _remote_connection_spec(browser_name)
    kwargs: dict[str, Any] = {"remote_server_addr": server_url, **extra}
    if _SeleniumClientConfig is not None:
        kwargs["client_config"] = _SeleniumClientConfig(remote_server_addr=server_url)
    return remote_webdriver_connection(conn_cls, server_url, addresses, **kwargs)


def _shares_chrome(options: dict) -> bool:
    """Whether Chrome options attach to a browser, name a profile, or drop ChromeDriver's temporary ``--user-data-dir``."""
    flags = (str(flag) for name in ("args", "excludeSwitches") for flag in options.get(name) or ())
    profile = any(flag.strip().lstrip("-").partition("=")[0] in {"user-data-dir", "profile-directory"} for flag in flags)
    return profile or any(options.get(key) for key in ("debuggerAddress", "detach")) or any(key.startswith("android") for key in options)


def _acting(method):
    """A network action; in background mode the front then goes back if the action opened a window."""
    marked = network_action(method)

    @wraps(method)
    def acted(self, *args, **kwargs):
        try:
            return marked(self, *args, **kwargs)
        finally:
            self._front_back()

    return acted


def _is_loopback(url: str) -> bool:
    return _is_loopback_host(urlsplit(url).hostname or "")


def _is_loopback_host(host: str) -> bool:
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return host == "localhost"


class SeleniumDriver(DriverInterface):
    DEPENDENCY_TYPE = "driver_sources"
    NAME = "selenium"
    SETUP_NOT_INITIALIZED = "Selenium setup not initialized. Call start_session() first."
    DEFAULT_ELEMENT_TIMEOUT_MS = 10000
    _OPTICS_CAPABILITIES = frozenset({"background", "browserURL", "capture_responses", "element_timeout_ms"})
    # geckodriver cannot grant the clipboard permissions, so Firefox has no clipboard here.
    _CLIPBOARD_BROWSERS = frozenset({"chrome"})
    _CLIPBOARD_METHODS = frozenset({"get_clipboard_text", "set_clipboard_text"})
    _WEBAUTHN_BROWSERS = frozenset({"chrome", _EDGE, "firefox"})
    _BIDI_NETWORK_CAPABILITIES = frozenset({"wait_for_response", "mock_response", "clear_mocks"})
    # Chrome's real headless switches only; --headless-fake / --headless=false must not pass as headless.
    _HEADLESS_ARGS = frozenset({"--headless", "--headless=new", "--headless=old"})
    _CLIPBOARD_CLEAR_LOAD_S = 10
    _CLIPBOARD_JS = """const [write, text, done] = arguments;
    (async () => {
        if (!window.isSecureContext) return {error: "insecure"};
        try {
            if (write) { await navigator.clipboard.writeText(text); return {}; }
            return {text: await navigator.clipboard.readText()};
        } catch (e) { return {error: `${e.name}: ${e.message}`}; }
    })().then(done);"""

    @staticmethod
    def is_dead_session_error(exc: BaseException) -> bool:
        return isinstance(exc, InvalidSessionIdException) or is_webdriver_server_unreachable(exc)

    def __init__(self, config: Optional[Dict[str, Any]] = None, event_sdk: Optional[EventSDK] = None):
        self.driver: Optional[webdriver.Remote] = None
        if event_sdk is None:
            internal_logger.error("No EventSDK instance provided to Selenium driver.")
            raise ValueError("Selenium driver requires an EventSDK instance.")
        self.event_sdk: EventSDK = event_sdk
        if config is None:
            internal_logger.error(
                f"No configuration found for {self.DEPENDENCY_TYPE}: {self.NAME}"
            )
            raise ValueError("Selenium driver not enabled in config")

        self.selenium_server_url: str = config.get("url", "http://localhost:4444/wd/hub")
        self.capabilities = config.get("capabilities", {})
        if not self.capabilities:
            internal_logger.error("No capabilities found in config")
            raise ValueError("Selenium capabilities not found in config")

        self.browser_url: str = str(self.capabilities.get("browserURL", "about:blank"))
        self.element_timeout_s: float = int(self.capabilities.get("element_timeout_ms", self.DEFAULT_ELEMENT_TIMEOUT_MS)) / 1000
        # Off by default, as on Appium: capture costs every action a BiDi round trip.
        self.capture_responses = self.capabilities.get("capture_responses", False)
        if not isinstance(self.capture_responses, bool):
            raise OpticsError(Code.E0501, message="Selenium capability capture_responses must be a boolean")
        self.background = self.capabilities.get("background", False)
        if not isinstance(self.background, bool):
            raise OpticsError(Code.E0501, message="Selenium capability background must be a boolean")
        self._behind = False
        self._browser_pid: Optional[int] = None
        self._handles: set[str] = set()
        self._clipboard_origins: set[str] = set()
        self._clipboard_used = False
        self._clipboard_site: Optional[str] = None
        self._network_conditions = False
        self._virtual_authenticators: dict[str, str] = {}
        self.initialized = True
        self._logs = SessionLog()
        self._isolating_cases = False
        self._network_source = BidiNetworkSource()

    @property
    def _network(self) -> BidiNetworkSource:
        """What network_action tells an action has started."""
        return self._network_source

    def _session_config(self) -> Any:
        return getattr(getattr(self.event_sdk, "config_handler", None), "config", None)

    def _is_remote_caller(self) -> bool:
        return getattr(self._session_config(), "remote_caller", False) is True

    def _verify_remote_page(self) -> None:
        """Refuse any remote Selenium page that redirected to a disallowed local or private URL."""
        if not self._is_remote_caller() or self.driver is None:
            return
        try:
            current_url = self.driver.current_url
        except WebDriverException:
            return
        if not isinstance(current_url, str) or not current_url:
            return
        config = self._session_config()
        try:
            refuse_local_resource(config, current_url)
            refuse_private_navigation(config, current_url)
        except OpticsError:
            with suppress(WebDriverException):
                self.driver.get("about:blank")
            raise

    def start_session(
        self,
        *,
        browser_name: str | None = None,
        event_name: str | None = None,
    ) -> webdriver.Remote:
        if self.driver is not None:
            return self.driver
        # A new browser starts a new log: Launch App after Close And Terminate App reuses this driver.
        self._logs = SessionLog()

        all_caps = {key: value for key, value in self.capabilities.items() if key not in self._OPTICS_CAPABILITIES}
        browser_name_val = self._get_browser_name(all_caps, browser_name)
        if self._isolating_cases and browser_name_val != "chrome":
            raise OpticsError(Code.E0501, "Selenium case_isolation requires Chrome.")
        options = self._get_browser_options(browser_name_val)
        internal_logger.debug(f"Final capabilities being applied: {redact_secret_values(all_caps)}")

        self._set_options_capabilities(options, all_caps)
        front = self._start_background(browser_name_val, options)
        config = self._session_config()
        addresses = refuse_private_driver_url(config, self.NAME, self.selenium_server_url)
        command_executor: Any = self.selenium_server_url
        if self._is_remote_caller():
            command_executor = _remote_command_executor(browser_name_val, self.selenium_server_url, addresses)

        try:
            self.driver = webdriver.Remote(
                command_executor=command_executor,
                options=options
            )
            opened = test_context.driver_session_opened.get()
            if opened is not None:
                opened(self.driver.session_id)
            if event_name:
                internal_logger.debug(
                    f"Starting Selenium session with event: {event_name}")
                self.event_sdk.capture_event(event_name)
            internal_logger.debug(
                f"Started Selenium session at {self.selenium_server_url} with browser: {browser_name_val}")
        except OpticsError:
            raise
        except Exception as e:
            internal_logger.error(f"Failed to start Selenium session: {e}")
            if self._is_remote_caller():
                raise OpticsError(
                    Code.E0102, message="Selenium could not start a session; check the server logs for details."
                ) from None
            raise
        # Not at the first wait: the response that a press causes comes before the wait that claims it.
        if self.capture_responses:
            self._network_source.attach(self.driver, lambda url: refuse_private_websocket(config, self.NAME, url))
        self._started_behind(front)
        return self.driver

    def _start_background(self, browser: str, options: Any) -> Optional[int]:
        """Set up background mode, and return the front app to give the front back to; a headless browser needs none."""
        self._behind = False
        self._browser_pid = None
        if not (self.background and self.uses_host_clipboard()):
            return None
        if browser != "chrome":
            raise OpticsError(Code.E0501, "Selenium background: true is for Chrome")
        here = _is_loopback(self.selenium_server_url)
        if here and sys.platform != "darwin":
            raise OpticsError(Code.E0501, "Selenium background: true keeps a Chrome on this computer behind on macOS only")
        for flag in mac_front.DRAW_COVERED:
            options.add_argument(flag)
        # Selenium picks the connection that has ChromeDriver's CDP command by this exact name, and the screenshot needs it.
        options.set_capability("browserName", "chrome")
        self._behind = True
        return mac_front.front_pid() if here else None

    def _started_behind(self, front: Optional[int]) -> None:
        """Learn the browser's process from its DevTools port, then give the front back if its start took it."""
        if not self._behind:
            return
        self._handles = set(self.driver.window_handles)
        address = (self.driver.capabilities.get(ChromeOptions.KEY) or {}).get("debuggerAddress", "")
        host, _, port = address.rpartition(":")
        if front is not None and port.isdigit() and _is_loopback_host(host):
            self._browser_pid = mac_front.listener_pid(int(port))
        if front != self._browser_pid:
            mac_front.give_front_back(self._browser_pid, mac_front.START_WATCH_S, front, owner=self)
        for note in self.session_notes():
            execution_logger.info(note)

    def _front_back(self, switched: bool = False) -> None:
        """In background mode, give the front back after a window switch or when a window opened."""
        if self._browser_pid is None or self.driver is None:
            return
        # The action must still raise its own error; a lost connection raises urllib3's errors too.
        with suppress(Exception):
            handles = set(self.driver.window_handles)
            opened, self._handles = bool(handles - self._handles), handles
            if opened or switched:
                mac_front.give_front_back(self._browser_pid, mac_front.WINDOW_WATCH_S, owner=self)

    def screenshot_base64(self) -> str:
        """The page as a base64 PNG; in background mode through CDP, because WebDriver's screenshot raises the window."""
        driver = self.require_webdriver()
        if not self._behind:
            return driver.get_screenshot_as_base64()
        return driver.execute("executeCdpCommand", {"cmd": "Page.captureScreenshot", "params": {"format": "png"}})["value"]["data"]

    def session_notes(self) -> list[str]:
        if not self._behind or self.driver is None:
            return []
        return [mac_front.background_note(self._browser_pid is not None, "Optics keeps it there while it acts", "an action")]

    def _get_browser_name(self, all_caps: dict, browser_name: str | None) -> str:
        if browser_name:
            all_caps["browserName"] = browser_name
        browser_name_val = all_caps.get("browserName")
        if not browser_name_val:
            raise ValueError("'browserName' capability is required.")
        return browser_name_val.lower()

    def _get_browser_options(self, browser_name_val: str):
        if browser_name_val in ("chrome", "microsoftedge"):
            options = ChromeOptions() if browser_name_val == "chrome" else EdgeOptions()
            options.add_argument("--disable-blink-features=AutomationControlled")
            options.add_experimental_option("excludeSwitches", ["enable-automation"])
        elif browser_name_val == "firefox":
            options = FirefoxOptions()
        else:
            raise ValueError(f"Unsupported browser: {browser_name_val}")
        # Wait For Response reads the session's responses over WebDriver BiDi.
        if self.capture_responses and has_bidi_network():
            options.enable_bidi = True
        return options

    def _set_options_capabilities(self, options: Any, final_caps: dict):
        for key, value in final_caps.items():
            if isinstance(options, ChromiumOptions) and key == options.KEY:
                self._add_chrome_options(options, value)
            else:
                options.set_capability(key, value)

    @staticmethod
    def _add_chrome_options(options: ChromiumOptions, chrome_options: dict):
        # to_capabilities() rebuilds goog:chromeOptions from the options object, so a capability set directly is dropped.
        for arg in chrome_options.get("args", []):
            options.add_argument(arg)
        for name, value in chrome_options.items():
            if name == "excludeSwitches":
                value = list(dict.fromkeys([*options.experimental_options.get(name, []), *value]))
            if name != "args":
                options.add_experimental_option(name, value)

    def supports(self, capability: str) -> bool:
        if capability == "read_logs":
            # The running session's browser, which start_session(browser_name=...) may have changed from the configured one.
            capabilities = self.capabilities if self.driver is None else self.driver.capabilities
            return str(capabilities.get("browserName", "")).lower() == "chrome"
        if capability in self._CLIPBOARD_METHODS and self._browser_name() not in self._CLIPBOARD_BROWSERS:
            return False
        if capability == "set_network" and self._browser_name() != "chrome":
            return False
        if capability == "use_virtual_authenticator":
            return self._browser_name() in self._WEBAUTHN_BROWSERS
        if capability in self._BIDI_NETWORK_CAPABILITIES:
            # Before a session starts, only an old Selenium is known to rule it out.
            return self.capture_responses and has_bidi_network() and (
                self.driver is None or self._network_source.unavailable is None)
        return super().supports(capability)

    def read_logs(self, since_last_call: bool = False, own_only: bool = False) -> list[LogRecord]:
        # Every line is the session's own unless it attached to a running Chrome, which unscoped_logs reports instead.
        driver = self.require_webdriver()
        try:
            self._logs.drain(lambda: [_browser_record(e) for e in driver.execute(Command.GET_LOG, {"type": "browser"})["value"]])
        except WebDriverException as e:
            raise_if_session_dead(e)
            raise OpticsError(Code.E0105, "Browser logs need Chrome through chromedriver; this WebDriver server has no log endpoint", cause=e) from e
        return self._logs.read(since_last_call)

    def require_webdriver(self) -> webdriver.Remote:
        if self.driver is None:
            raise RuntimeError(self.SETUP_NOT_INITIALIZED)
        self._verify_remote_page()
        return self.driver

    def connect(self) -> Optional[tuple[str, str]]:
        self.start_session()
        return None

    def validate_case_isolation(self) -> None:
        options = self.capabilities.get(ChromeOptions.KEY) or {}
        if self._browser_name() != "chrome" or not isinstance(options, dict) or _shares_chrome(options):
            raise OpticsError(
                Code.E0501,
                "Selenium case_isolation needs desktop Chrome that ChromeDriver starts with a temporary profile: "
                "remove profile flags, debuggerAddress, detach and android options.",
            )

    def start_isolated_case(self) -> None:
        self._isolating_cases = True
        if self.driver is not None:
            with suppress(InvalidSessionIdException):
                self._quit_session()
            self._clear_session_handles()
        self.start_session()

    def keep_alive(self) -> None:
        if self.driver is not None:
            self.driver.get_window_size()

    def observe_repeat_step(self) -> StepObservation | None:
        if self.driver is None:
            return None
        return StepObservation("selenium_html", self.driver.page_source)

    def terminate(self, event_name: str | None = None) -> None:
        if self.driver is not None:
            try:
                self._quit_session()
                internal_logger.debug("Selenium session ended")
                if event_name:
                    internal_logger.debug(
                        f"Ending Selenium session with event: {event_name}")
                    self.event_sdk.capture_event(event_name)
            except Exception as e:
                internal_logger.error(f"Failed to end Selenium session: {e}")
            finally:
                self._clear_session_handles()

    def _quit_session(self) -> None:
        # Capture stops before quit() closes the BiDi connection that its body reads use.
        self._network_source.detach()
        self._restore_network(self.driver)
        try:
            self._remove_virtual_authenticators(self.driver)
        except Exception as e:
            internal_logger.warning("Could not remove virtual authenticators: %s", e)
        if not self._clear_clipboard():
            internal_logger.warning("Selenium session ending; the clipboard may still hold what it set or read")
        self.driver.quit()

    def _remove_virtual_authenticators(self, driver: webdriver.Remote) -> None:
        if not self._virtual_authenticators:
            return
        current = self._current_handle()
        for handle, auth_id in self._virtual_authenticators.items():
            with suppress(Exception):
                driver.switch_to.window(handle)
                if auth_id:
                    driver._authenticator_id = auth_id
                driver.remove_virtual_authenticator()
        if current:
            with suppress(Exception):
                driver.switch_to.window(current)
        self._virtual_authenticators.clear()

    def _clear_session_handles(self) -> None:
        self._network_source.detach()
        mac_front.stop_giving_back(self)
        self.driver = None
        self._clipboard_origins.clear()
        self._clipboard_used = False
        self._clipboard_site = None
        self._network_conditions = False
        self._virtual_authenticators.clear()

    def _restore_network(self, driver: webdriver.Remote) -> None:
        """Bring Chrome back online before the session empties the clipboard, which may need to load a page.

        A failure is logged, so the clipboard is still emptied and the session still quits."""
        if not self._network_conditions:
            return
        try:
            self._delete_network_conditions(driver)
        except Exception as e:  # a lost connection raises urllib3's errors too
            internal_logger.warning("Could not bring the browser back online before ending the session: %s",
                                    getattr(e, "msg", None) or e)

    def force_terminate_app(self, app_name: str, event_name: Optional[str] = None) -> None:
        if self.driver is None:
            raise RuntimeError(self.SETUP_NOT_INITIALIZED)
        try:
            self.driver.close()
            internal_logger.debug(f"Forcefully terminated app: {app_name}")
            if event_name:
                self.event_sdk.capture_event(event_name)
        except Exception as e:
            internal_logger.error(f"Failed to force terminate app {app_name}: {e}")
            raise RuntimeError(f"Selenium failed to force terminate app: {e}")

    @_acting
    def launch_app(
        self,
        app_identifier: str | None = None,
        app_activity: str | None = None,
        event_name: str | None = None,
    ) -> None:
        # With no URL named, go back to the session's own page, as a new session opens it.
        url = app_identifier or self.browser_url
        config = getattr(getattr(self.event_sdk, "config_handler", None), "config", None)
        refuse_local_resource(config, url)
        refuse_private_navigation(config, url)
        if self.driver is None:
            self.start_session(browser_name=app_activity, event_name=event_name)
        try:
            self._open_url(self.driver, url)
            self._verify_remote_page()
            if event_name:
                internal_logger.debug(
                    f"Launching app at {url} with event: {event_name}")
                self.event_sdk.capture_event(event_name)
            internal_logger.debug(
                f"Launched web app at {url} with event: {event_name}")
        except OpticsError:
            raise
        except Exception as e:
            internal_logger.error(f"Failed to launch app at {url}: {e}")
            raise

    @_acting
    def launch_other_app(self, app_name: str, event_name):
        config = self._session_config()
        refuse_local_resource(config, app_name)
        refuse_private_navigation(config, app_name)
        try:
            if self.driver is None:
                raise RuntimeError(self.SETUP_NOT_INITIALIZED)
            self._open_url(self.driver, app_name)
            self._verify_remote_page()
            if event_name:
                internal_logger.debug(
                    f"Launching other app at {app_name} with event: {event_name}")
                self.event_sdk.capture_event(event_name)
            internal_logger.debug(f"Launched other app at {app_name} with event: {event_name}")
        except OpticsError:
            raise
        except Exception as e:
            internal_logger.error(f"Failed to launch other app at {app_name}: {e}")
            raise RuntimeError(f"Selenium failed to launch other app: {e}")

    def _open_url(self, driver: webdriver.Remote, url: str) -> None:
        # While BiDi mocks are active, classic driver.get blocks ChromeDriver's HTTP queue against intercept replies.
        if self._network_source.has_mocks() and self._network_source.unavailable is None:
            strategy = str(self.capabilities.get("pageLoadStrategy", "normal")).lower()
            driver.browsing_context.navigate(driver.current_window_handle, url, wait=_BIDI_WAIT.get(strategy, "complete"))
        else:
            driver.get(url)

    def window_titles(self) -> list[str]:
        return [title for _, title in self._titled_windows()]

    @_acting
    def switch_window(self, title: str) -> None:
        self.require_webdriver().switch_to.window(self._handle_titled(title))
        self._front_back(switched=True)

    @_acting
    def close_window(self, title: str | None = None) -> None:
        driver = self.require_webdriver()
        current = self._current_handle()
        closing = self._handle_titled(title) if title else current
        if closing is None:
            raise OpticsError(Code.E0201, "The window in use is already closed")
        driver.switch_to.window(closing)
        driver.close()
        if remaining := driver.window_handles:
            driver.switch_to.window(current if current in remaining else remaining[-1])
        self._front_back(switched=True)

    def _current_handle(self) -> str | None:
        try:
            return self.require_webdriver().current_window_handle
        except NoSuchWindowException:
            return None

    def _titled_windows(self) -> list[tuple[str, str]]:
        """Each window handle with its title, the one in use first; reading a title switches to its window and back."""
        driver = self.require_webdriver()
        current = self._current_handle()
        titled = []
        try:
            for handle in [*([current] if current else []), *(h for h in driver.window_handles if h != current)]:
                driver.switch_to.window(handle)
                titled.append((handle, driver.title))
        finally:
            if current:
                driver.switch_to.window(current)
            self._front_back(switched=True)
        return titled

    def _handle_titled(self, title: str) -> str:
        handle = next((handle for handle, t in self._titled_windows() if t == title), None)
        if handle is None:
            raise OpticsError(Code.E0201, f"No window is titled '{title}'")
        return handle

    @_acting
    def select_option(self, element, option: str, event_name: str | None = None) -> bool:
        if element.tag_name.lower() != "select":
            return False
        timestamp = self.event_sdk.get_current_time_for_events()
        try:
            Select(element).select_by_visible_text(option)
        except NoSuchElementException as exc:
            raise OpticsError(Code.E0201, f"Could not select option {option!r} in the native dropdown") from exc
        if event_name:
            self.event_sdk.capture_event_with_time_input(event_name, timestamp)
        return True

    @_acting
    def upload_files(self, element: Any, paths: list[str]) -> None:
        field = None if isinstance(element, tuple) else self.require_webdriver().execute_script(
            "const el = arguments[0]; return el.type === 'file' ? el : el.control || null;", element,
        )
        if field is None or field.get_attribute("type") != "file":
            raise OpticsError(Code.E0105, "Selenium cannot answer a file chooser: name the file field or its label")
        driver = self.require_webdriver()
        try:
            with driver.file_detector_context(LocalFileDetector):
                field.send_keys("\n".join(paths))
        except WebDriverException as e:
            # A Grid takes the files uploaded; a lone driver server has no upload command and reads the paths itself.
            if "unknown command" not in (e.msg or ""):
                raise
            with driver.file_detector_context(UselessFileDetector):
                field.send_keys("\n".join(paths))

    @_acting
    def press_element(self, element, repeat: int = 1, event_name: str | None = None) -> None:
        try:
            timestamp = None
            for count in range(repeat):
                timestamp = self.event_sdk.get_current_time_for_events()
                try:
                    with nth_press(count, repeat):
                        element.click()
                except (ElementClickInterceptedException, ElementNotInteractableException) as e:
                    # WebDriver refuses the first click before it sends it, so the page got nothing.
                    raise NotActed(f"The page did not take the press: {plain(e)}", cause=e) from e
            internal_logger.debug(
                f"Pressed element {repeat} times with event: {event_name}")
            if event_name and timestamp is not None:
                self.event_sdk.capture_event_with_time_input(event_name, timestamp)
        except Exception as e:
            internal_logger.error(f"Failed to press element: {e}")
            raise

    @_acting
    def press_coordinates(self, coor_x: int, coor_y: int, event_name: str | None = None) -> None:
        """Click at specific screen coordinates using JavaScript (limited support)."""
        try:
            script = f"""
            var element = document.elementFromPoint({coor_x}, {coor_y});
            if (!element) return;
            // An SVG node has no click(), so it gets the event that click() would send.
            if (element.click) element.click();
            else element.dispatchEvent(new MouseEvent('click', {{
                bubbles: true, cancelable: true, composed: true, view: window,
                clientX: {coor_x}, clientY: {coor_y}
            }}));
            """
            timestamp = self.event_sdk.get_current_time_for_events()
            self.driver.execute_script(script)
            if event_name:
                self.event_sdk.capture_event_with_time_input(event_name, timestamp)
            internal_logger.debug(f"Clicked at coordinates ({coor_x}, {coor_y}) with event: {event_name}")
        except Exception as e:
            internal_logger.error(f"Failed to click at coordinates: {e}")
            raise

    @_acting
    def press_percentage_coordinates(self, percentage_x: float, percentage_y: float, repeat: int = 1, event_name: str | None = None) -> None:
        try:
            size = self.driver.get_window_size()
            abs_x = int(size['width'] * percentage_x / 100)
            abs_y = int(size['height'] * percentage_y / 100)
            self.press_coordinates(abs_x, abs_y, event_name=event_name)
        except Exception as e:
            internal_logger.error(f"Failed to click using percentage coordinates: {e}")
            raise

    @_acting
    def long_press(self, target: Any, seconds: float, event_name: str | None = None) -> None:
        actions = ActionBuilder(self.require_webdriver())
        self._move_to(actions, target)
        actions.pointer_action.pointer_down().pause(seconds).pointer_up()
        self._perform(actions, "long press", event_name)

    @_acting
    def drag(self, source: Any, target: Any, event_name: str | None = None) -> None:
        actions = ActionBuilder(self.require_webdriver())
        self._move_to(actions, source)
        actions.pointer_action.pointer_down()
        self._move_to(actions, target)
        actions.pointer_action.pause(_DROP_PAUSE_S).pointer_up()
        self._perform(actions, "drag", event_name)

    @staticmethod
    def _move_to(actions: ActionBuilder, located: Any) -> None:
        """Move to a viewport CSS point (rounded for W3C integer moves) or an element's center."""
        if isinstance(located, tuple):
            x, y = located
            actions.pointer_action.move_to_location(round(x), round(y))
        else:
            actions.pointer_action.move_to(located)

    def _perform(self, actions: ActionBuilder, gesture: str, event_name: str | None) -> None:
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

    @_acting
    def enter_text(self, text: str, event_name: str | None = None) -> None:
        """Selenium needs a focused element to type into."""
        if self.driver is None:
            raise RuntimeError(
                "Selenium session not started. Call start_session() first.")

        active_element = self.driver.switch_to.active_element
        if active_element:
            if text == "KEYS.ENTER":
                timestamp = self.event_sdk.get_current_time_for_events()
                active_element.send_keys(Keys.ENTER)
            else:
                timestamp = self.event_sdk.get_current_time_for_events()
                active_element.send_keys(strip_sensitive_prefix(text))
            if event_name:
                self.event_sdk.capture_event_with_time_input(event_name, timestamp)
            internal_logger.debug(f"Typed '{text}' into active element with event: {event_name}")
        else:
            internal_logger.error("No active element to type into.")
            raise RuntimeError("No active element to type into.")

    @_acting
    def enter_text_element(self, element, text: str, event_name: str | None = None) -> None:
        if self.driver is None:
            raise RuntimeError(
                "Selenium session not started. Call start_session() first.")
        try:
            element.clear()
            timestamp = self.event_sdk.get_current_time_for_events()
            element.send_keys(strip_sensitive_prefix(text))
            internal_logger.debug(
                f"Entered text '{text}' into element with event: {event_name}")
            if event_name:
                self.event_sdk.capture_event_with_time_input(event_name, timestamp)
        except Exception as e:
            internal_logger.error(f"Failed to enter text into element: {e}")
            raise

    @_acting
    def enter_text_using_keyboard(self, text: str | SpecialKey, event_name: Optional[str] = None):
        key_map = {
            SpecialKey.ENTER: Keys.ENTER,
            SpecialKey.TAB: Keys.TAB,
            SpecialKey.BACKSPACE: Keys.BACKSPACE,
            SpecialKey.SPACE: Keys.SPACE,
            SpecialKey.ESCAPE: Keys.ESCAPE,
        }

        try:
            active_element = self.driver.switch_to.active_element
            timestamp = self.event_sdk.get_current_time_for_events()
            if isinstance(text, SpecialKey):
                active_element.send_keys(key_map[text])
            else:
                active_element.send_keys(strip_sensitive_prefix(text))
            if event_name:
                self.event_sdk.capture_event_with_time_input(event_name, timestamp)
        except Exception as e:
            internal_logger.error(f"Failed to enter input using keyboard: {e}")
            raise RuntimeError(f"Selenium failed to enter input: {e}")

    @_acting
    def clear_text(self, event_name: str | None = None) -> None:
        try:
            active_element = self.driver.switch_to.active_element
            if event_name:
                self.event_sdk.capture_event(event_name)
            active_element.clear()
            internal_logger.debug(f"Cleared text in active element with event: {event_name}")
        except Exception as e:
            internal_logger.error(f"Failed to clear active element: {e}")
            raise

    @_acting
    def clear_text_element(self, element, event_name: str | None = None) -> None:
        try:
            if event_name:
                self.event_sdk.capture_event(event_name)
            element.clear()
            internal_logger.debug(f"Cleared text in specified element with event: {event_name}")
        except Exception as e:
            internal_logger.error(f"Failed to clear element: {e}")
            raise

    @_acting
    def scroll(self, direction: str, duration: int = 1000, event_name: str | None = None) -> None:
        try:
            if event_name:
                self.event_sdk.capture_event(event_name)
            if direction == "down":
                self.driver.execute_script("window.scrollBy(0, window.innerHeight);")
            elif direction == "up":
                self.driver.execute_script("window.scrollBy(0, -window.innerHeight);")
            elif direction == "right":
                self.driver.execute_script("window.scrollBy(window.innerWidth, 0);")
            elif direction == "left":
                self.driver.execute_script("window.scrollBy(-window.innerWidth, 0);")
            internal_logger.debug(f"Scrolled {direction} with event: {event_name}")
        except Exception as e:
            internal_logger.error(f"Failed to scroll {direction}: {e}")
            raise

    def wait_for_response(self, url: str, method: Optional[str], status: Optional[int], timeout_s: float) -> dict[str, Any]:
        if not self.capture_responses:
            raise OpticsError(Code.E0105, message="Wait For Response on Selenium needs capture_responses: true in its capabilities.")
        if self.driver is None:
            raise OpticsError(Code.E0102, self.SETUP_NOT_INITIALIZED)
        return self._network_source.wait(self.driver.current_window_handle, url, method, status, timeout_s)

    def mock_response(self, url: str, status: int, body: str, content_type: str) -> None:
        if not self.capture_responses:
            raise OpticsError(Code.E0105, message="Mock Response on Selenium needs capture_responses: true in its capabilities.")
        if self.driver is None:
            raise OpticsError(Code.E0102, self.SETUP_NOT_INITIALIZED)
        self._verify_remote_page()
        self._network_source.set_mock(url, status, body, content_type)

    def clear_mocks(self) -> None:
        if not self.capture_responses:
            raise OpticsError(Code.E0105, message="Clear Mocks on Selenium needs capture_responses: true in its capabilities.")
        if self.driver is None:
            raise OpticsError(Code.E0102, self.SETUP_NOT_INITIALIZED)
        self._network_source.clear_mocks()

    def use_virtual_authenticator(self) -> None:
        browser = self._browser_name()
        if browser not in self._WEBAUTHN_BROWSERS:
            raise OpticsError(
                Code.E0105,
                f"Use Virtual Authenticator is not supported in {browser or _UNKNOWN_BROWSER}; use chrome, microsoftedge, or firefox.",
            )
        if self.driver is None:
            raise OpticsError(Code.E0102, self.SETUP_NOT_INITIALIZED)
        driver = self.require_webdriver()
        handle = self._current_handle()
        if handle and handle in self._virtual_authenticators:
            return
        options = VirtualAuthenticatorOptions(
            protocol=VirtualAuthenticatorOptions.Protocol.CTAP2,
            transport=VirtualAuthenticatorOptions.Transport.INTERNAL,
            has_resident_key=True,
            has_user_verification=True,
            is_user_consenting=True,
            is_user_verified=True,
        )
        try:
            driver.add_virtual_authenticator(options)
        except WebDriverException as e:
            raise_if_session_dead(e)
            msg = (e.msg or str(e)).lower()
            code = Code.E0105 if ("unknown command" in msg or "unsupported" in msg) else Code.E0401
            raise OpticsError(code, f"Use Virtual Authenticator could not enable WebAuthn: {e.msg or e}", cause=e) from e
        if handle:
            self._virtual_authenticators[handle] = str(getattr(driver, "_authenticator_id", "") or "")

    def is_element_enabled(self, element) -> bool:
        return element.get_attribute("aria-disabled") != "true" and element.is_enabled()

    def is_element_checked(self, element) -> bool:
        aria = element.get_attribute("aria-checked")
        return aria == "true" if aria in ("true", "false") else element.is_selected()

    def _browser_name(self) -> str:
        """The session's browser, else the one the capabilities ask for."""
        named = self.driver.capabilities.get("browserName") if self.driver is not None else None
        return str(named or self.capabilities.get("browserName", "")).lower()

    def unscoped_logs(self) -> Optional[str]:
        options = self.capabilities.get(ChromeOptions.KEY)
        if isinstance(options, dict) and options.get("debuggerAddress"):
            return "debuggerAddress attaches to a Chrome already running, whose browser log holds every tab"
        return None

    def uses_host_clipboard(self) -> bool:
        # A headless browser keeps a clipboard of its own; a headed one uses its machine's.
        # debuggerAddress attaches to an existing (often headed) browser and ignores --headless.
        # Malformed goog:chromeOptions / args fail closed as host clipboard.
        options = self.capabilities.get(ChromeOptions.KEY)
        if not isinstance(options, dict):
            return True
        if options.get("debuggerAddress"):
            return True
        args = options.get("args", [])
        if not isinstance(args, list):
            return True
        return not any(str(arg) in self._HEADLESS_ARGS for arg in args)

    def get_clipboard_text(self) -> str:
        return self._clipboard(write=False)

    def set_clipboard_text(self, text: str, event_name: Optional[str] = None) -> None:
        self._clipboard(write=True, text=text)
        if event_name:
            self.event_sdk.capture_event(event_name)

    def _clipboard(self, write: bool, text: str = "") -> str:
        browser = self._browser_name()
        if browser not in self._CLIPBOARD_BROWSERS:
            raise OpticsError(Code.E0105, f"The clipboard is not supported in {browser or _UNKNOWN_BROWSER}; use chrome.")
        driver = self.require_webdriver()
        action = "set" if write else "read"
        try:
            self._grant_clipboard(driver)
            reply = driver.execute_async_script(self._CLIPBOARD_JS, write, text) or {}
        except Exception as e:
            raise_if_session_dead(e)
            if not isinstance(e, WebDriverException):
                raise
            raise OpticsError(Code.E0401, f"Could not {action} the clipboard: {e.msg or e}", cause=e) from e
        error = reply.get("error")
        if error == "insecure":
            raise OpticsError(
                Code.E0401, f"The clipboard needs a secure page (https or localhost); {driver.current_url} is not one."
            )
        if error:
            raise OpticsError(Code.E0401, f"Could not {action} the clipboard: {error}")
        self._clipboard_used = True
        url = urlsplit(driver.current_url)
        if url.scheme in ("http", "https"):
            self._clipboard_site = f"{url.scheme}://{url.netloc}/"
        return reply.get("text", "")

    def _grant_clipboard(self, driver: webdriver.Remote) -> None:
        """Grant clipboard permission via W3C Set Permission (skips ``about:``/``data:``; grants ``file:`` without origin)."""
        url = urlsplit(driver.current_url)
        if url.scheme in ("http", "https"):
            origin = f"{url.scheme}://{url.netloc}"
        elif url.scheme == "file":
            origin = "file:"
        else:
            return
        if origin in self._clipboard_origins:
            return
        for name in ("clipboard-read", "clipboard-write"):
            driver.execute("setPermissions", {"descriptor": {"name": name}, "state": "granted"})
        self._clipboard_origins.add(origin)

    def _clear_clipboard(self) -> bool:
        """Empty the clipboard after clipboard keywords; returns whether it succeeded.

        Headed browsers share the host clipboard, so an insecure current page opens a tab at the last clipboard site to clear it; headless browsers skip this.
        """
        driver = self.driver
        if not (self._clipboard_used and driver is not None):
            return True
        try:
            error = (driver.execute_async_script(self._CLIPBOARD_JS, True, "") or {}).get("error")
            if error == "insecure" and self._clipboard_site and self.uses_host_clipboard():
                driver.switch_to.new_window("tab")
                self._front_back(switched=True)
                driver.set_page_load_timeout(self._CLIPBOARD_CLEAR_LOAD_S)
                with contextlib.suppress(TimeoutException):
                    driver.get(self._clipboard_site)
                error = (driver.execute_async_script(self._CLIPBOARD_JS, True, "") or {}).get("error")
        except Exception as e:  # a lost connection raises urllib3's errors too, and the session must still quit
            error = getattr(e, "msg", None) or str(e) or type(e).__name__
        if error:
            internal_logger.warning("Could not empty the clipboard: %s", error)
        return not error

    @_acting
    def set_network(self, state: str, event_name: Optional[str] = None) -> None:
        """Take Chrome offline or back online through chromedriver's network conditions, which hold for the tab in
        use and each tab the session switches to; geckodriver has none, so Firefox refuses."""
        browser = self._browser_name()
        if browser != "chrome":
            raise OpticsError(Code.E0105, f"Set Network is not supported in {browser or _UNKNOWN_BROWSER}; use chrome.")
        driver = self.require_webdriver()
        try:
            if state == "offline":
                driver.execute("setNetworkConditions", {"network_conditions": {
                    "offline": True, "latency": 0, "download_throughput": -1, "upload_throughput": -1}})
                self._network_conditions = True
            elif self._network_conditions:
                self._delete_network_conditions(driver)
        except WebDriverException as e:
            raise_if_session_dead(e)
            raise OpticsError(Code.E0401, f"Could not set the network {state}: {e.msg or e}", cause=e) from e
        if event_name:
            self.event_sdk.capture_event(event_name)

    def _delete_network_conditions(self, driver: webdriver.Remote) -> None:
        """Delete the network conditions on every open tab, then come back to the tab in use.

        chromedriver sets them on the tab in use and again on each tab it switches to while they are set, but deletes
        them on the tab in use only, so any open tab may still be offline. A tab closed meanwhile is skipped."""
        current = self._current_handle()
        selected = current
        try:
            for handle in [*([current] if current else []), *(h for h in driver.window_handles if h != current)]:
                with suppress(NoSuchWindowException):
                    if handle != selected:
                        driver.switch_to.window(handle)
                        selected = handle
                    driver.execute("deleteNetworkConditions")
        finally:
            if current and selected != current:
                with suppress(NoSuchWindowException):
                    driver.switch_to.window(current)
            self._front_back(switched=selected != current)
        self._network_conditions = False

    @_acting
    def go_back(self, event_name: Optional[str] = None) -> None:
        if self.driver is None:
            raise RuntimeError(self.SETUP_NOT_INITIALIZED)
        if event_name:
            self.event_sdk.capture_event(event_name)
        self.driver.back()

    def get_text_element(self, element) -> str:
        return element.parent.execute_script(f"return ({TEXT_OR_VALUE_JS})(arguments[0]);", element)

    @_acting
    def execute_script(self, script: str, *args, event_name: Optional[str] = None) -> Any:
        driver = self.require_webdriver()

        if event_name:
            self.event_sdk.capture_event(event_name)

        try:
            if not args and self._network_source.has_mocks() and self._network_source.unavailable is None:
                result = bidi_execute(driver, script)
            else:
                result = driver.execute_script(script, *args)
            internal_logger.debug(f"Executed script: {script[:100]}...")
            internal_logger.debug(f"Script execution result: {result}")
            return result
        except Exception as e:
            internal_logger.error(f"Failed to execute script: {e}")
            raise
