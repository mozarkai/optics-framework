import asyncio
import base64
from collections import deque
import concurrent.futures
import contextlib
from contextlib import suppress
import json
import re
import threading

from selenium import webdriver
from selenium.common.exceptions import (
    InvalidSessionIdException,
    NoSuchElementException,
    NoSuchWindowException,
    TimeoutException,
    WebDriverException,
)
from selenium.webdriver.chrome.options import Options as ChromeOptions
from selenium.webdriver.common.actions.action_builder import ActionBuilder
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.edge.options import Options as EdgeOptions
from selenium.webdriver.firefox.options import Options as FirefoxOptions
from selenium.webdriver.remote.command import Command
from selenium.webdriver.remote.file_detector import LocalFileDetector, UselessFileDetector
from selenium.webdriver.support.ui import Select

try:
    from selenium.webdriver.common.bidi import browsing_context as bidi_context
    from selenium.webdriver.common.bidi import log as bidi_log
    from selenium.webdriver.common.bidi import network as bidi_network
except ImportError:  # Selenium <4.25 without full BiDi modules
    bidi_context = None  # type: ignore[assignment]
    bidi_log = None  # type: ignore[assignment]
    bidi_network = None  # type: ignore[assignment]

from typing import Any, Dict, Optional
from urllib.parse import urlsplit
from optics_framework.common.utils import TEXT_OR_VALUE_JS, SpecialKey, strip_sensitive_prefix
from optics_framework.common.driver_interface import DriverInterface, StepObservation
from optics_framework.common.network_capture import BODY_LIMIT, NetworkCapture, RawResponse, RequestStart, network_action
from optics_framework.common.session_liveness import is_webdriver_server_unreachable, raise_if_session_dead
from optics_framework.common.session_logs import KEPT_RECORDS, LogRecord, SessionLog, log_record
from optics_framework.common.logging_config import internal_logger, redact_secret_values
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.error import Code, OpticsError, plain

# The pause at the end of a drag lets the target take the hover before the drop.
_DROP_PAUSE_S = 0.3

_BROWSER_LEVELS = {"SEVERE": "error", "WARNING": "warning", "INFO": "info"}
_BIDI_LEVELS = {"warn": "warning"}
_BROWSER_SOURCES = {"console-api": "console", "javascript": "pageerror"}
_SPECIAL_KEYS = {
    SpecialKey.ENTER: Keys.ENTER,
    SpecialKey.TAB: Keys.TAB,
    SpecialKey.BACKSPACE: Keys.BACKSPACE,
    SpecialKey.SPACE: Keys.SPACE,
    SpecialKey.ESCAPE: Keys.ESCAPE,
}
_FIELD_SELECTOR = (
    "input:not([type=hidden]):not([type=checkbox]):not([type=radio]):not([type=button])"
    ":not([type=submit]):not([type=reset]):not([type=image]):not([type=file]),"
    " textarea, [contenteditable=''], [contenteditable=true], [role=textbox], [role=searchbox]"
)
_FIELD_FOR_JS = """
const el = arguments[0], selector = arguments[1];
if (!el) return {field: null, reason: null};
if (el.matches && el.matches(selector)) return {field: el, reason: null};
const ownLabel = el.closest ? el.closest('label') : null;
if (ownLabel && ownLabel.control && ownLabel.control.matches(selector)) {
    return {field: ownLabel.control, reason: null};
}
const text = (el.innerText || el.textContent || '').trim();
if (text) {
    const lower = text.toLowerCase();
    const findByLabel = (exact) => {
        const matches = [], seen = new Set();
        const add = (node) => {
            if (node && !seen.has(node) && node.matches && node.matches(selector)) {
                seen.add(node);
                matches.push(node);
            }
        };
        const eq = (val) => {
            const s = (val || '').trim();
            return exact ? s === text : s.toLowerCase().includes(lower);
        };
        for (const lbl of document.querySelectorAll('label')) {
            if (!eq(lbl.innerText || lbl.textContent)) continue;
            add(lbl.control || (lbl.htmlFor ? document.getElementById(lbl.htmlFor) : null));
        }
        for (const field of document.querySelectorAll(selector)) {
            if (eq(field.getAttribute('aria-label')) || eq(field.getAttribute('placeholder'))) {
                add(field);
                continue;
            }
            const by = field.getAttribute('aria-labelledby');
            if (by) {
                const labelText = by.split(/\\s+/).map((id) => {
                    const ref = document.getElementById(id);
                    return ref ? (ref.innerText || ref.textContent || '').trim() : '';
                }).join(' ').trim();
                if (eq(labelText)) add(field);
            }
        }
        return matches;
    };
    for (const exact of [true, false]) {
        const labelled = findByLabel(exact);
        if (labelled.length === 1) return {field: labelled[0], reason: 'label', text};
    }
}
for (let node = el; node; node = node.parentElement) {
    const fields = node.querySelectorAll(selector);
    if (fields.length) return fields.length === 1 ? {field: fields[0], reason: 'nearby', text} : {field: null, reason: null};
}
return {field: null, reason: null};
"""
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


def _bidi_attr(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _bidi_headers(raw_headers: Any) -> dict[str, str]:
    headers: dict[str, str] = {}
    for entry in raw_headers or ():
        name = _bidi_attr(entry, "name")
        value_obj = _bidi_attr(entry, "value")
        value = _bidi_attr(value_obj, "value", value_obj) if value_obj is not None else ""
        if name:
            headers[str(name).lower()] = str(value or "")
    return headers


def _bidi_log_record(entry: Any) -> LogRecord:
    kind = _bidi_attr(entry, "type_") or _bidi_attr(entry, "type") or "browser"
    source = "pageerror" if kind == "javascript" else ("console" if kind == "console" else str(kind))
    raw_level = str(_bidi_attr(entry, "level") or "info").lower()
    level = _BIDI_LEVELS.get(raw_level, raw_level)
    text = str(_bidi_attr(entry, "text") or "")
    ts = _bidi_attr(entry, "timestamp")
    return log_record(source, level, text, ts / 1000 if isinstance(ts, (int, float)) else None)


class SeleniumDriver(DriverInterface):
    DEPENDENCY_TYPE = "driver_sources"
    NAME = "selenium"
    SETUP_NOT_INITIALIZED = "Selenium setup not initialized. Call start_session() first."
    DEFAULT_ELEMENT_TIMEOUT_MS = 10000
    _OPTICS_CAPABILITIES = frozenset({"browserURL", "element_timeout_ms"})
    # geckodriver cannot grant the clipboard permissions, so Firefox has no clipboard here.
    _CLIPBOARD_BROWSERS = frozenset({"chrome"})
    _CLIPBOARD_METHODS = frozenset({"get_clipboard_text", "set_clipboard_text"})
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
        self._clipboard_origins: set[str] = set()
        self._clipboard_used = False
        self._clipboard_site: Optional[str] = None
        self.initialized = True
        self._logs = SessionLog()
        self._network = NetworkCapture()
        self._bidi_loop: asyncio.AbstractEventLoop | None = None
        self._bidi_thread: threading.Thread | None = None
        self._bidi_collector: str | None = None
        self._bidi_req_lock = threading.Lock()
        self._bidi_requests: dict[str, RequestStart] = {}
        self._bidi_pending_responses: dict[str, Any] = {}
        self._bidi_context_roots: dict[str, str] = {}
        self._bidi_futures: set[concurrent.futures.Future[Any]] = set()
        self._bidi_log_lock = threading.Lock()
        self._bidi_log_buffer: deque[LogRecord] = deque(maxlen=KEPT_RECORDS)
        self._bidi_logs_enabled = False
        self._bidi_network_enabled = False

    def start_session(
        self,
        browser_url: str | None = None,
        browser_name: str | None = None,
        event_name: str | None = None,
    ) -> webdriver.Remote:
        """
        Start a new Selenium session with the specified browser.
        Optionally override browser_url and browser_name.
        """
        if self.driver is not None:
            return self.driver
        # A new browser starts a new log: Launch App after Close And Terminate App reuses this driver.
        self._logs = SessionLog()
        self._stop_bidi_capture()

        all_caps = {key: value for key, value in self.capabilities.items() if key not in self._OPTICS_CAPABILITIES}
        browser_name_val = self._get_browser_name(all_caps, browser_name)
        options = self._get_browser_options(browser_name_val)
        if all_caps.get("webSocketUrl") is not False and hasattr(options, "enable_bidi"):
            options.enable_bidi = True
        internal_logger.debug(f"Final capabilities being applied: {redact_secret_values(all_caps)}")

        self._set_options_capabilities(options, all_caps)

        try:
            self.driver = self._create_remote_driver(options, explicit_bidi="webSocketUrl" in all_caps)
            self._start_bidi_capture()
            if event_name:
                internal_logger.debug(
                    f"Starting Selenium session with event: {event_name}")
                self.event_sdk.capture_event(event_name)
            internal_logger.debug(
                f"Started Selenium session at {self.selenium_server_url} with browser: {browser_name_val}")
        except Exception as e:
            internal_logger.error(f"Failed to start Selenium session: {e}")
            raise
        return self.driver

    def _create_remote_driver(self, options: Any, *, explicit_bidi: bool) -> webdriver.Remote:
        try:
            return webdriver.Remote(command_executor=self.selenium_server_url, options=options)
        except WebDriverException:
            if explicit_bidi or not getattr(options, "enable_bidi", False):
                raise
            options.enable_bidi = False
            return webdriver.Remote(command_executor=self.selenium_server_url, options=options)

    def _get_browser_name(self, all_caps: dict, browser_name: str | None) -> str:
        if browser_name:
            all_caps["browserName"] = browser_name
        browser_name_val = all_caps.get("browserName")
        if not browser_name_val:
            raise ValueError("'browserName' capability is required.")
        return browser_name_val.lower()

    def _get_browser_options(self, browser_name_val: str):
        if browser_name_val == "chrome":
            options = ChromeOptions()
            options.add_argument("--disable-blink-features=AutomationControlled")
            options.add_experimental_option("excludeSwitches", ["enable-automation"])
        elif browser_name_val == "firefox":
            options = FirefoxOptions()
        elif browser_name_val in ("edge", "microsoftedge"):
            options = EdgeOptions()
        else:
            raise ValueError(f"Unsupported browser: {browser_name_val}")
        return options

    def _start_bidi_capture(self) -> None:
        driver = self.driver
        if driver is None:
            return
        caps = getattr(driver, "capabilities", None) or {}
        if not caps.get("webSocketUrl") or not hasattr(driver, "network"):
            return
        self._network = NetworkCapture()
        loop = asyncio.new_event_loop()
        ready = threading.Event()

        def _run_loop() -> None:
            asyncio.set_event_loop(loop)
            ready.set()
            loop.run_forever()

        thread = threading.Thread(target=_run_loop, name="optics-selenium-bidi", daemon=True)
        thread.start()
        ready.wait(timeout=2.0)
        self._bidi_loop = loop
        self._bidi_thread = thread
        self._network.open_scope(self._current_handle() or "default")
        self._attach_bidi_network(driver)
        self._attach_bidi_logs(driver)

    def _attach_bidi_network(self, driver: webdriver.Remote) -> None:
        if bidi_network is None:
            return
        try:
            network = driver.network
            with suppress(WebDriverException):
                collector = network.add_data_collector(
                    data_types=[bidi_network.DataType.RESPONSE],
                    max_encoded_data_size=BODY_LIMIT,
                )
                if isinstance(collector, dict):
                    self._bidi_collector = collector.get("collector")
            network.add_event_handler("before_request_sent", self._on_bidi_request)
            network.add_event_handler("response_completed", self._on_bidi_response)
            network.add_event_handler("fetch_error", self._on_bidi_fetch_error)
            self._bidi_network_enabled = True
        except Exception as exc:
            internal_logger.debug(f"BiDi network capture unavailable: {exc}")

    def _attach_bidi_logs(self, driver: webdriver.Remote) -> None:
        if bidi_log is None:
            return
        if getattr(driver, "_websocket_connection", None) is None and hasattr(driver, "_start_bidi"):
            with suppress(Exception):
                driver._start_bidi()
        conn = getattr(driver, "_websocket_connection", None)
        if conn is None:
            return
        try:
            bidi_log.Log(conn).add_event_handler("entry_added", self._on_bidi_log)
            self._bidi_logs_enabled = True
        except Exception as exc:
            internal_logger.debug(f"BiDi log capture unavailable: {exc}")

    def _stop_bidi_capture(self) -> None:
        loop, thread = self._bidi_loop, self._bidi_thread
        self._bidi_loop = None
        self._bidi_thread = None
        self._bidi_collector = None
        self._bidi_network_enabled = False
        self._bidi_logs_enabled = False
        with self._bidi_req_lock:
            self._bidi_requests.clear()
            self._bidi_pending_responses.clear()
            self._bidi_context_roots.clear()
            pending = list(self._bidi_futures)
            self._bidi_futures.clear()
        with self._bidi_log_lock:
            self._bidi_log_buffer.clear()
        for future in pending:
            future.cancel()
        if pending:
            concurrent.futures.wait(pending, timeout=1.0)
        self._network.clear()
        self._network = NetworkCapture()
        if loop is not None:
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(loop.stop)
        if thread is not None and thread.is_alive():
            thread.join(timeout=2.0)
        if loop is not None and (thread is None or not thread.is_alive()):
            with suppress(RuntimeError):
                loop.close()

    def _resolve_bidi_scope(self, context: Any) -> str:
        if not context:
            return self._current_handle() or "default"
        ctx = str(context)
        with self._bidi_req_lock:
            mapped = self._bidi_context_roots.get(ctx)
        if mapped:
            return mapped
        driver = self.driver
        if driver is not None:
            with suppress(Exception):
                if ctx in driver.window_handles:
                    with self._bidi_req_lock:
                        self._bidi_context_roots[ctx] = ctx
                    return ctx
            conn = getattr(driver, "_websocket_connection", None)
            if bidi_context is not None and conn is not None:
                with suppress(Exception):
                    tree = bidi_context.BrowsingContext(conn).get_tree()
                    roots: dict[str, str] = {}
                    stack = [(info, str(info.context)) for info in tree if info.context]
                    while stack:
                        node, root_id = stack.pop()
                        if node.context:
                            roots[str(node.context)] = root_id
                        for child in node.children or ():
                            stack.append((child, root_id))
                    with self._bidi_req_lock:
                        self._bidi_context_roots.update(roots)
                    if ctx in roots:
                        return roots[ctx]
        return ctx

    def _on_bidi_request(self, event: Any) -> None:
        req = _bidi_attr(event, "request")
        req_id = _bidi_attr(req, "request")
        if not req_id:
            return
        req_key = str(req_id)
        scope = self._resolve_bidi_scope(_bidi_attr(event, "context"))
        self._network.open_scope(scope)
        start = self._network.request_started(scope)
        with self._bidi_req_lock:
            pending = self._bidi_pending_responses.pop(req_key, None)
            if pending is None:
                self._bidi_requests[req_key] = start
        if pending is not None:
            self._dispatch_bidi_response(start, req_key, pending)

    def _on_bidi_fetch_error(self, event: Any) -> None:
        req_id = _bidi_attr(_bidi_attr(event, "request"), "request")
        if req_id:
            req_key = str(req_id)
            with self._bidi_req_lock:
                self._bidi_requests.pop(req_key, None)
                self._bidi_pending_responses.pop(req_key, None)

    def _on_bidi_response(self, event: Any) -> None:
        req = _bidi_attr(event, "request")
        req_id = _bidi_attr(req, "request")
        if not req_id:
            return
        req_key = str(req_id)
        with self._bidi_req_lock:
            start = self._bidi_requests.pop(req_key, None)
            if start is None:
                if self._bidi_loop is not None:
                    if len(self._bidi_pending_responses) >= 500:
                        self._bidi_pending_responses.pop(next(iter(self._bidi_pending_responses)))
                    self._bidi_pending_responses[req_key] = event
                return
        self._dispatch_bidi_response(start, req_key, event)

    def _dispatch_bidi_response(self, start: RequestStart, req_id: str, event: Any) -> None:
        loop = self._bidi_loop
        driver = self.driver
        if loop is None or driver is None or bidi_network is None:
            return
        req = _bidi_attr(event, "request")
        resp = _bidi_attr(event, "response")
        url = str(_bidi_attr(resp, "url") or _bidi_attr(req, "url") or "")
        method = str(_bidi_attr(req, "method") or "GET").upper()
        status = int(_bidi_attr(resp, "status") or 0)
        headers = _bidi_headers(_bidi_attr(resp, "headers"))
        redirected = 300 <= status < 400
        collector = self._bidi_collector

        async def describe() -> RawResponse | None:
            async def read() -> bytes | None:
                if not collector or not req_id:
                    return None
                try:
                    data = await asyncio.to_thread(
                        driver.network.get_data,
                        data_type=bidi_network.DataType.RESPONSE,
                        collector=collector,
                        request=req_id,
                    )
                except Exception:
                    return None
                if not isinstance(data, dict):
                    return None
                envelope = data.get("bytes")
                if not isinstance(envelope, dict):
                    return None
                kind, value = envelope.get("type"), envelope.get("value")
                if value is None:
                    return None
                if kind == "base64":
                    try:
                        return base64.b64decode(value)
                    except (ValueError, TypeError):
                        return None
                if kind == "string":
                    return str(value).encode("utf-8")
                return None

            return RawResponse(url, method, status, headers, read, redirected)

        with suppress(RuntimeError):
            future = asyncio.run_coroutine_threadsafe(self._network.request_finished(start, describe), loop)
            with self._bidi_req_lock:
                self._bidi_futures.add(future)
            future.add_done_callback(self._discard_bidi_future)

    def _discard_bidi_future(self, future: concurrent.futures.Future[Any]) -> None:
        with self._bidi_req_lock:
            self._bidi_futures.discard(future)

    def _on_bidi_log(self, entry: Any) -> None:
        record = _bidi_log_record(entry)
        with self._bidi_log_lock:
            self._bidi_log_buffer.append(record)

    def _set_options_capabilities(self, options: Any, final_caps: dict):
        for key, value in final_caps.items():
            if isinstance(options, ChromeOptions) and key == options.KEY:
                self._add_chrome_options(options, value)
            else:
                options.set_capability(key, value)

    @staticmethod
    def _add_chrome_options(options: ChromeOptions, chrome_options: dict):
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
            if self.driver is None:
                if str(self.capabilities.get("browserName", "")).lower() == "chrome":
                    return True
                return bool(self.capabilities.get("webSocketUrl")) and bidi_log is not None
            if self._browser_name() == "chrome":
                return True
            return self._bidi_logs_enabled
        if capability == "wait_for_response":
            if self.driver is None:
                return self.capabilities.get("webSocketUrl") is not False and bidi_network is not None
            return self._bidi_network_enabled
        if capability in self._CLIPBOARD_METHODS and self._browser_name() not in self._CLIPBOARD_BROWSERS:
            return False
        return super().supports(capability)

    def _drain_bidi_logs(self) -> list[LogRecord]:
        with self._bidi_log_lock:
            entries = list(self._bidi_log_buffer)
            self._bidi_log_buffer.clear()
        return entries

    def read_logs(self, since_last_call: bool = False) -> list[LogRecord]:
        driver = self.require_webdriver()
        if self._browser_name() != "chrome" and self._bidi_logs_enabled:
            self._logs.drain(self._drain_bidi_logs)
            return self._logs.read(since_last_call)
        try:
            self._logs.drain(lambda: [_browser_record(e) for e in driver.execute(Command.GET_LOG, {"type": "browser"})["value"]])
        except WebDriverException as e:
            raise_if_session_dead(e)
            if self._bidi_logs_enabled:
                self._logs.drain(self._drain_bidi_logs)
                return self._logs.read(since_last_call)
            raise OpticsError(
                Code.E0105,
                "Browser logs require Chrome (chromedriver) or a WebDriver BiDi session",
                cause=e,
            ) from e
        return self._logs.read(since_last_call)

    def wait_for_response(
        self, url: str, method: Optional[str], status: Optional[int], timeout_s: float
    ) -> dict[str, Any]:
        self.require_webdriver()
        if not self._bidi_network_enabled or self._bidi_loop is None:
            raise OpticsError(Code.E0105, "wait_for_response requires a WebDriver BiDi session (webSocketUrl)")
        scope = self._current_handle() or "default"
        self._network.open_scope(scope)
        future = asyncio.run_coroutine_threadsafe(
            self._network.wait(scope, url, method, status, timeout_s),
            self._bidi_loop,
        )
        return future.result()

    def require_webdriver(self) -> webdriver.Remote:
        if self.driver is None:
            raise RuntimeError(self.SETUP_NOT_INITIALIZED)
        return self.driver

    def connect(self) -> Optional[tuple[str, str]]:
        self.start_session()
        return None

    def keep_alive(self) -> None:
        if self.driver is not None:
            self.driver.get_window_size()

    def observe_repeat_step(self) -> StepObservation | None:
        if self.driver is None:
            return None
        return StepObservation("selenium_html", self.driver.page_source)

    def terminate(self, event_name: str | None = None) -> None:
        """End the current Selenium session."""
        if self.driver is not None:
            try:
                if not self._clear_clipboard():
                    internal_logger.warning("Selenium session ending; the clipboard may still hold what it set or read")
                self.driver.quit()
                internal_logger.debug("Selenium session ended")
                if event_name:
                    internal_logger.debug(
                        f"Ending Selenium session with event: {event_name}")
                    self.event_sdk.capture_event(event_name)
            except Exception as e:
                internal_logger.error(f"Failed to end Selenium session: {e}")
            finally:
                self._stop_bidi_capture()
                self.driver = None
                self._clipboard_origins = set()
                self._clipboard_used = False
                self._clipboard_site = None

    def force_terminate_app(self, app_name: str, event_name: Optional[str] = None) -> None:
        """
        Forcefully terminates the specified application.
        :param app_name: The name of the application to terminate.
        :param event_name: The event triggering the forced termination, if any.
        :raises NotImplementedError: If the method is not implemented in a subclass.
        :return: None
        :rtype: None
        """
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

    @network_action
    def launch_app(
        self,
        app_identifier: str | None = None,
        app_activity: str | None = None,
        event_name: str | None = None,
    ) -> None:
        """Launch the web application by navigating to the browser URL."""
        if self.driver is None:
            self.start_session(
                browser_url=app_identifier,
                browser_name=app_activity,
                event_name=event_name,
            )
        # With no URL named, go back to the session's own page, as a new session opens it.
        url = app_identifier or self.browser_url
        try:
            self.driver.get(url)
            if event_name:
                internal_logger.debug(
                    f"Launching app at {url} with event: {event_name}")
                self.event_sdk.capture_event(event_name)
            internal_logger.debug(
                f"Launched web app at {url} with event: {event_name}")
        except Exception as e:
            internal_logger.error(f"Failed to launch app at {url}: {e}")
            raise

    @network_action
    def launch_other_app(self, app_name: str, event_name):
        try:
            if self.driver is None:
                raise RuntimeError(self.SETUP_NOT_INITIALIZED)
            self.driver.get(app_name)
            if event_name:
                internal_logger.debug(
                    f"Launching other app at {app_name} with event: {event_name}")
                self.event_sdk.capture_event(event_name)
            internal_logger.debug(f"Launched other app at {app_name} with event: {event_name}")
        except Exception as e:
            internal_logger.error(f"Failed to launch other app at {app_name}: {e}")
            raise RuntimeError(f"Selenium failed to launch other app: {e}")

    def window_titles(self) -> list[str]:
        return [title for _, title in self._titled_windows()]

    @network_action
    def switch_window(self, title: str) -> None:
        self.require_webdriver().switch_to.window(self._handle_titled(title))

    @network_action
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
        return titled

    def _handle_titled(self, title: str) -> str:
        handle = next((handle for handle, t in self._titled_windows() if t == title), None)
        if handle is None:
            raise OpticsError(Code.E0201, f"No window is titled '{title}'")
        return handle

    @network_action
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

    @network_action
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

    @network_action
    def press_element(self, element, repeat: int = 1, event_name: str | None = None) -> None:
        """
            Press (click) a located Selenium WebElement a specified number of times.

            Args:
                element: The WebElement to click (can be XPath string or WebElement)
                repeat: Number of times to click the element (default: 1)
                event_name: Optional name of the event for logging
            """
        try:
            timestamp = None
            for _ in range(repeat):
                timestamp = self.event_sdk.get_current_time_for_events()
                element.click()
            internal_logger.debug(
                f"Pressed element {repeat} times with event: {event_name}")
            if event_name and timestamp is not None:
                self.event_sdk.capture_event_with_time_input(event_name, timestamp)
        except Exception as e:
            internal_logger.error(f"Failed to press element: {e}")
            raise


    # Placeholder implementations for remaining abstract methods
    def get_app_version(self) -> str:
        self._unsupported("get_app_version")

    @network_action
    def press_coordinates(self, coor_x: int, coor_y: int, event_name: str | None = None) -> None:
        """Click at specific screen coordinates using JavaScript (limited support)."""
        self._press_coordinates_once(coor_x, coor_y, event_name=event_name)

    def _press_coordinates_once(self, coor_x: int, coor_y: int, event_name: str | None = None) -> None:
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

    @network_action
    def press_percentage_coordinates(self, percentage_x: float, percentage_y: float, repeat: int = 1, event_name: str | None = None) -> None:
        """Click based on viewport percentage coordinates."""
        driver = self.require_webdriver()
        try:
            viewport = driver.execute_script("return {width: window.innerWidth, height: window.innerHeight};")
            abs_x = int(viewport["width"] * percentage_x / 100)
            abs_y = int(viewport["height"] * percentage_y / 100)
            for step in range(repeat):
                self._press_coordinates_once(
                    abs_x,
                    abs_y,
                    event_name=event_name if step == repeat - 1 else None,
                )
        except Exception as e:
            internal_logger.error(f"Failed to click using percentage coordinates: {e}")
            raise

    @network_action
    def long_press(self, target: Any, seconds: float, event_name: str | None = None) -> None:
        actions = ActionBuilder(self.require_webdriver())
        self._move_to(actions, target)
        actions.pointer_action.pointer_down().pause(seconds).pointer_up()
        self._perform(actions, "long press", event_name)

    @network_action
    def drag(self, source: Any, target: Any, event_name: str | None = None) -> None:
        actions = ActionBuilder(self.require_webdriver())
        self._move_to(actions, source)
        actions.pointer_action.pointer_down()
        self._move_to(actions, target)
        actions.pointer_action.pause(_DROP_PAUSE_S).pointer_up()
        self._perform(actions, "drag", event_name)

    @staticmethod
    def _move_to(actions: ActionBuilder, located: Any) -> None:
        """A point is in the viewport's CSS pixels, as press_coordinates reads it, rounded because W3C pointer moves take
        integers; an element is pressed at its middle."""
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


    def _field_for(self, element: Any) -> Any:
        """The field a located caption names, so a label or heading locator types into or clears its input."""
        driver = self.require_webdriver()
        try:
            found = driver.execute_script(_FIELD_FOR_JS, element, _FIELD_SELECTOR)
        except WebDriverException:
            return element
        if not isinstance(found, dict) or found.get("field") is None:
            return element
        text = found.get("text") or ""
        reason = found.get("reason")
        if reason == "label":
            internal_logger.info(f"'{text}' is not a text field; using the field it labels.")
        elif reason == "nearby":
            internal_logger.info(f"'{text}' is not a text field; using the only field next to it.")
        return found["field"]

    @network_action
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

    @network_action
    def enter_text_element(self, element, text: str | SpecialKey, event_name: str | None = None) -> None:
        """Enter text into a specific Selenium WebElement (or the field a caption names)."""
        if self.driver is None:
            raise RuntimeError(
                "Selenium session not started. Call start_session() first.")
        try:
            field = self._field_for(element)
            if isinstance(text, SpecialKey):
                mapped = _SPECIAL_KEYS.get(text)
                if mapped is None:
                    self._unsupported(f"<{text.value}>")
                timestamp = self.event_sdk.get_current_time_for_events()
                field.send_keys(mapped)
            else:
                field.clear()  # Clear existing text first
                timestamp = self.event_sdk.get_current_time_for_events()
                field.send_keys(strip_sensitive_prefix(text))
            internal_logger.debug(
                f"Entered text '{text}' into element with event: {event_name}")
            if event_name:
                self.event_sdk.capture_event_with_time_input(event_name, timestamp)
        except Exception as e:
            internal_logger.error(f"Failed to enter text into element: {e}")
            raise

    def press_keycode(self, keycode: str, event_name: str | None = None) -> None:
        """Selenium does not support raw keycodes."""
        self._unsupported("press_keycode")

    @network_action
    def enter_text_using_keyboard(self, text: str | SpecialKey, event_name: Optional[str] = None):
        try:
            active_element = self.driver.switch_to.active_element
            timestamp = self.event_sdk.get_current_time_for_events()
            if isinstance(text, SpecialKey):
                mapped = _SPECIAL_KEYS.get(text)
                if mapped is None:
                    self._unsupported(f"<{text.value}>")
                active_element.send_keys(mapped)
            else:
                active_element.send_keys(strip_sensitive_prefix(text))
            if event_name:
                self.event_sdk.capture_event_with_time_input(event_name, timestamp)
        except Exception as e:
            internal_logger.error(f"Failed to enter input using keyboard: {e}")
            raise RuntimeError(f"Selenium failed to enter input: {e}")

    @network_action
    def clear_text(self, event_name: str | None = None) -> None:
        """Clear the active element (if possible)."""
        try:
            active_element = self.driver.switch_to.active_element
            if event_name:
                self.event_sdk.capture_event(event_name)
            active_element.clear()
            internal_logger.debug(f"Cleared text in active element with event: {event_name}")
        except Exception as e:
            internal_logger.error(f"Failed to clear active element: {e}")
            raise

    @network_action
    def clear_text_element(self, element, event_name: str | None = None) -> None:
        try:
            field = self._field_for(element)
            if event_name:
                self.event_sdk.capture_event(event_name)
            field.clear()
            internal_logger.debug(f"Cleared text in specified element with event: {event_name}")
        except Exception as e:
            internal_logger.error(f"Failed to clear element: {e}")
            raise


    def swipe(self, x_coor: int, y_coor: int, direction: str, swipe_length: int, event_name: str | None = None) -> None:
        self._unsupported("swipe")

    def swipe_percentage(self, x_percentage: int, y_percentage: int, direction: str, swipe_length_percentage: int, event_name: str | None = None) -> None:
        self._unsupported("swipe_percentage")

    def swipe_element(self, element, direction: str, swipe_length: int, event_name: str | None = None) -> None:
        self._unsupported("swipe_element")

    @network_action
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

    def is_element_enabled(self, element) -> bool:
        return element.get_attribute("aria-disabled") != "true" and element.is_enabled()

    def is_element_checked(self, element) -> bool:
        aria = element.get_attribute("aria-checked")
        return aria == "true" if aria in ("true", "false") else element.is_selected()

    def _browser_name(self) -> str:
        """The session's browser, else the one the capabilities ask for."""
        named = self.driver.capabilities.get("browserName") if self.driver is not None else None
        return str(named or self.capabilities.get("browserName", "")).lower()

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
        """The text on the clipboard of the browser, as the page would paste it."""
        return self._clipboard(write=False)

    def set_clipboard_text(self, text: str, event_name: Optional[str] = None) -> None:
        """Put ``text`` on the clipboard of the browser, for the page to paste."""
        self._clipboard(write=True, text=text)
        if event_name:
            self.event_sdk.capture_event(event_name)

    def _clipboard(self, write: bool, text: str = "") -> str:
        browser = self._browser_name()
        if browser not in self._CLIPBOARD_BROWSERS:
            raise OpticsError(Code.E0105, f"The clipboard is not supported in {browser or 'this browser'}; use chrome.")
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
        """Grant the clipboard to the current page's site, through the W3C Set Permission command.

        ``about:`` and ``data:`` pages are skipped (not secure); ``file:`` is granted without an HTTP origin key.
        """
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
        """Empty the clipboard when a clipboard keyword used it, and say whether it is empty.

        A headed browser shares its machine's clipboard, so what a keyword set or read, a secret too, must not outlive
        the session. Selenium has no page of its own to clear from, so when the current page is not secure, a headed
        browser opens the site where a keyword last used the clipboard in a new tab and clears from there. A headless
        browser's clipboard ends with it, so it fetches nothing."""
        driver = self.driver
        if not (self._clipboard_used and driver is not None):
            return True
        try:
            error = (driver.execute_async_script(self._CLIPBOARD_JS, True, "") or {}).get("error")
            if error == "insecure" and self._clipboard_site and self.uses_host_clipboard():
                driver.switch_to.new_window("tab")
                driver.set_page_load_timeout(self._CLIPBOARD_CLEAR_LOAD_S)
                with contextlib.suppress(TimeoutException):
                    driver.get(self._clipboard_site)
                error = (driver.execute_async_script(self._CLIPBOARD_JS, True, "") or {}).get("error")
        except Exception as e:  # a lost connection raises urllib3's errors too, and the session must still quit
            error = getattr(e, "msg", None) or str(e) or type(e).__name__
        if error:
            internal_logger.warning("Could not empty the clipboard: %s", error)
        return not error

    @network_action
    def go_back(self, event_name: Optional[str] = None) -> None:
        if self.driver is None:
            raise RuntimeError(self.SETUP_NOT_INITIALIZED)
        if event_name:
            self.event_sdk.capture_event(event_name)
        self.driver.back()

    def get_text_element(self, element) -> str:
        return element.parent.execute_script(f"return ({TEXT_OR_VALUE_JS})(arguments[0]);", element)

    def get_driver_session_id(self) -> Optional[str]:
        """Not applicable for Selenium; report unsupported."""
        self._unsupported("get_driver_session_id")

    @network_action
    def execute_script(self, script: str, *args, event_name: Optional[str] = None) -> Any:
        """
        Execute JavaScript in the current browser context.

        :param script: The JavaScript code to execute.
        :type script: str
        :param *args: Optional arguments to pass to the script.
        :param event_name: The event triggering the script execution, if any.
        :type event_name: Optional[str]
        :return: The result of the script execution.
        :rtype: Any
        """
        if self.driver is None:
            raise RuntimeError(self.SETUP_NOT_INITIALIZED)

        if event_name:
            self.event_sdk.capture_event(event_name)

        try:
            result = self.driver.execute_script(script, *args)
            internal_logger.debug(f"Executed script: {script[:100]}...")  # Log first 100 chars
            internal_logger.debug(f"Script execution result: {result}")
            return result
        except Exception as e:
            internal_logger.error(f"Failed to execute script: {e}")
            raise
