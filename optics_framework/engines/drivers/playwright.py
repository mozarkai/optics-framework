import asyncio
import contextlib
import json
import os
import pathlib
import re
import shutil
import sys
import tempfile
import time
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Optional, Any
from urllib.parse import urljoin, urlsplit
from base64 import b64decode
from weakref import WeakKeyDictionary
from playwright.async_api import (
    async_playwright,
    ConsoleMessage,
    Dialog,
    Download,
    Frame,
    Page,
    Request,
    WebError,
    Error as PlaywrightError,
    TimeoutError as PlaywrightTimeoutError,
)
from optics_framework.common.caller_policy import (
    BrowserNetworkGuard,
    refuse_local_resource,
    refuse_private_driver_url,
    refuse_private_navigation,
    resolve_remote_cdp_url,
)
from optics_framework.common.config_handler import env_names, expand_env
from optics_framework.common.driver_interface import DriverInterface, ScreenChange, StepObservation, nth_press
from optics_framework.common.error import OpticsError, Code, NotActed, plain
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.logging_config import execution_logger, internal_logger
from optics_framework.common.network_capture import (
    BODY_LIMIT, NetworkCapture, RawResponse, RequestStart, body_skip_reason, network_action, url_matches,
)
from optics_framework.common.popup_screen import BlankScreen, PopupScreen
from optics_framework.common.async_utils import run_async
from optics_framework.common.session_liveness import raise_if_session_dead, restarting
from optics_framework.common.session_logs import LogRecord, SessionLog, log_record
from optics_framework.common import utils
from optics_framework.common.utils import SpecialKey
from optics_framework.engines.drivers.electron_app import ElectronApp
from optics_framework.engines.drivers.mac_front import DRAW_COVERED, WINDOW_WATCH_S, stop_giving_back
from optics_framework.engines.drivers.playwright_background import Behind
from optics_framework.engines.drivers.playwright_profile import PROFILE_MIGRATION_HINT, PROFILE_MOVED
from optics_framework.engines.drivers.playwright_popup import READ_POPUP_DOM, PlaywrightPopupScreen
from optics_framework.engines.drivers.web_keys import WEB_KEYS, key_names, written_key


_FIELD_SELECTOR = (
    "input:not([type=hidden]):not([type=checkbox]):not([type=radio]):not([type=button])"
    ":not([type=submit]):not([type=reset]):not([type=image]):not([type=file]),"
    " textarea, [contenteditable=''], [contenteditable=true], [role=textbox], [role=searchbox]"
)
_IS_FIELD_JS = "(el, selector) => el.matches(selector)"
# A WebDriver script is a function body that reads arguments[i]; evaluate() takes an expression.
_FUNCTION_BODY_JS = "args => (function () {{\n{}\n}}).apply(null, args)"
_FUNCTION_SOURCE_RE = re.compile(r"^\s*(?:async\s+)?(?:function\b|\([^)]*\)\s*=>|[\w$]+\s*=>)")
_ARGUMENTS_RE = re.compile(r"\barguments\b")
_STRING_LITERAL_RE = re.compile(r"(['\"`])(?:\\.|(?!\1)[^\\])*\1", re.DOTALL)
_LABEL_CONTROL_JS = "el => { const label = el.closest('label'); return label ? label.control : null; }"
_TAKES_FILES_JS = "el => [el, el.control].some(f => f instanceof HTMLInputElement && f.type === 'file')"
# A label leads to its select unless the page hides it; a transparent one over a styled box still opens the native list.
_SELECT_JS = """el => {
    const labelled = el.closest('label')?.control;
    const box = labelled?.getBoundingClientRect();
    const shown = box?.width > 0 && box.height > 0 && getComputedStyle(labelled).visibility !== 'hidden';
    return [el, shown ? labelled : null].find(f => f?.localName === 'select') || null;
}"""
_CONSOLE_LEVELS = {"error": "error", "assert": "error", "warning": "warning", "debug": "debug", "trace": "debug"}
# The only field in the nearest container that holds one; none when that container holds several.
_NEARBY_FIELD_JS = """(el, selector) => {
    for (let node = el; node; node = node.parentElement) {
        const fields = node.querySelectorAll(selector);
        if (fields.length) return fields.length === 1 ? fields[0] : null;
    }
    return null;
}"""
# The mouse moves of a drag between its ends: some browsers fire an HTML5 dragover only on a second move.
_DRAG_STEPS = 10


def _unused_path(target: pathlib.Path) -> pathlib.Path:
    """``target``, or ``name (n).ext`` as browsers name a repeated download, so an earlier file stays."""
    n = 0
    path = target
    while path.exists():
        n += 1
        path = target.with_name(f"{target.stem} ({n}){target.suffix}")
    return path


def _not_pressed(error: PlaywrightTimeoutError) -> NotActed:
    """The error for a press whose checks timed out before the page got anything, with what took the pointer if the log names it."""
    blocker = next((line.strip(" -") for line in reversed(str(error).splitlines()) if "intercepts pointer events" in line), None)
    return NotActed(f"The page did not take the press because {blocker or 'the element did not become ready for it'}", cause=error)


@dataclass(frozen=True, repr=False)
class RemoteBrowser:
    """A browser to connect to; its repr names only the host, since tracebacks log locals that can carry credentials."""

    url: str
    headers: dict = field(default_factory=dict)
    protocol: str = "cdp"
    context: str = "new"

    def __repr__(self) -> str:
        return f"RemoteBrowser(url={utils.redact_url(self.url)!r}, protocol={self.protocol!r})"

    def expanded_headers(self) -> dict[str, str] | None:
        return {name: expand_env(str(value)) for name, value in self.headers.items()} or None

    def mask(self, message: str) -> str:
        """``message`` with this browser's credentials masked; connect errors repeat the full endpoint."""
        templates = [self.url, *map(str, self.headers.values())]
        names = {name for template in templates for name in env_names(template)}
        url = urlsplit(expand_env(self.url))
        if url.path.strip("/"):
            message = message.replace(url.path, "/***")
        secrets = [os.environ.get(name) for name in names]
        secrets += [url.password, url.query, *(self.expanded_headers() or {}).values()]
        for secret in sorted(filter(None, secrets), key=len, reverse=True):
            message = message.replace(secret, "***")
        return message


def _log_time(record: LogRecord) -> str:
    return record["timestamp"]


class Playwright(DriverInterface):
    DEPENDENCY_TYPE = "driver_sources"
    NAME = "playwright"
    PAGE_NOT_INITIALIZED_MSG = "Playwright page not initialized"
    DEFAULT_ELEMENT_TIMEOUT_MS = 10000
    DEFAULT_NAVIGATION_TIMEOUT_MS = 60000
    DEFAULT_SETTLE_TIMEOUT_MS = 3000
    DEFAULT_ACTION_TIMEOUT_MS = 15000
    DEFAULT_CONNECT_TIMEOUT_MS = 90000
    TRACE_EXPORT_TIMEOUT_S = 5.0
    # Asked to stop, Playwright's driver exits at most this long after, killing a browser it launched that has not closed.
    DRIVER_EXIT_S = 30
    _CONNECT_METHODS = {"cdp": "connect_over_cdp", "playwright": "connect"}
    SETTLE_QUIET_S = 0.5
    SETTLE_POLL_S = 0.1
    _CAPTURED_RESOURCES = ("fetch", "xhr")
    _STREAM_BINDING = "__opticsStreamEvent"
    _BODY_BINDING = "__opticsResponseBody"
    # Runs before the page's own scripts in every frame. Taps fetch and XHR responses asynchronously without
    # delaying header resolution or streaming, so bodies that finish right before a navigation are preserved
    # even if the browser evicts CDP's response cache.
    _RESPONSE_BODY_RECORDER = """(() => {
      if (window.__opticsBodyRecorded) return;
      window.__opticsBodyRecorded = true;
      const LIMIT = 1000000;
      const TEXT_TYPES = ['text/', 'json', 'xml', 'javascript', 'x-www-form-urlencoded'];
      const eligible = (status, contentType, contentLength) => {
        if (!status || status === 204 || status === 205 || status === 304 || (status >= 300 && status < 400)) return false;
        const rawLen = String(contentLength || '').trim();
        if (/^\\d+$/.test(rawLen)) {
          const n = Number(rawLen);
          if (n === 0 || n > LIMIT) return false;
        }
        const media = String(contentType || '').split(';')[0].trim().toLowerCase();
        if (media.includes('text/event-stream')) return false;
        return !media || TEXT_TYPES.some((kind) => media.includes(kind));
      };
      const toBase64 = (bytes) => {
        let binary = '';
        for (let i = 0; i < bytes.length; i += 0x8000) {
          binary += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
        }
        return btoa(binary);
      };
      const report = (method, url, status, bytes) => {
        if (!url || bytes.byteLength > LIMIT) return;
        try {
          window.__opticsResponseBody({ method, url, status, body: toBase64(bytes) });
        } catch (_) {}
      };
      const captureFetch = (method, response) => {
        if (method === 'HEAD' || !response || response.type === 'opaque' || !response.body) return;
        if (!eligible(response.status, response.headers.get('content-type'), response.headers.get('content-length'))) return;
        let copy;
        try { copy = response.clone(); } catch (_) { return; }
        (async () => {
          const reader = copy.body.getReader();
          const chunks = [];
          let total = 0;
          try {
            while (true) {
              const { done, value } = await reader.read();
              if (done) break;
              total += value.byteLength;
              if (total > LIMIT) {
                reader.cancel().catch(() => {});
                return;
              }
              chunks.push(value);
            }
            const merged = new Uint8Array(total);
            let offset = 0;
            for (const chunk of chunks) {
              merged.set(chunk, offset);
              offset += chunk.byteLength;
            }
            report(method, response.url, response.status, merged);
          } catch (_) {}
        })();
      };
      if (typeof window.fetch === 'function') {
        const nativeFetch = window.fetch.bind(window);
        window.fetch = function(input, init) {
          const method = String((init && init.method) || (input && typeof input === 'object' && input.method) || 'GET').toUpperCase();
          return nativeFetch(input, init).then((response) => {
            captureFetch(method, response);
            return response;
          });
        };
      }
      if (typeof window.XMLHttpRequest === 'function') {
        const nativeOpen = XMLHttpRequest.prototype.open;
        XMLHttpRequest.prototype.open = function(method) {
          this.__opticsMethod = String(method || 'GET').toUpperCase();
          if (!this.__opticsListening) {
            this.__opticsListening = true;
            this.addEventListener('load', () => {
              try {
                const m = this.__opticsMethod || 'GET';
                if (m === 'HEAD' || !this.responseURL) return;
                if (!eligible(this.status, this.getResponseHeader('content-type'), this.getResponseHeader('content-length'))) return;
                if (this.responseType === '' || this.responseType === 'text') {
                  report(m, this.responseURL, this.status, new TextEncoder().encode(this.responseText || ''));
                } else if (this.responseType === 'json' && this.response !== null && this.response !== undefined) {
                  report(m, this.responseURL, this.status, new TextEncoder().encode(JSON.stringify(this.response)));
                } else if (this.responseType === 'arraybuffer' && this.response instanceof ArrayBuffer) {
                  report(m, this.responseURL, this.status, new Uint8Array(this.response));
                }
              } catch (_) {}
            });
          }
          return nativeOpen.apply(this, arguments);
        };
      }
    })();"""
    # Runs before the page's own scripts in every frame. An EventSource reports each message, open and
    # error event, and each other named event the page listens for; other named events with no page
    # listener are not seen. A server event is a MessageEvent whatever its name, even "open" or "error";
    # the browser's own open and connection-error signals are plain Events and are not reported.
    _STREAM_RECORDER = """(() => {
      const Native = window.EventSource;
      if (!Native || Native.__opticsRecorded) return;
      const report = (source, event) => {
        if (!(event instanceof MessageEvent)) return;
        try {
          window.__opticsStreamEvent({url: source.url, event: event.type, data: String(event.data), id: event.lastEventId});
        } catch (_) {}
      };
      class Recorded extends Native {
        constructor(url, init) {
          super(url, init);
          // A page may handle open and error with onopen and onerror, which addEventListener never sees.
          this.__opticsTypes = new Set(['message', 'open', 'error']);
          for (const type of this.__opticsTypes) super.addEventListener(type, event => report(this, event));
        }
        addEventListener(type, listener, options) {
          if (!this.__opticsTypes.has(type)) {
            this.__opticsTypes.add(type);
            super.addEventListener(type, event => report(this, event));
          }
          return super.addEventListener(type, listener, options);
        }
      }
      Recorded.__opticsRecorded = true;
      window.EventSource = Recorded;
    })();"""
    # None while the document is still parsing, so "loading" never counts as stable.
    _DOM_FINGERPRINT_SCRIPT = """() => {
        if (document.readyState === 'loading' || !document.body) return null;
        const body = document.body;
        return [location.href, body.getElementsByTagName('*').length, body.textContent.length].join('|');
    }"""
    _REPEAT_SOURCE = """() => {
        if (!document.documentElement) return null;
        const snapshot = document.documentElement.cloneNode(true);
        const live = document.querySelectorAll('input, textarea, option');
        snapshot.querySelectorAll('input, textarea, option').forEach((copy, index) => {
            const control = live[index];
            if (!control) return;
            if (control.tagName === 'OPTION') {
                copy.toggleAttribute('selected', control.selected);
            } else if (control.tagName === 'TEXTAREA') {
                copy.textContent = control.value;
            } else if (control.type === 'checkbox' || control.type === 'radio') {
                copy.toggleAttribute('checked', control.checked);
            } else if (control.type === 'password' || control.type === 'file') {
                copy.removeAttribute('value');
            } else {
                copy.setAttribute('value', control.value);
            }
        });
        return snapshot.outerHTML;
    }"""

    _CAPABILITIES = frozenset({
        "action_timeout_ms", "app", "args", "background", "browser", "channel", "connect_timeout_ms", "context", "device",
        "element_timeout_ms", "env", "headers", "headless", "navigation_timeout_ms", "navigation_wait_until",
        "protocol", "settle_timeout_ms", "storage_state", "trace_on_failure", "user_data_dir", "viewport",
    })

    # Playwright's device profiles by name, read from its driver the first time one is needed before a launch.
    _DEVICES: dict | None = None

    _CLOSED_SESSION_MARKERS = ("has been closed", "target closed", "target crashed")

    # WebKit rejects "clipboard-write" (the whole context fails), and lets a page write without it.
    _CLIPBOARD_PERMISSIONS = {"chromium": ["clipboard-read", "clipboard-write"], "webkit": ["clipboard-read"]}
    _CLIPBOARD_METHODS = frozenset({"get_clipboard_text", "set_clipboard_text"})
    _CLIPBOARD_CLEAR_URL = "https://clipboard.optics.invalid/"
    _CLIPBOARD_CLEAR_TIMEOUT_S = 5
    _CLIPBOARD_JS = """async ([write, text]) => {
        if (!window.isSecureContext) return {error: "insecure"};
        try {
            if (write) { await navigator.clipboard.writeText(text); return {}; }
            return {text: await navigator.clipboard.readText()};
        } catch (e) { return {error: `${e.name}: ${e.message}`}; }
    }"""

    @staticmethod
    def is_dead_session_error(exc: BaseException) -> bool:
        if not isinstance(exc, PlaywrightError):
            return False
        message = str(exc).lower()
        return any(marker in message for marker in Playwright._CLOSED_SESSION_MARKERS)

    def __init__(self, config: dict, event_sdk: Optional[EventSDK] = None):
        self.config = config or {}
        self.event_sdk = event_sdk
        for flag in ("trace_on_failure", "background"):
            if not isinstance(self._setting(flag, False), bool):
                raise OpticsError(Code.E0501, message=f"{flag} must be true or false.")
        if self._setting("profile", None):
            raise OpticsError(Code.E0501, message=PROFILE_MOVED, hint=PROFILE_MIGRATION_HINT)

        self._pw = None
        self._browser = None
        self._context = None
        self._held_session = False
        self._local_user_agent: str | None = None
        self.page: Optional[Page] = None
        self._touch = False
        self._electron: ElectronApp | None = None
        self._behind: Behind | None = None
        self._dialog_answer: tuple[bool, str | None] = (False, None)
        self._dialog_message: str | None = None
        self._downloads: list[Download] = []
        self._repeat_requests: dict[Request, Frame] | None = None
        self._trace_output: pathlib.Path | None = None
        self._trace_dir: pathlib.Path | None = None
        self._tracing = False
        self._network = NetworkCapture()
        self._mocks: dict[str, dict[str, Any]] = {}
        self._started: WeakKeyDictionary[Request, RequestStart] = WeakKeyDictionary()
        self._responses: WeakKeyDictionary[Request, Any] = WeakKeyDictionary()
        self._response_bodies: WeakKeyDictionary[Request, asyncio.Task[bytes | None]] = WeakKeyDictionary()
        self._captured_bodies: WeakKeyDictionary[Page, deque[tuple[tuple[str, str, int], bytes]]] = WeakKeyDictionary()
        self._clipboard_origins: set[str] = set()
        self._clipboard_used = False
        self._logs, self._main_logs = SessionLog(), SessionLog()
        self._network_guard: BrowserNetworkGuard | None = None
        self._blocked_navigation: str | None = None

        internal_logger.info("[Playwright] Driver initialized")

    def _setting(self, key, default):
        """Driver setting from ``capabilities`` or the top level of the driver entry."""
        capabilities = self.config.get("capabilities") or {}
        if key in capabilities:
            return capabilities[key]
        return self.config.get(key, default)

    def element_timeout_s(self) -> float:
        return int(self._setting("element_timeout_ms", self.DEFAULT_ELEMENT_TIMEOUT_MS)) / 1000

    def _navigation_timeout_ms(self) -> int:
        return int(self._setting("navigation_timeout_ms", self.DEFAULT_NAVIGATION_TIMEOUT_MS))

    def _action_timeout_s(self) -> float:
        return int(self._setting("action_timeout_ms", self.DEFAULT_ACTION_TIMEOUT_MS)) / 1000

    def _connect_timeout_ms(self) -> int:
        return int(self._setting("connect_timeout_ms", self.DEFAULT_CONNECT_TIMEOUT_MS))

    def _call_budget_s(self, operation_timeout_s: float) -> float:
        return operation_timeout_s + self._action_timeout_s()

    def _launch_budget_s(self) -> float:
        connect_s = self._connect_timeout_ms() / 1000
        budget_s = self._call_budget_s(connect_s + self._navigation_timeout_ms() / 1000)
        if self._headless_chromium() and not self._setting("channel", None):
            # A stalled new headless uses one connect, then up to half an action to close, before the shell starts.
            budget_s += connect_s + self._action_timeout_s() / 2
        return budget_s

    def run(self, coro, timeout_s: float | None = None):
        """Run a Playwright coroutine on the shared loop, bounded by ``timeout_s`` or ``action_timeout_ms``."""
        return run_async(coro, timeout=self._action_timeout_s() if timeout_s is None else timeout_s)

    def _settle_timeout_s(self) -> float:
        return int(self._setting("settle_timeout_ms", self.DEFAULT_SETTLE_TIMEOUT_MS)) / 1000

    def wait_for_page_settled(self) -> None:
        """Wait up to ``settle_timeout_ms`` until navigation and DOM mutations stop; capping out is not an error.

        ``goto`` returns at ``domcontentloaded`` before SPAs render or redirect, unlike Appium idle and Selenium ``get``.
        """
        budget_s = self._settle_timeout_s()
        if budget_s <= 0 or self.page is None:
            return
        self.run(self._wait_for_page_settled_async(budget_s), timeout_s=self._call_budget_s(budget_s))

    async def _wait_for_page_settled_async(self, budget_s: float) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + budget_s
        last: str | None = None
        stable_since = loop.time()
        while loop.time() < deadline:
            try:
                current = await self.page.evaluate(self._DOM_FINGERPRINT_SCRIPT)
            except PlaywrightError:
                # The document is being replaced; there is nothing stable to read yet.
                current = None
            now = loop.time()
            if current is None or current != last:
                last, stable_since = current, now
            elif now - stable_since >= self.SETTLE_QUIET_S:
                return
            await asyncio.sleep(self.SETTLE_POLL_S)
        internal_logger.debug("[Playwright] Page still changing after %.1fs; reading it anyway", budget_s)

    def connect(self) -> None:
        self.launch_app()

    def validate_case_isolation(self) -> None:
        persistent = next((key for key in ("app", "profile", "user_data_dir") if self._setting(key, None)), None)
        if setting := ("url" if self.config.get("url") else persistent):
            raise OpticsError(
                Code.E0501, f"case_isolation needs a locally launched, nonpersistent Playwright browser (remove {setting}).",
            )

    def start_isolated_case(self) -> None:
        budget = self._launch_budget_s() + self._action_timeout_s() + self.TRACE_EXPORT_TIMEOUT_S
        self.run(self._start_isolated_case(), timeout_s=budget)

    async def _start_isolated_case(self) -> None:
        self._dialog_answer = (False, None)
        self._dialog_message = None
        try:
            if self._browser is None or not self._browser.is_connected():
                await self._end_session()
                await self._start_browser()
                return
            if self._context is not None:
                await self._clear_session_clipboard()
                await self._stop_failure_trace(keep=True)
                self.page = None
                await asyncio.wait_for(self._context.close(), self._action_timeout_s() / 2)
            self._reset_context_state()
            self._logs, self._main_logs = SessionLog(), SessionLog()
            await self._open_new_context(self._local_user_agent)
            await self._configure_context()
        except BaseException:
            await self._cleanup_resources()
            raise

    @network_action
    def launch_app(self, app_identifier=None, app_activity=None, event_name=None):
        """Open the browser, or navigate the one already open."""
        timeout_s = self._launch_budget_s()
        if self._trace_output is not None:
            timeout_s += self.TRACE_EXPORT_TIMEOUT_S
        return self.run(
            self._launch_app_async(app_identifier, event_name=event_name),
            timeout_s=timeout_s,
        )

    async def _launch_app_async(self, app_identifier, event_name):
        started_browser = False
        try:
            if self.page is None or self.page.is_closed():
                await self._end_session()
                started_browser = True
                with restarting(self._held_session):
                    await self._start_browser()

            if app_identifier:
                internal_logger.debug("[Playwright] Navigating to %s", app_identifier)
                await self._navigate_to(app_identifier)

            if event_name and self.event_sdk:
                self.event_sdk.capture_event(event_name)

            internal_logger.info("[Playwright] Application launched")
            return "PLAYWRIGHT_SESSION"

        except (asyncio.CancelledError, OpticsError):
            if started_browser:
                await self._cleanup_resources()
            raise
        except Exception as e:
            if started_browser:
                await self._cleanup_resources()
            internal_logger.debug("[Playwright] Launch failed", exc_info=True)
            raise OpticsError(Code.E0102, str(e), cause=e)

    async def _start_browser(self):
        # A new browser starts a new log: Launch App after Close And Terminate App reuses this driver.
        self._logs, self._main_logs = SessionLog(), SessionLog()
        unknown = sorted(set(self.config.get("capabilities") or {}) - self._CAPABILITIES)
        if unknown:
            internal_logger.warning("[Playwright] Ignoring capabilities it does not use: %s", ", ".join(unknown))
        remote = self._remote()
        user_data = self._setting("user_data_dir", None)
        if remote and user_data:
            raise OpticsError(Code.E0501, "user_data_dir applies to a browser Optics launches, not to a remote one in url")
        await self._start_background(remote)
        self._pw = await async_playwright().start()
        browser_type = getattr(self._pw, self._setting("browser", "chromium"))
        if self._setting("app", None):
            await self._open_electron(browser_type)
        elif remote:
            await self._open_remote(browser_type, remote)
        elif user_data:
            await self._open_persistent(browser_type)
        else:
            internal_logger.info("[Playwright] Launching browser")
            self._local_user_agent = await self._launch_browser(browser_type)
            await self._open_new_context(self._local_user_agent)
        await self._started_behind()
        await self._configure_context()
        self._held_session = True

    async def _start_background(self, remote: Optional[RemoteBrowser]) -> None:
        """Set up background mode, or refuse it where it is not measured; a browser with no window needs none."""
        self._behind = None
        app = self._setting("app", None)
        if not self._setting("background", False) or (self._setting("headless", False) and not (remote or app)):
            return
        if self._setting("browser", "chromium") != "chromium":
            raise OpticsError(Code.E0501, "background: true is for Chromium and Electron apps")
        if not remote and sys.platform != "darwin":
            raise OpticsError(Code.E0501, "background: true keeps a browser or an Electron app that Optics starts behind on macOS only")
        self._behind = await Behind.start(local=not remote)

    async def _started_behind(self) -> None:
        if self._behind:
            await self._behind.started(self._context, self._electron.pid if self._electron else None)
            execution_logger.info(self._behind.note())

    async def _bring_to_front(self) -> None:
        """Bring the page in use to the front of its window, except in background mode, where Optics keeps the window behind."""
        if self._behind is None:
            await self.page.bring_to_front()

    async def _new_page(self) -> Page:
        """A new page; in background mode it opens behind the window in front."""
        if self._behind is None:
            return await self._context.new_page()
        return await self._behind.new_page(self._context)

    def session_notes(self) -> list[str]:
        return [self._behind.note()] if self._behind else []

    async def _configure_context(self) -> None:
        self._context.set_default_timeout(self.element_timeout_s() * 1000)
        if self._is_remote_caller():
            await self._context.route("**/*", self._guard_remote_route)
        await self._allow_page_copies()
        await self._record_streams()
        await self._record_response_bodies()
        self._follow_pages()
        await self._start_failure_trace()

    def _session_config(self) -> Any:
        return getattr(getattr(self.event_sdk, "config_handler", None), "config", None)

    def _is_remote_caller(self) -> bool:
        return getattr(self._session_config(), "remote_caller", False) is True

    def _blocked_message(self) -> str | None:
        return self._blocked_navigation or (self._network_guard.last_blocked if self._network_guard else None)

    def _record_blocked_navigation(self, route, message: str) -> None:
        if self.page is not None and route.request.is_navigation_request() and route.request.frame == self.page.main_frame:
            self._blocked_navigation = message

    async def _guard_remote_route(self, route) -> None:
        """Abort private/local navigations, iframes and subresources in remote sessions."""
        url = route.request.url
        if url == self._CLIPBOARD_CLEAR_URL or url.lower() == "about:blank" or url.startswith(("data:", "blob:")):
            await route.continue_()
            return
        config = self._session_config()
        try:
            refuse_local_resource(config, url)
            await asyncio.to_thread(refuse_private_navigation, config, url)
        except OpticsError as exc:
            self._record_blocked_navigation(route, exc.message)
            await route.abort("blockedbyclient")
            return
        if self._network_guard is None and route.request.is_navigation_request():
            await self._guard_unguarded_redirect(route, url, config)
            return
        await route.continue_()

    async def _guard_unguarded_redirect(self, route, url: str, config: Any) -> None:
        """For WebKit and remote CDP/WS contexts without the SOCKS5 guard, verify 3xx redirect targets before fulfilling."""
        try:
            response = await route.fetch(max_redirects=0, timeout=self._navigation_timeout_ms())
        except PlaywrightError:
            await route.abort("failed")
            return
        try:
            location = response.headers.get("location") if 300 <= response.status < 400 else None
            if location:
                target = urljoin(url, location)
                try:
                    refuse_local_resource(config, target)
                    await asyncio.to_thread(refuse_private_navigation, config, target)
                except OpticsError as exc:
                    self._record_blocked_navigation(route, exc.message)
                    await route.abort("blockedbyclient")
                    return
            await route.fulfill(response=response)
        finally:
            with contextlib.suppress(PlaywrightError):
                await response.dispose()

    async def _allow_page_copies(self):
        """Grant ``clipboard-write`` on headless Chromium only, which refuses page-initiated copies on click.

        Headed/Electron/remote sessions share the host clipboard and must not let pages overwrite it or bypass ``refuse_host_clipboard``.
        """
        if self._setting("browser", "chromium") != "chromium" or self.uses_host_clipboard():
            return
        try:
            await self._context.grant_permissions(["clipboard-write"])
        except PlaywrightError as e:
            internal_logger.warning("[Playwright] The browser kept pages from copying to the clipboard: %s", e)

    async def _record_streams(self):
        """Report server-sent events from pages that load from now on; an already-open page reports after its next navigation."""
        try:
            await self._context.expose_binding(self._STREAM_BINDING, self._on_stream_event)
            await self._context.add_init_script(self._STREAM_RECORDER)
            self._network.record_events()
        except PlaywrightError as e:
            internal_logger.debug("[Playwright] Server-sent events are not recorded: %s", e)

    def _on_stream_event(self, source, event):
        """Queue the event the recorder reports; it trusts what the page under test passes to ``__opticsStreamEvent``."""
        page = source.get("page") if isinstance(source, dict) else getattr(source, "page", None)
        if page is None or not isinstance(event, dict):
            return
        self._network.event_received(
            page, str(event.get("url", "")), str(event.get("event", "message")),
            str(event.get("data", "")), str(event.get("id", "")),
        )

    async def _record_response_bodies(self) -> None:
        """Capture fetch/XHR response bodies in-page without pausing headers, as a fallback if navigation evicts CDP's copy."""
        try:
            await self._context.expose_binding(self._BODY_BINDING, self._on_response_body)
            await self._context.add_init_script(self._RESPONSE_BODY_RECORDER)
        except PlaywrightError as e:
            internal_logger.debug("[Playwright] In-page response body capture is not enabled: %s", e)

    def _on_response_body(self, source, event) -> None:
        page = source.get("page") if isinstance(source, dict) else getattr(source, "page", None)
        if page is None or not isinstance(event, dict):
            return
        method = event.get("method")
        url = event.get("url")
        status = event.get("status")
        encoded = event.get("body")
        if not (
            isinstance(method, str) and isinstance(url, str)
            and isinstance(status, int) and not isinstance(status, bool)
            and isinstance(encoded, str)
        ):
            return
        try:
            body = b64decode(encoded, validate=True)
        except ValueError:
            return
        if len(body) > BODY_LIMIT:
            return
        entries = self._captured_bodies.setdefault(page, deque(maxlen=200))
        entries.append(((method.upper(), url, status), body))

    def _take_captured_body(self, page: Page | None, response, *, expected: bytes | None = None) -> bytes | None:
        if page is None:
            return None
        entries = self._captured_bodies.get(page)
        if not entries:
            return None
        target = (response.request.method.upper(), response.url, response.status)
        for index, (key, body) in enumerate(entries):
            if key == target and (expected is None or body == expected):
                del entries[index]
                return body
        return None

    def _follow_pages(self):
        """Keep ``self.page`` on the tab in front: a tab or popup the page opens, and its opener once it closes."""
        self._context.on("page", self._on_page_opened)
        # On the context, not each page: a popup logs while it loads, before _on_page_opened runs.
        self._context.on("console", self._on_console)
        self._context.on("weberror", self._on_web_error)
        for page in self._context.pages:
            self._watch(page)
        if self._repeat_requests is not None:
            self._context.on("request", self._repeat_request_started)
            self._context.on("requestfinished", self._repeat_request_ended)
            self._context.on("requestfailed", self._repeat_request_ended)

    def _on_page_opened(self, page: Page):
        self._watch(page)
        self.page = page
        if self._behind:
            self._behind.watch(WINDOW_WATCH_S)

    def _watch(self, page: Page):
        page.on("close", self._on_page_closed)
        page.on("dialog", self._on_dialog)
        page.on("download", self._on_download)
        self._watch_repeat_page(page)
        self._network.open_scope(page)
        page.on("request", lambda request: self._on_request(page, request))
        page.on("response", self._on_response)
        page.on("requestfinished", self._on_request_finished)
        page.on("requestfailed", self._on_request_failed)

    def _on_download(self, download: Download):
        self._downloads.append(download)

    def _on_request(self, page: Page, request: Request):
        if request.resource_type in self._CAPTURED_RESOURCES:
            self._started[request] = self._network.request_started(page)

    def _on_response(self, response):
        request = response.request
        if request in self._started:
            self._responses[request] = response

    def _start_response_body(self, page: Page | None, response) -> asyncio.Task[bytes | None]:
        return asyncio.Task(
            self._read_response_body(page, response),
            loop=asyncio.get_running_loop(),
            eager_start=True,
        )

    async def _read_response_body(self, page: Page | None, response) -> bytes | None:
        try:
            if body_skip_reason(response.headers, redirected=response.request.redirected_to is not None):
                return None
            raw = await response.body()
            self._take_captured_body(page, response, expected=raw)
            return raw
        except PlaywrightError:
            # A navigation may have evicted CDP's body; use the in-page copy captured before navigation.
            return self._take_captured_body(page, response)

    def _on_request_failed(self, request: Request):
        self._started.pop(request, None)
        self._forget_response(request)

    def _forget_response(self, request: Request):
        self._responses.pop(request, None)
        self._cancel_response_body(self._response_bodies.pop(request, None))

    @staticmethod
    def _cancel_response_body(task: asyncio.Task[bytes | None] | None) -> None:
        if task is not None and not task.done():
            task.cancel()

    def _on_request_finished(self, request: Request):
        # A finished request is the earliest point the body is safe to read; start the read before the
        # connection delivers the next event, which can be the navigation that evicts it.
        asyncio.Task(
            self._on_request_finished_async(request),
            loop=asyncio.get_running_loop(),
            eager_start=True,
        )

    async def _on_request_finished_async(self, request: Request):
        start = self._started.pop(request, None)
        response = self._responses.pop(request, None)
        if start is None:
            return
        page = start.scope if isinstance(start.scope, Page) else None
        body = (
            self._start_response_body(page, response)
            if response is not None
            else self._response_bodies.pop(request, None)
        )
        try:
            await self._network.request_finished(
                start, lambda: self._describe_response(request, response, body)
            )
        except PlaywrightError:
            internal_logger.debug("[Playwright] A completed response was unavailable")
        finally:
            self._cancel_response_body(body)

    @staticmethod
    async def _describe_response(request: Request, response, body) -> RawResponse | None:
        response = response or await request.response()
        if response is None:
            return None

        async def read() -> bytes | None:
            if body is not None:
                try:
                    return await body
                except PlaywrightError:
                    return None
            try:
                return await response.body()
            except PlaywrightError:
                return None

        return RawResponse(
            response.url, request.method, response.status,
            await response.all_headers(), read, request.redirected_to is not None,
        )

    def _on_console(self, message: ConsoleMessage):
        self._logs.add([log_record("console", _CONSOLE_LEVELS.get(message.type, "info"), message.text)])

    def _on_web_error(self, web_error: WebError):
        self._logs.add([log_record("pageerror", "error", web_error.error.stack or web_error.error.message)])

    async def _on_dialog(self, dialog: Dialog):
        accept, text = self._dialog_answer
        # Dismissing "leave the page?" would keep a page open that a step closes.
        accept = accept or dialog.type == "beforeunload"
        self._dialog_message = dialog.message
        internal_logger.info("[Playwright] %s %s dialog: %s", "Accepting" if accept else "Dismissing", dialog.type, dialog.message)
        try:
            await (dialog.accept(text) if accept else dialog.dismiss())
        except PlaywrightError as e:
            internal_logger.debug("[Playwright] The dialog closed before it was answered: %s", e)

    def enable_repeat_observation(self) -> None:
        self._repeat_requests = {}

    def _watch_repeat_page(self, page: Page) -> None:
        if self._repeat_requests is not None:
            page.on("framenavigated", self._clear_frame_requests)
            page.on("framedetached", self._clear_frame_requests)

    def _repeat_request_started(self, request: Request) -> None:
        try:
            frame = request.frame
        except PlaywrightError:
            # Service workers and some requests that create a frame have no attributable page.
            return
        self._repeat_requests[request] = frame

    def _repeat_request_ended(self, request: Request) -> None:
        self._repeat_requests.pop(request, None)

    def _clear_frame_requests(self, frame: Frame) -> None:
        for request, owner in tuple(self._repeat_requests.items()):
            if owner is frame and not request.is_navigation_request():
                self._repeat_request_ended(request)

    def observe_repeat_step(self) -> StepObservation | None:
        if self.page is None or self.page.is_closed():
            return None
        return self.run(self._observe_repeat_page(self.page), timeout_s=self.element_timeout_s())

    async def _observe_repeat_page(self, page: Page) -> StepObservation:
        pending = Counter(request.resource_type for request, frame in (self._repeat_requests or {}).items() if frame.page is page)
        return StepObservation("playwright_html", await page.evaluate(self._REPEAT_SOURCE), dict(pending))

    async def _on_page_closed(self, page: Page):
        if self._repeat_requests is not None:
            for request, frame in tuple(self._repeat_requests.items()):
                if frame.page is page:
                    self._repeat_request_ended(request)
        self._network.close_scope(page)
        self._captured_bodies.pop(page, None)
        for request, start in list(self._started.items()):
            if start.scope is page:
                self._started.pop(request, None)
                self._forget_response(request)
        if page is not self.page or self._context is None:
            return
        open_pages = [p for p in self._context.pages if not p.is_closed()]
        if not open_pages:
            return
        opener = await page.opener()
        self.page = opener if opener in open_pages else open_pages[-1]
        await self._bring_to_front()

    def _launch_options(self) -> dict:
        channel = self._setting("channel", None)
        # Playwright's own launch timeout (180 s) outlasts the launch budget, so a stuck start would never fail here.
        options = {"timeout": self._connect_timeout_ms(), **({"channel": channel} if channel else {})}
        if self._setting("browser", "chromium") != "chromium":
            return options
        # Sites block a browser that reports navigator.webdriver; Playwright's own MCP hides it the same way.
        return options | {
            "args": ["--disable-blink-features=AutomationControlled"], "ignore_default_args": ["--enable-automation"],
        }

    async def _open_persistent(self, browser_type):
        """Launch with an explicit ``user_data_dir`` directory."""
        if self._setting("storage_state", None):
            raise OpticsError(Code.E0501, "storage_state applies to a new context; user_data_dir has its own")
        options = self._launch_options()
        user_data = self._setting("user_data_dir", None)
        internal_logger.info("[Playwright] Launching browser with a user data directory")
        self._context = await browser_type.launch_persistent_context(
            str(pathlib.Path(user_data).expanduser()), headless=self._setting("headless", False),
            **options, **self._context_options(),
        )
        pages = self._context.pages
        self.page = pages[0] if pages else await self._new_page()

    async def _open_electron(self, browser_type):
        """Start the Electron app in ``app`` and drive its windows over CDP."""
        clash = next((k for k in ("url", "device", "storage_state", "channel") if self._setting(k, None)), None)
        if clash:
            raise OpticsError(Code.E0501, f"{clash} applies to a browser, not to the Electron app in app")
        if self._setting("browser", "chromium") != "chromium":
            raise OpticsError(Code.E0501, "An Electron app is Chromium; set browser: chromium or leave it out")
        user_data = self._setting("user_data_dir", None)
        self._electron = ElectronApp(
            self._project_file(self._setting("app", None)), [*(self._setting("args", None) or []), *(DRAW_COVERED if self._behind else [])],
            dict(self._setting("env", None) or {}), self._project_file(user_data) if user_data else None,
        )
        deadline = time.monotonic() + self._connect_timeout_ms() / 1000
        endpoint = await asyncio.to_thread(self._electron.start, deadline)
        self._browser = await browser_type.connect_over_cdp(endpoint, timeout=self._left_ms(deadline))
        self._context = self._browser.contexts[0]
        pages = self._context.pages
        self.page = pages[0] if pages else await self._context.wait_for_event("page", timeout=self._left_ms(deadline))

    @staticmethod
    def _left_ms(deadline: float) -> float:
        return max(1.0, (deadline - time.monotonic()) * 1000)

    def _project_file(self, value: str) -> pathlib.Path:
        """A path from config.yaml, from the project folder when it is relative."""
        try:
            project = self.event_sdk.config_handler.config.project_path or ""
        except AttributeError:
            project = ""
        return pathlib.Path(project, pathlib.Path(str(value)).expanduser())

    def _context_options(self) -> dict:
        options = {"viewport": {"width": 1280, "height": 800}}
        device = self._setting("device", None)
        if device:
            if device not in self._pw.devices:
                raise OpticsError(Code.E0501, f"Unknown device {device!r}: use a Playwright device name such as 'iPhone 15' or 'Pixel 7'")
            options = {k: v for k, v in self._pw.devices[device].items() if k != "default_browser_type"}
        if self._setting("viewport", None):
            options["viewport"] = self._setting("viewport", None)
        self._touch = bool(options.get("has_touch"))
        return options

    def _headless_chromium(self) -> bool:
        return bool(self._setting("headless", False)) and self._setting("browser", "chromium") == "chromium"

    async def _attach_network_guard(self, options: dict) -> dict:
        """Route locally-launched remote Chromium/Firefox traffic through a SOCKS5 guard so redirects and DNS rebinding cannot reach private hosts."""
        browser_name = self._setting("browser", "chromium")
        if not self._is_remote_caller() or browser_name not in ("chromium", "firefox"):
            return options
        if self._network_guard is None:
            self._network_guard = BrowserNetworkGuard()
            await self._network_guard.start()
        guarded = dict(options)
        guarded["proxy"] = {"server": self._network_guard.server_url}
        if browser_name == "chromium":
            guarded["args"] = [*guarded.get("args", []), "--proxy-bypass-list=<-loopback>"]
        else:
            prefs = dict(guarded.get("firefox_user_prefs") or {})
            prefs["network.proxy.allow_hijacking_localhost"] = True
            guarded["firefox_user_prefs"] = prefs
        return guarded

    async def _launch_browser(self, browser_type) -> Optional[str]:
        """Launch the browser; return the user agent its contexts take, or None to keep its own.

        Headless Chromium runs as new headless, whose client hints do not say HeadlessChrome, when it shows a page
        within ``connect_timeout_ms``; on macOS it at times starts and never answers, so the headless shell runs then.
        """
        options = await self._attach_network_guard(self._launch_options())
        if not self._headless_chromium():
            self._browser = await browser_type.launch(headless=self._setting("headless", False), **options)
            return None
        if "channel" not in options:
            try:
                return await self._start_headless(browser_type, options | {"channel": "chromium"})
            except (PlaywrightError, OpticsError) as e:
                browser, self._browser = self._browser, None
                await self._close_browser(browser)
                internal_logger.warning("[Playwright] New headless Chromium did not start, so the headless shell runs instead: %s", plain(e))
        return await self._start_headless(browser_type, options)

    async def _start_headless(self, browser_type, options: dict) -> Optional[str]:
        """Launch headless Chromium and read its user agent, within ``connect_timeout_ms``."""
        timeout_s = self._connect_timeout_ms() / 1000

        async def start():
            self._browser = await browser_type.launch(headless=True, **options)
            return await self._unmasked_user_agent()

        try:
            return await asyncio.wait_for(start(), timeout_s)
        except TimeoutError:
            raise OpticsError(Code.E0102, f"Headless Chromium showed no page within {timeout_s:g}s") from None

    async def _open_new_context(self, user_agent: Optional[str] = None):
        options = self._context_options()
        if self._setting("storage_state", None):
            options["storage_state"] = self._storage_state()
        if user_agent and "user_agent" not in options:
            options["user_agent"] = user_agent
        if self._behind:
            self._context = await self._behind.new_context(self._browser, lambda: self._browser.new_context(**options))
        else:
            self._context = await self._browser.new_context(**options)
        self.page = await self._new_page()

    async def _unmasked_user_agent(self) -> Optional[str]:
        """The browser's own user agent with "Headless" taken out of its name, or None when it never had it."""
        # No close on failure: a probe that fails takes its browser down with it, and a close would wait on a stuck one.
        probe = await self._browser.new_context()
        agent = await (await probe.new_page()).evaluate("navigator.userAgent")
        await probe.close()
        return agent.replace("HeadlessChrome", "Chrome") if "HeadlessChrome" in agent else None

    def _storage_state(self) -> dict:
        """The ``storage_state`` setting: a state object, or a file path read from the project folder."""
        state = self._setting("storage_state", None)
        if isinstance(state, str):
            path = self._project_file(state)
            try:
                state = json.loads(path.read_text())
            except (OSError, json.JSONDecodeError) as e:
                raise OpticsError(Code.E0501, f"storage_state must be a state file saved by Playwright: {e}") from None
        if not isinstance(state, dict):
            raise OpticsError(Code.E0501, "storage_state must be a state object or the path of a state file saved by Playwright")
        # A profile export carries cookies partitioned under an extension, which Chromium refuses to set.
        cookies = [c for c in state.get("cookies", []) if not str(c.get("partitionKey", "")).startswith("chrome-extension://")]
        return {**state, "cookies": cookies}

    def _remote(self) -> RemoteBrowser | None:
        """The remote browser to connect to, or None to launch locally."""
        if not self.config.get("url"):
            return None
        remote = RemoteBrowser(
            self.config["url"],
            self._setting("headers", None) or {},
            self._setting("protocol", "cdp"),
            self._setting("context", "new"),
        )
        if remote.protocol not in self._CONNECT_METHODS:
            raise OpticsError(Code.E0501, f"protocol must be one of {sorted(self._CONNECT_METHODS)}, not {remote.protocol!r}")
        if remote.protocol == "cdp" and self._setting("browser", "chromium") != "chromium":
            raise OpticsError(Code.E0501, 'protocol "cdp" reaches Chromium-based browsers only; set browser: chromium')
        if remote.context not in ("new", "existing"):
            raise OpticsError(Code.E0501, f'context must be "new" or "existing", not {remote.context!r}')
        if remote.context == "existing":
            for key in ("device", "storage_state"):
                if self._setting(key, None):
                    raise OpticsError(Code.E0501, f'{key} applies to a new context; it cannot change the browser\'s own (context: existing)')
        return remote

    async def _remote_endpoint(self, config: Any, remote: RemoteBrowser) -> str:
        if remote.protocol == "cdp":
            return await asyncio.to_thread(
                resolve_remote_cdp_url, config, remote.url, remote.expanded_headers(), self._connect_timeout_ms() / 1000
            )
        await asyncio.to_thread(refuse_private_driver_url, config, self.NAME, remote.url, allow_ws=True)
        return remote.url

    async def _open_remote(self, browser_type, remote: RemoteBrowser):
        internal_logger.info(
            "[Playwright] Connecting to remote browser at %s over %s", utils.redact_url(remote.url), remote.protocol
        )
        config = getattr(getattr(self.event_sdk, "config_handler", None), "config", None)
        is_remote = getattr(config, "remote_caller", False) is True
        connect = getattr(browser_type, self._CONNECT_METHODS[remote.protocol])
        # Expanded values are never bound to a local: tracebacks can be logged with locals.
        # Any Playwright error from here on can repeat the endpoint, not only connect's.
        try:
            if is_remote:
                endpoint = await self._remote_endpoint(config, remote)
                self._browser = await connect(
                    endpoint, headers=remote.expanded_headers(), timeout=self._connect_timeout_ms()
                )
            else:
                self._browser = await connect(
                    expand_env(remote.url), headers=remote.expanded_headers(), timeout=self._connect_timeout_ms()
                )
            if remote.context == "existing" and self._browser.contexts:
                self._context = self._browser.contexts[0]
                pages = self._context.pages
                self.page = pages[0] if pages else await self._new_page()
                # A tab the browser never activated draws no frames, so screenshots of it time out.
                await self._bring_to_front()
            else:
                await self._open_new_context()
            return
        except PlaywrightError as e:
            message = remote.mask(str(e))
            if is_remote:
                internal_logger.debug("[Playwright] Remote connect failed: %s", message)
                raise OpticsError(
                    Code.E0102, "Playwright could not connect to the remote browser; check the server logs for details."
                ) from None
        raise OpticsError(Code.E0102, message)

    async def _launch_other_app_async(self, app_name: str, event_name=None):
        """Open ``app_name`` in a new tab of the existing browser context."""
        try:
            if self._context is None:
                internal_logger.info("[Playwright] No existing context, initializing browser")
                await self._launch_app_async(None, event_name=event_name)

            internal_logger.debug("[Playwright] Creating new tab for %s", app_name)
            self.page = await self._new_page()

            if app_name:
                internal_logger.debug("[Playwright] Navigating to %s", app_name)
                await self._navigate_to(app_name)

            if event_name and self.event_sdk:
                self.event_sdk.capture_event(event_name)

            internal_logger.info("[Playwright] Launched other app in new tab")

        except OpticsError:
            raise
        except Exception as e:
            internal_logger.debug("[Playwright] Failed to launch other app: %s", e, exc_info=True)
            raise OpticsError(Code.E0102, str(e), cause=e)

    @network_action
    def launch_other_app(self, app_name: str, event_name=None):
        return self.run(
            self._launch_other_app_async(app_name, event_name=event_name),
            timeout_s=self._launch_budget_s(),
        )

    async def _navigate_to(self, url: str):
        """Navigate to ``url``; warn and continue if navigation times out after the URL is already reached."""
        if not self.page:
            raise OpticsError(Code.E0102, self.PAGE_NOT_INITIALIZED_MSG)

        timeout_ms = self._navigation_timeout_ms()
        wait_until = self._setting("navigation_wait_until", "domcontentloaded")
        self._blocked_navigation = None
        if self._network_guard is not None:
            self._network_guard.last_blocked = None

        try:
            await self.page.goto(url, timeout=timeout_ms, wait_until=wait_until)
        except PlaywrightTimeoutError as e:
            if blocked := self._blocked_message():
                raise OpticsError(Code.E0501, blocked) from None
            current_url = self.page.url or ""
            if current_url and url in current_url:
                internal_logger.warning(
                    "[Playwright] Navigation timed out (wait_until=%s, timeout_ms=%s) "
                    "but page URL is already set. Continuing.",
                    wait_until,
                    timeout_ms,
                )
                return
            raise OpticsError(Code.E0102, str(e), cause=e)
        except PlaywrightError:
            if blocked := self._blocked_message():
                raise OpticsError(Code.E0501, blocked) from None
            raise

    def window_titles(self) -> list[str]:
        return [title for _, title in self.run(self._titled_pages())]

    @network_action
    def switch_window(self, title: str) -> None:
        self.run(self._switch_window_async(title))

    @network_action
    def close_window(self, title: Optional[str] = None) -> None:
        self.run(self._close_window_async(title))

    async def _titled_pages(self) -> list[tuple[Page, str]]:
        """Each open page with its title, the one in use first."""
        if self._context is None:
            raise OpticsError(Code.E0102, self.PAGE_NOT_INITIALIZED_MSG)
        pages = sorted((p for p in self._context.pages if not p.is_closed()), key=lambda p: p is not self.page)
        return [(page, await page.title()) for page in pages]

    async def _page_titled(self, title: str) -> Page:
        page = next((page for page, t in await self._titled_pages() if t == title), None)
        if page is None:
            raise OpticsError(Code.E0201, f"No window is titled '{title}'")
        return page

    async def _switch_window_async(self, title: str) -> None:
        self.page = await self._page_titled(title)
        await self._bring_to_front()

    async def _close_window_async(self, title: Optional[str]) -> None:
        page = await self._page_titled(title) if title else self.page
        if page is None:
            raise OpticsError(Code.E0102, self.PAGE_NOT_INITIALIZED_MSG)
        await page.close()

    def handle_dialogs(self, accept: bool, text: Optional[str] = None) -> None:
        self._dialog_answer = (accept, text)

    def dialog_message(self) -> Optional[str]:
        return self._dialog_message

    def read_logs(self, since_last_call: bool = False, own_only: bool = False) -> list[LogRecord]:
        # Every line is the session's own unless it adopted a browser, which unscoped_logs reports instead.
        if electron := self._electron:
            self._main_logs.drain(electron.read_main_logs)
        # Main-process lines keep a buffer of their own, so a noisy main process cannot evict renderer errors.
        return sorted([*self._logs.read(since_last_call), *self._main_logs.read(since_last_call)], key=_log_time)

    @network_action
    def upload_files(self, element: Any, paths: list[str]) -> None:
        self.run(self._upload_files_async(element, paths), timeout_s=self._call_budget_s(self.element_timeout_s()))

    async def _upload_files_async(self, element: Any, paths: list[str]) -> None:
        if not isinstance(element, tuple):
            locator = self._as_locator(element)
            if await locator.evaluate(_TAKES_FILES_JS):
                await locator.set_input_files(paths)
                return
        async with self.page.expect_file_chooser(timeout=self.element_timeout_s() * 1000) as chooser:
            await (self._press_at(*element) if isinstance(element, tuple) else locator.click())
        await (await chooser.value).set_files(paths)

    def wait_for_download(self, name: Optional[str], timeout_s: float, folder: str) -> str:
        return self.run(self._wait_for_download_async(name, timeout_s, folder), timeout_s=self._call_budget_s(timeout_s))

    async def _wait_for_download_async(self, name: Optional[str], timeout_s: float, folder: str) -> str:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        wanted = (name or "").casefold()
        while (found := next((d for d in self._downloads if wanted in d.suggested_filename.casefold()), None)) is None:
            if loop.time() >= deadline:
                seen = ", ".join(d.suggested_filename for d in self._downloads) or "none"
                raise OpticsError(Code.E0401, message=f"No download of '{name or 'any file'}' came within {timeout_s:g}s; other downloads: {seen}")
            await asyncio.sleep(self.SETTLE_POLL_S)
        # The page names the file, so only its last part is kept, inside the folder.
        file_name = pathlib.PureWindowsPath(found.suggested_filename).name
        if file_name in ("", ".", ".."):
            self._downloads.remove(found)
            raise OpticsError(Code.E0401, message=f"The download has no usable file name: '{found.suggested_filename}'")
        try:
            failure = await asyncio.wait_for(found.failure(), max(deadline - loop.time(), 0))
        except TimeoutError as e:
            raise OpticsError(Code.E0401, message=f"The download of '{file_name}' did not finish within {timeout_s:g}s") from e
        if failure:
            self._downloads.remove(found)
            raise OpticsError(Code.E0401, message=f"The download of '{file_name}' failed: {failure}")
        target = _unused_path(pathlib.Path(folder, file_name))
        target.parent.mkdir(parents=True, exist_ok=True)
        await found.save_as(target)
        self._downloads.remove(found)
        return str(target)

    def wait_for_response(self, url: str, method: Optional[str], status: Optional[int], timeout_s: float) -> dict[str, Any]:
        if self.page is None:
            raise OpticsError(Code.E0102, self.PAGE_NOT_INITIALIZED_MSG)
        return self.run(self._network.wait(self.page, url, method, status, timeout_s), timeout_s=self._call_budget_s(timeout_s))

    @network_action
    def execute_main_script(self, script: str) -> Any:
        if self._electron is None:
            self._unsupported("execute_main_script")
        return self.run(self._electron.evaluate(script))

    def get_app_version(self) -> str:
        return "get_app_version not supported for Playwright"

    def _normalize_locator(self, element):
        """Prefix raw XPath strings with ``xpath=``; pass existing locators and other selectors through."""
        if not isinstance(element, str):
            return element

        element_type = utils.determine_element_type(element)
        if element_type == "XPath" and not element.lower().startswith("xpath="):
            return f"xpath={element}"

        return element

    @network_action
    def press_element(self, element: str, repeat: int = 1, event_name=None):
        timeout_s = self.element_timeout_s()
        self.run(
            self._press_element_async(element, repeat, timeout_s, event_name=event_name),
            timeout_s=self._call_budget_s(timeout_s * (int(repeat) + 1)),
        )

    @network_action
    def select_option(self, element: Any, option: str, event_name: Optional[str] = None) -> bool:
        return self.run(
            self._select_option_async(element, option, event_name),
            timeout_s=self._call_budget_s(self.element_timeout_s()),
        )

    async def _select_option_async(self, element: Any, option: str, event_name: Optional[str]) -> bool:
        """An HTML select draws its options outside the page, so they cannot be pressed."""
        found = await self._as_locator(element).evaluate_handle(_SELECT_JS)
        try:
            select = found.as_element()
            if select is None:
                return False
            await select.select_option(label=option, timeout=self.element_timeout_s() * 1000)
        except PlaywrightTimeoutError as exc:
            raise OpticsError(Code.E0201, f"Could not select option {option!r} in the native dropdown") from exc
        finally:
            with contextlib.suppress(PlaywrightError):
                await found.dispose()
        if event_name and self.event_sdk:
            self.event_sdk.capture_event(event_name)
        return True

    async def _press_element_async(self, element, repeat, timeout_s, event_name):
        locator = self._as_locator(element)
        timeout_ms = timeout_s * 1000
        zoomed = self._touch and await self._zoom() != 1
        for count in range(int(repeat)):
            with nth_press(count, int(repeat)):
                await self._press_once(locator, timeout_ms, zoomed, first=count == 0)

        if event_name and self.event_sdk:
            self.event_sdk.capture_event(event_name)

    async def _press_once(self, locator, timeout_ms, zoomed, first):
        """One press. The first one raises NotActed when its checks time out, since the page got nothing."""
        try:
            if zoomed:
                # A zoomed tap times out only in its own checks, before it sends the tap.
                return await self._tap_on_screen(locator, timeout_ms)
            press = locator.tap if self._touch else locator.click
            if first:
                # A press that times out may have reached the page; a trial press runs the same checks and sends nothing.
                await press(trial=True, timeout=timeout_ms)
        except PlaywrightTimeoutError as error:
            if first:
                raise _not_pressed(error) from error
            raise
        await press(timeout=timeout_ms)

    def _zoom(self):
        return self.page.evaluate("visualViewport.scale")

    async def _tap_on_screen(self, locator, timeout_ms):
        if self._setting("browser", "chromium") == "webkit":
            return await self._tap_on_zoomed_webkit(locator, timeout_ms)
        # Playwright's tap misses on a page zoomed out to fit a phone, so tap the centre where the screen shows it,
        # after a trial tap has waited for the element to be visible, enabled and not covered.
        await locator.tap(trial=True, timeout=timeout_ms)
        box = await locator.bounding_box(timeout=timeout_ms)
        zoom, left, top = await self.page.evaluate(
            "[visualViewport.scale, visualViewport.offsetLeft, visualViewport.offsetTop]"
        )
        await self._press_at(
            (box["x"] + box["width"] / 2 - left) * zoom, (box["y"] + box["height"] / 2 - top) * zoom
        )

    async def _tap_on_zoomed_webkit(self, locator, timeout_ms):
        # WebKit's trial tap hit-tests the wrong point at this zoom. Hit-test in layout pixels before sending a screen tap.
        deadline = time.monotonic() + timeout_ms / 1000
        reason = None
        try:
            while time.monotonic() < deadline:
                await locator.scroll_into_view_if_needed(timeout=self._left_ms(deadline))
                if await locator.is_enabled(timeout=self._left_ms(deadline)):
                    result = await locator.evaluate("""el => {
                        const rect = el.getBoundingClientRect();
                        const {offsetLeft, offsetTop, width, height, scale} = visualViewport;
                        const left = Math.max(rect.left, offsetLeft);
                        const top = Math.max(rect.top, offsetTop);
                        const right = Math.min(rect.right, offsetLeft + width);
                        const bottom = Math.min(rect.bottom, offsetTop + height);
                        if (right <= left || bottom <= top) {
                            return {reason: "The element is outside the visible viewport."};
                        }
                        // Try the center first, then sample as close as one screen pixel to each edge.
                        const points = (start, end) => {
                            const span = end - start;
                            const inset = Math.min(span / 4, 1 / scale);
                            return new Set([start + span / 2, start + span / 4, end - span / 4, start + inset, end - inset]);
                        };
                        const xs = points(left, right);
                        for (const y of points(top, bottom)) {
                            for (const x of xs) {
                                let hit = el.ownerDocument.elementFromPoint(x, y);
                                while (hit && !el.contains(hit)) {
                                    const nested = hit.shadowRoot?.elementFromPoint(x, y);
                                    hit = nested === hit ? null : nested;
                                }
                                if (hit) {
                                    if (window !== window.top) {
                                        return {framePoint: [(x - rect.left) / rect.width, (y - rect.top) / rect.height]};
                                    }
                                    return {point: [(x - offsetLeft) * scale, (y - offsetTop) * scale]};
                                }
                            }
                        }
                        return {reason: "No tested point can receive a tap. Check for an overlay or pointer-events styling."};
                    }""", timeout=self._left_ms(deadline))
                    point = result.get("point")
                    reason = result.get("reason")
                    if "framePoint" in result:
                        point = await self._webkit_frame_tap_point(locator, result["framePoint"], deadline)
                        reason = "The frame target could not be mapped into the visible viewport."
                    if point is not None:
                        reason = None
                        return await self._press_at(*point)
                else:
                    reason = "The element is disabled."
                await asyncio.sleep(min(0.05, max(0, deadline - time.monotonic())))
        except PlaywrightTimeoutError as error:
            if reason is None:
                raise
            summary, newline, details = str(error).partition("\n")
            # The run report only shows the first line of browser errors.
            raise PlaywrightTimeoutError(f"{summary} (Last observed state: {reason}){newline}{details}") from error
        raise PlaywrightTimeoutError(f"WebKit tap timed out after {timeout_ms:g}ms. {reason or 'No touch point was found.'}")

    async def _webkit_frame_tap_point(self, locator, frame_point, deadline):
        # Playwright's bounding box is relative to the main frame, even for an element inside an iframe.
        box = await locator.bounding_box(timeout=self._left_ms(deadline))
        if box is None:
            return None
        x = box["x"] + frame_point[0] * box["width"]
        y = box["y"] + frame_point[1] * box["height"]
        return await self.page.evaluate("""([x, y]) => {
            const {offsetLeft, offsetTop, width, height, scale} = visualViewport;
            const dx = x - offsetLeft, dy = y - offsetTop;
            if (dx < 0 || dy < 0 || dx >= width || dy >= height) return null;
            return [dx * scale, dy * scale];
        }""", [x, y])

    async def _press_at(self, x, y):
        # A phone gets touch events; mobile WebKit ignores mouse clicks entirely.
        if not self._touch:
            return await self.page.mouse.click(x, y)
        # Chromium places touches in page pixels, which a zoomed page's screenshot does not use.
        if self._setting("browser", "chromium") == "chromium":
            zoom = await self._zoom()
            x, y = x / zoom, y / zoom
        await self.page.touchscreen.tap(x, y)

    def _scroll_by(self, delta_y, delta_x=0):
        # Mobile WebKit has no mouse wheel.
        if self._touch:
            return self.page.evaluate("([x, y]) => window.scrollBy(x, y)", [delta_x, delta_y])
        return self.page.mouse.wheel(delta_x, delta_y)

    @network_action
    def press_coordinates(self, x: int, y: int, event_name=None):
        self.run(self._press_at(x, y))

    @network_action
    def press_percentage_coordinates(self, px, py, repeat=1, event_name=None):
        self.run(self._press_percentage_async(px, py, repeat))

    async def _viewport(self) -> dict:
        """The page's viewport; a browser's own context, adopted over CDP, emulates none."""
        return self.page.viewport_size or await self.page.evaluate(
            "() => ({width: window.innerWidth, height: window.innerHeight})"
        )

    async def _press_percentage_async(self, px, py, repeat):
        vp = await self._viewport()
        x = int(vp["width"] * px / 100)
        y = int(vp["height"] * py / 100)
        for _ in range(repeat):
            await self._press_at(x, y)

    @network_action
    def press_keycode(self, keycode: str, event_name=None):
        """Press a key by its web name, such as Escape, Enter, ArrowDown or Control+A."""
        self.run(self._press_key(self._web_key(keycode)))

        if event_name and self.event_sdk:
            self.event_sdk.capture_event(event_name)

    @network_action
    def enter_text(self, text, event_name=None):
        self.run(self._type(self.page.keyboard, text))

    @network_action
    def enter_text_using_keyboard(self, text, event_name=None):
        self.run(self._type(self.page.keyboard, text))

    @network_action
    def enter_text_element(self, element: str, text, event_name=None):
        self.run(
            self._enter_text_async(self._as_locator(element), text),
            timeout_s=self._call_budget_s(self.element_timeout_s()),
        )

    async def _enter_text_async(self, locator, text):
        field = await self._field_for(locator)
        if isinstance(text, SpecialKey):
            await field.press(self._key_name(text))
        else:
            await field.fill(utils.strip_sensitive_prefix(str(text)))

    async def _field_for(self, locator):
        """The field a located caption names, so a label or heading locator types into its input."""
        if await locator.evaluate(_IS_FIELD_JS, _FIELD_SELECTOR):
            return locator
        control = (await locator.evaluate_handle(_LABEL_CONTROL_JS)).as_element()
        if control:
            return control
        text = (await locator.inner_text()).strip()
        document = self.page
        if text:
            handle = await locator.element_handle()
            if handle is not None:
                try:
                    document = await handle.owner_frame() or self.page  # the caption's own frame
                finally:
                    await handle.dispose()
        for exact in (True, False) if text else ():
            labelled = document.get_by_label(text, exact=exact)
            if await labelled.count() == 1:
                internal_logger.info(f"'{text}' is not a text field; using the field it labels.")
                return labelled
        nearby = (await locator.evaluate_handle(_NEARBY_FIELD_JS, _FIELD_SELECTOR)).as_element()
        if nearby:
            internal_logger.info(f"'{text}' is not a text field; using the only field next to it.")
        return nearby or locator

    def _type(self, keyboard, text):
        if isinstance(text, SpecialKey):
            return keyboard.press(self._key_name(text))
        return keyboard.type(utils.strip_sensitive_prefix(str(text)))

    def _web_key(self, keycode) -> str:
        """The Playwright name of ``keycode``; a name ``written_key`` does not know is passed on for Playwright to read."""
        key = written_key(str(keycode))
        if isinstance(key, str):
            return key
        return WEB_KEYS.get(key) or str(keycode).strip().strip("<>")

    async def _press_key(self, key: str):
        try:
            await self.page.keyboard.press(key)
        except PlaywrightError as e:
            if "Unknown key" not in str(e):
                raise
            names = key_names()
            raise OpticsError(Code.E0403, f"Unknown key {key!r}; use a web key name: {names}, or a character") from None

    def _key_name(self, key: SpecialKey) -> str:
        if key not in WEB_KEYS:
            self._unsupported(f"<{key.value}>")
        return WEB_KEYS[key]

    @network_action
    def clear_text(self, event_name=None):
        self.run(self.page.keyboard.press("ControlOrMeta+A"))
        self.run(self.page.keyboard.press("Backspace"))

    @network_action
    def clear_text_element(self, element: str, event_name=None):
        self.run(self._clear_async(self._as_locator(element)), timeout_s=self._call_budget_s(self.element_timeout_s()))

    async def _clear_async(self, locator):
        await (await self._field_for(locator)).fill("")

    def _as_locator(self, element):
        """A locator for a selector string. Element sources already return a
        Locator, which must not be wrapped in page.locator() again."""
        normalized = self._normalize_locator(element)
        return self.page.locator(normalized) if isinstance(normalized, str) else normalized

    def long_press(self, target: Any, seconds: float, event_name=None):
        self._refuse_touch("long press")
        self.run(
            self._long_press_async(target, seconds),
            timeout_s=self._call_budget_s(self.element_timeout_s() + seconds),
        )
        if event_name and self.event_sdk:
            self.event_sdk.capture_event(event_name)

    async def _long_press_async(self, target: Any, seconds: float):
        # A tab the press opens becomes self.page, and the release must reach the page that took the press.
        page = self.page
        if isinstance(target, tuple):
            await page.mouse.move(*target)
        else:
            # hover waits until the element can take the pointer, as a click does, and leaves the mouse on it.
            await self._as_locator(target).hover(timeout=self.element_timeout_s() * 1000)
        await page.mouse.down()
        try:
            await page.wait_for_timeout(seconds * 1000)
        finally:
            if not page.is_closed():
                await page.mouse.up()

    def drag(self, source: Any, target: Any, event_name=None):
        self._refuse_touch("drag")
        self.run(self._drag_async(source, target), timeout_s=self._call_budget_s(self.element_timeout_s()))
        if event_name and self.event_sdk:
            self.event_sdk.capture_event(event_name)

    async def _drag_async(self, source: Any, target: Any):
        if not isinstance(source, tuple) and not isinstance(target, tuple):
            # drag_to waits until both ends can take the pointer and scrolls each into view.
            await self._as_locator(source).drag_to(self._as_locator(target), timeout=self.element_timeout_s() * 1000)
            return
        # A point is where a screenshot showed it, so nothing may scroll: each end is pressed where it is now.
        page = self.page
        start, end = await self._point_in_view(source), await self._point_in_view(target)
        await page.mouse.move(*start)
        await page.mouse.down()
        try:
            await page.mouse.move(*end, steps=_DRAG_STEPS)
        finally:
            if not page.is_closed():
                await page.mouse.up()

    async def _point_in_view(self, located: Any) -> tuple[float, float]:
        if isinstance(located, tuple):
            return located
        box = await self._as_locator(located).bounding_box(timeout=self.element_timeout_s() * 1000)
        view = await self._viewport()
        if box is not None:
            x, y = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
            if 0 <= x < view["width"] and 0 <= y < view["height"]:
                return x, y
        raise OpticsError(Code.E0401, message="The element is outside the page's view, so the drag cannot reach it.")

    def supports(self, capability: str) -> bool:
        """A touch profile refuses a long press and a drag; browsers without clipboard permissions refuse clipboard."""
        if capability in ("long_press", "drag") and self._has_touch():
            return False
        if capability in self._CLIPBOARD_METHODS and self._setting("browser", "chromium") not in self._CLIPBOARD_PERMISSIONS:
            return False
        return super().supports(capability)

    def _has_touch(self) -> bool:
        """Whether the page takes touches, checking the configured ``device`` profile before launch so MCP keyword lists agree."""
        if self._context is not None:
            return self._touch
        device = self._setting("device", None)
        return bool(device) and bool(self._device_profiles().get(device, {}).get("has_touch"))

    def _device_profiles(self) -> dict:
        """Playwright's device profiles, which only its driver holds, read once per process."""
        if Playwright._DEVICES is None:
            Playwright._DEVICES = self.run(self._read_device_profiles(), timeout_s=self._launch_budget_s())
        return Playwright._DEVICES

    @staticmethod
    async def _read_device_profiles() -> dict:
        pw = await async_playwright().start()
        try:
            return dict(pw.devices)
        finally:
            await pw.stop()

    def _refuse_touch(self, gesture: str) -> None:
        """A phone profile's page reads touches, and Playwright's touch screen only taps."""
        if self._touch:
            raise OpticsError(
                Code.E0105,
                message=f"Playwright cannot {gesture} on a touch screen: it only sends taps there. "
                "Use a profile without a touch screen, or a phone through Appium.",
            )

    @network_action
    def swipe(self, x, y, direction, swipe_length, event_name=None):
        self.run(self._swipe_async(x, y, direction, swipe_length))

    async def _swipe_async(self, x, y, direction, swipe_length):
        delta_x, delta_y = self._scroll_delta(direction, swipe_length)
        await self.page.mouse.move(x, y)
        await self._scroll_by(delta_y, delta_x)

    @network_action
    def swipe_percentage(self, x_per: int, y_per: int, direction: str, swipe_length_percentage: int, event_name=None):
        self.run(self._swipe_percentage_async(x_per, y_per, direction, swipe_length_percentage))

    async def _swipe_percentage_async(self, x_per: int, y_per: int, direction: str, swipe_length_percentage: int):
        vp = await self._viewport()
        axis = "width" if self._scroll_delta(direction, 1)[0] else "height"
        length = int(vp[axis] * swipe_length_percentage / 100)
        await self._swipe_async(vp["width"] * x_per / 100, vp["height"] * y_per / 100, direction, length)

    @network_action
    def swipe_element(self, element: str, direction: str, swipe_length: int, event_name=None):
        """Translate swipe into scroll on the element's nearest scrollable container."""
        if not self.page:
            raise RuntimeError(self.PAGE_NOT_INITIALIZED_MSG)

        try:
            self.run(
                self._swipe_element_async(
                    element=element,
                    direction=direction,
                    swipe_length=swipe_length
                ),
                timeout_s=self._call_budget_s(self.element_timeout_s()),
            )
        except Exception as e:
            raise RuntimeError(
                f"swipe_element failed for Playwright. "
                f"Use scroll_from_element instead. Root cause: {e}"
            ) from e

    async def _swipe_element_async(self, element: str, direction: str, swipe_length: int):
        locator = self._as_locator(element)
        await locator.wait_for(state="visible", timeout=self.element_timeout_s() * 1000)

        delta_x, delta_y = self._scroll_delta(direction, swipe_length)

        await locator.evaluate(
            """(el, [x, y]) => {
                const horizontal = x !== 0;
                let node = el;
                while (node) {
                    const style = getComputedStyle(node);
                    const overflow = horizontal ? style.overflowX : style.overflowY;
                    const hasOverflow = horizontal
                        ? node.scrollWidth > node.clientWidth
                        : node.scrollHeight > node.clientHeight;
                    if (hasOverflow && overflow !== 'visible' && overflow !== 'clip') {
                        const before = horizontal ? node.scrollLeft : node.scrollTop;
                        // Scroll synchronously so propagated body overflow can fall through.
                        node.scrollBy({left: x, top: y, behavior: 'instant'});
                        if ((horizontal ? node.scrollLeft : node.scrollTop) !== before) {
                            return;
                        }
                    }
                    node = node.parentElement;
                }
                window.scrollBy(x, y);
            }""",
            [delta_x, delta_y]
        )

    @staticmethod
    def _scroll_delta(direction: str, pixels: int) -> tuple[int, int]:
        """The horizontal and vertical movement of a scroll: down and right are positive, and anything else is up."""
        return {"down": (0, pixels), "right": (pixels, 0), "left": (-pixels, 0)}.get(direction, (0, -pixels))

    @network_action
    def scroll(self, direction: str = "down", duration: int = 1000, event_name=None):
        if not self.page:
            raise OpticsError(Code.E0102, self.PAGE_NOT_INITIALIZED_MSG)
        self.run(self._scroll_async(direction))
        if event_name and self.event_sdk:
            self.event_sdk.capture_event(event_name)

    async def _scroll_async(self, direction: str):
        # One viewport's worth, as the Selenium driver scrolls; a wheel has no duration.
        vp = await self._viewport()
        delta_x, delta_y = self._scroll_delta(direction, vp["width"] if self._scroll_delta(direction, 1)[0] else vp["height"])
        await self._scroll_by(delta_y, delta_x)
        await self.page.wait_for_timeout(120)

    @network_action
    def go_back(self, event_name=None):
        self.run(
            self._go_back_async(),
            timeout_s=self._call_budget_s(self._navigation_timeout_ms() / 1000),
        )
        if event_name and self.event_sdk:
            self.event_sdk.capture_event(event_name)

    async def _go_back_async(self):
        if not self.page:
            raise OpticsError(Code.E0102, self.PAGE_NOT_INITIALIZED_MSG)
        page = self.page
        opened = await page.opener() is not None
        # Playwright reports every navigation of the main frame, one within the document included (a pushState
        # entry at the same URL), whatever the page's origin or its own scripts.
        moved = False

        def on_navigated(frame: Frame) -> None:
            nonlocal moved
            moved = moved or frame == page.main_frame

        page.on("framenavigated", on_navigated)
        try:
            await page.go_back(
                timeout=self._navigation_timeout_ms(),
                wait_until=self._setting("navigation_wait_until", "domcontentloaded"),
            )
        finally:
            page.remove_listener("framenavigated", on_navigated)
        if opened and not moved:
            # Back in a tab another page opened, at its first page, closes it, as a mobile browser does.
            await page.close()

    def vary_screen(self, change: ScreenChange, size: Optional[tuple[int, int]] = None) -> Callable[[], None]:
        if not self.page:
            raise OpticsError(Code.E0102, self.PAGE_NOT_INITIALIZED_MSG)
        changes = {
            ScreenChange.SCROLL: self._scroll_one_screen,
            ScreenChange.VIEWPORT: lambda: self._resize_viewport(size),
            ScreenChange.COLOR_SCHEME: self._flip_color_scheme,
            ScreenChange.RELOAD: self._reload,
        }
        try:
            undo = changes[change]()
        except PlaywrightError as e:
            raise_if_session_dead(e)
            raise OpticsError(Code.E0105, message=f"Could not apply the {change.value} screen change.", cause=e) from e
        try:
            self.wait_for_page_settled()
        except Exception as e:
            try:
                undo()
            except Exception as undo_err:
                internal_logger.debug("[Playwright] Failed to undo %s after settle error: %s", change.value, undo_err)
            if isinstance(e, PlaywrightError):
                raise_if_session_dead(e)
            raise
        return undo

    def _scroll_one_screen(self) -> Callable[[], None]:
        snap = self.run(self.page.evaluate_handle(
            """() => {
                const saved = [];
                const visit = (root) => {
                    if (!root) return;
                    for (const el of root.querySelectorAll('*')) {
                        if (el.scrollHeight > el.clientHeight || el.scrollWidth > el.clientWidth) {
                            saved.push([el, el.scrollLeft, el.scrollTop]);
                        }
                        if (el.shadowRoot) visit(el.shadowRoot);
                        if (el.tagName === 'IFRAME' || el.tagName === 'FRAME') {
                            try {
                                const doc = el.contentDocument;
                                if (doc) {
                                    const win = doc.defaultView;
                                    if (win) saved.push([win, win.scrollX, win.scrollY]);
                                    visit(doc);
                                }
                            } catch {}
                        }
                    }
                };
                visit(document);
                return {
                    x: scrollX,
                    y: scrollY,
                    height: innerHeight,
                    maxY: Math.max(0, document.documentElement.scrollHeight - innerHeight),
                    saved,
                };
            }"""
        ))
        x, y, height, max_y = self.run(snap.evaluate("s => [s.x, s.y, s.height, s.maxY]"))
        delta = -height if y > 0 and y >= max_y else height
        self.run(self._scroll_by(delta))

        def undo() -> None:
            try:
                self.run(snap.evaluate(
                    """(s) => {
                        scrollTo({left: s.x, top: s.y, behavior: 'instant'});
                        for (const [target, targetLeft, targetTop] of s.saved) {
                            try {
                                if (typeof target.scrollTo === 'function') {
                                    target.scrollTo({left: targetLeft, top: targetTop, behavior: 'instant'});
                                } else {
                                    target.scrollLeft = targetLeft;
                                    target.scrollTop = targetTop;
                                }
                            } catch {}
                        }
                    }"""
                ))
            except PlaywrightError:
                self.run(self.page.evaluate(
                    "([left, top]) => scrollTo({left, top, behavior: 'instant'})",
                    [x, y],
                ))
            finally:
                try:
                    self.run(snap.dispose())
                except Exception as dispose_err:
                    internal_logger.debug("[Playwright] Failed to dispose scroll snapshot: %s", dispose_err)

        return undo

    def _resize_viewport(self, size: Optional[tuple[int, int]]) -> Callable[[], None]:
        if size is None:
            raise OpticsError(Code.E0403, message="A viewport change needs a width and a height.")
        before = self.page.viewport_size
        if before is None:
            # A page with no viewport of its own (no_viewport, an attached browser) has no size to restore.
            raise OpticsError(Code.E0105, message="This page has no viewport size to restore after a resize.")
        self.run(self.page.set_viewport_size({"width": size[0], "height": size[1]}))
        return lambda: self.run(self.page.set_viewport_size(before))

    def _flip_color_scheme(self) -> Callable[[], None]:
        dark = self.run(self.page.evaluate("matchMedia('(prefers-color-scheme: dark)').matches"))
        self.run(self.page.emulate_media(color_scheme="light" if dark else "dark"))
        return lambda: self.run(self.page.emulate_media(color_scheme="dark" if dark else "light"))

    def _reload(self) -> Callable[[], None]:
        self.run(
            self.page.reload(
                timeout=self._navigation_timeout_ms(),
                wait_until=self._setting("navigation_wait_until", "domcontentloaded"),
            ),
            timeout_s=self._call_budget_s(self._navigation_timeout_ms() / 1000),
        )
        # What the page held before the reload is gone; nothing puts it back.
        return lambda: None

    @network_action
    def set_network(self, state: str, event_name: Optional[str] = None) -> None:
        """Take the browser context offline or back online: every page of the session, a tab or popup it opens later
        included. A browser that Launch App starts again comes up online."""
        self.run(self._set_network_async(state))
        if event_name and self.event_sdk:
            self.event_sdk.capture_event(event_name)

    async def _set_network_async(self, state: str) -> None:
        if self._context is None:
            raise OpticsError(Code.E0102, self.PAGE_NOT_INITIALIZED_MSG)
        try:
            await self._context.set_offline(state == "offline")
        except PlaywrightError as e:
            raise_if_session_dead(e)
            raise OpticsError(Code.E0401, f"Could not set the network {state}: {plain(e)}", cause=e) from e

    def mock_response(self, url: str, status: int, body: str, content_type: str) -> None:
        self.run(self._mock_async(url, {"status": status, "body": body, "content_type": content_type}))

    async def _mock_async(self, url: str, response: dict[str, Any]) -> None:
        if self._context is None:
            raise OpticsError(Code.E0102, self.PAGE_NOT_INITIALIZED_MSG)
        if not self._mocks:
            await self._context.route("**/*", self._answer_mock)
        self._mocks = {url: response, **{mocked: kept for mocked, kept in self._mocks.items() if mocked != url}}

    async def _answer_mock(self, route: Any) -> None:
        fits = (response for mocked, response in self._mocks.items() if url_matches(mocked, route.request.url))
        response = next(fits, None) if route.request.resource_type in ("fetch", "xhr") else None
        await (route.fulfill(**response) if response else route.fallback())

    def clear_mocks(self) -> None:
        if self._mocks:
            self._mocks = {}
            self.run(self._context.unroute("**/*", self._answer_mock))

    def uses_host_clipboard(self) -> bool:
        # A headless browser Optics launches keeps a clipboard of its own; a headed one or an Electron app uses the
        # computer's. A browser reached by url ignores the headless setting, so it counts as the computer's too.
        if self._setting("app", None) or self.config.get("url"):
            return True
        return not self._setting("headless", False)

    def unscoped_logs(self) -> Optional[str]:
        if self.config.get("url") and self._setting("context", "new") == "existing":
            return "context: existing reads the console of every tab of the browser it adopted"
        return None

    def get_clipboard_text(self) -> str:
        return self.run(self._clipboard_async(write=False))

    def set_clipboard_text(self, text: str, event_name: Optional[str] = None) -> None:
        self.run(self._clipboard_async(write=True, text=text))
        if event_name and self.event_sdk:
            self.event_sdk.capture_event(event_name)

    async def _clipboard_async(self, write: bool, text: str = "") -> str:
        browser = self._setting("browser", "chromium")
        permissions = self._CLIPBOARD_PERMISSIONS.get(browser)
        if permissions is None:
            raise OpticsError(Code.E0105, f"The clipboard is not supported in {browser}; use chromium or webkit.")
        if not self.page:
            raise OpticsError(Code.E0102, self.PAGE_NOT_INITIALIZED_MSG)
        action = "set" if write else "read"
        try:
            await self._grant_clipboard(permissions)
            reply = await self.page.evaluate(self._CLIPBOARD_JS, [write, text])
        except PlaywrightError as e:
            raise_if_session_dead(e)
            raise OpticsError(Code.E0401, f"Could not {action} the clipboard: {plain(e)}", cause=e) from e
        error = reply.get("error")
        if error == "insecure":
            raise OpticsError(
                Code.E0401, f"The clipboard needs a secure page (https or localhost); {self.page.url} is not one."
            )
        if error:
            raise OpticsError(Code.E0401, f"Could not {action} the clipboard: {error}")
        self._clipboard_used = True
        return reply.get("text", "")

    async def _grant_clipboard(self, permissions: list[str]) -> None:
        """Grant clipboard permissions for the page's origin (context-wide for ``file:``; skipped for insecure ``about:``/``data:``)."""
        url = urlsplit(self.page.url)
        if url.scheme in ("http", "https"):
            origin = f"{url.scheme}://{url.netloc}"
            grant = {"origin": origin}
        elif url.scheme == "file":
            origin = ""
            grant = {}
        else:
            return
        if origin in self._clipboard_origins:
            return
        await self._context.grant_permissions(permissions, **grant)
        self._clipboard_origins.add(origin)

    async def _clear_clipboard(self) -> bool:
        """Empty the clipboard when a clipboard keyword used it, and say whether it is empty.

        A headed browser shares the computer's clipboard, so what a keyword set or read, a secret too, must not outlive
        the session. Only the keywords trigger this; once one has, it empties whatever is on the clipboard then, a page's
        later copy included. A session whose only copies are the page's own leaves the clipboard as any browser does."""
        if not (self._clipboard_used and self._context):
            return True
        # The session's page may be insecure or gone; this page is secure, served here and never fetched.
        page = None
        try:
            # Chromium refuses the write without a grant, and only a headless launch has a context-wide one.
            if "clipboard-write" in self._CLIPBOARD_PERMISSIONS.get(self._setting("browser", "chromium"), ()):
                await self._context.grant_permissions(["clipboard-write"], origin=self._CLIPBOARD_CLEAR_URL.rstrip("/"))
            page = await self._new_page()
            await page.route(self._CLIPBOARD_CLEAR_URL, lambda route: route.fulfill(body="", content_type="text/html"))
            await page.goto(self._CLIPBOARD_CLEAR_URL)
            error = (await page.evaluate(self._CLIPBOARD_JS, [True, ""])).get("error")
        except PlaywrightError as e:
            error = plain(e)
        finally:
            if page is not None:
                with contextlib.suppress(PlaywrightError):
                    await page.close()
        if error:
            internal_logger.warning("[Playwright] Could not empty the clipboard: %s", error)
        return not error

    def is_element_enabled(self, element: Any) -> bool:
        return self.run(self._as_locator(element).is_enabled(), timeout_s=self._call_budget_s(self.element_timeout_s()))

    def is_element_checked(self, element: Any) -> bool:
        return self.run(self._as_locator(element).is_checked(), timeout_s=self._call_budget_s(self.element_timeout_s()))

    def get_text_element(self, element: str) -> str:
        return self.run(
            self._as_locator(element).evaluate(utils.TEXT_OR_VALUE_JS),
            timeout_s=self._call_budget_s(self.element_timeout_s()),
        )

    def terminate(self):
        extra = self.DRIVER_EXIT_S
        if self._tracing:
            extra += self.TRACE_EXPORT_TIMEOUT_S
        self.run(self._terminate_async(), timeout_s=self._call_budget_s(extra))

    def start_run_artifacts(self, output_dir: str) -> Callable[[bool], list[pathlib.Path]] | None:
        if self._setting("trace_on_failure", False) is not True:
            return None
        self._trace_output = pathlib.Path(output_dir).expanduser()
        if self._context is not None:
            try:
                self.run(self._start_failure_trace())
            except OpticsError:
                internal_logger.warning("[Playwright] Could not start the browser trace")
        return self._finish_failure_trace

    async def _start_failure_trace(self) -> None:
        if self._trace_output is None or self._tracing:
            return
        try:
            await self._context.tracing.start(screenshots=True, snapshots=True)
        except PlaywrightError:
            internal_logger.warning("[Playwright] Could not start the browser trace")
        else:
            self._tracing = True

    async def _stop_failure_trace(self, keep: bool) -> None:
        if not self._tracing:
            return
        self._tracing = False
        staged = None
        try:
            if keep and self._trace_output is not None:
                if self._trace_dir is None:
                    self._trace_output.mkdir(parents=True, exist_ok=True)
                    self._trace_dir = pathlib.Path(tempfile.mkdtemp(prefix="playwright-traces-", dir=self._trace_output))
                staged = _unused_path(self._trace_dir / "trace.zip").with_suffix(".partial")
        except OSError:
            internal_logger.warning("[Playwright] Could not create the browser trace output path")
        try:
            async with asyncio.timeout(self.TRACE_EXPORT_TIMEOUT_S):
                await self._context.tracing.stop(path=staged)
            if staged is not None:
                staged.replace(staged.with_suffix(".zip"))
        except TimeoutError:
            internal_logger.warning("[Playwright] Timed out exporting the browser trace")
        except (OSError, PlaywrightError):
            internal_logger.warning("[Playwright] Could not export the browser trace")
        finally:
            if staged is not None:
                try:
                    staged.unlink(missing_ok=True)
                except OSError:
                    internal_logger.warning("[Playwright] Could not remove an incomplete browser trace")

    def _finish_failure_trace(self, failed: bool) -> list[pathlib.Path]:
        paths = []
        try:
            if self._tracing:
                self.run(
                    self._stop_failure_trace(keep=failed),
                    timeout_s=self._call_budget_s(self.TRACE_EXPORT_TIMEOUT_S),
                )
        except OpticsError:
            internal_logger.warning("[Playwright] Timed out finalizing the browser trace")
        finally:
            trace_dir = self._trace_dir
            self._trace_output = self._trace_dir = None
            if trace_dir is not None:
                paths = sorted(trace_dir.glob("trace*.zip")) if failed else []
                if paths:
                    internal_logger.info("[Playwright] Failure traces saved in %s", trace_dir)
                else:
                    try:
                        shutil.rmtree(trace_dir)
                    except OSError:
                        internal_logger.warning("[Playwright] Could not clean up staged browser traces in %s", trace_dir)

        return paths

    async def _close_browser(self, browser) -> None:
        if browser is None:
            return
        # WebKit on Linux at times never answers a close; capping close at half of action_timeout_ms
        # (alongside _end_session's clipboard-clear cap) leaves terminate() the full DRIVER_EXIT_S for pw.stop().
        close_budget_s = self._action_timeout_s() / 2
        try:
            await asyncio.wait_for(browser.close(), close_budget_s)
        except TimeoutError:
            internal_logger.warning(
                "[Playwright] The browser did not close within %gs; stopping Playwright ends it if launched here, else disconnects",
                close_budget_s,
            )
        except Exception as e:
            internal_logger.warning("[Playwright] Error closing the browser: %s", e)

    async def _cleanup_resources(self):
        """Close the browser, ending any remote session but leaving an adopted context's tabs open, then stop Playwright."""
        # Teardown can close a context before the batch outcome is known.
        try:
            await self._stop_failure_trace(keep=True)
        finally:
            await self._release_resources()

    async def _release_resources(self):
        browser, pw, electron = self._browser or self._context, self._pw, self._electron
        guard, self._network_guard = self._network_guard, None
        stop_giving_back(self._behind)
        self.page = self._context = self._browser = self._pw = self._electron = self._behind = None
        self._local_user_agent = None
        self._reset_context_state()
        try:
            await self._close_browser(browser)
        finally:
            if guard is not None:
                await guard.stop()
            if electron is not None:
                # Closing the CDP connection leaves the app running.
                try:
                    main_logs = self._main_logs
                    await asyncio.to_thread(electron.stop, lambda: main_logs.drain(electron.read_main_logs))
                except Exception as e:
                    internal_logger.warning("[Playwright] Error stopping the Electron app: %s", e)
            # Also on cancellation: stopping Playwright ends its driver and any connection a stuck close left open.
            try:
                if pw is not None:
                    await pw.stop()
            except Exception as e:
                internal_logger.warning("[Playwright] Error stopping Playwright: %s", e)

    def _reset_context_state(self) -> None:
        self._blocked_navigation = None
        self._mocks = {}
        self._downloads.clear()
        self._network.clear()
        self._started.clear()
        self._responses.clear()
        self._captured_bodies.clear()
        for request in list(self._response_bodies):
            self._forget_response(request)
        self._clipboard_origins.clear()
        self._clipboard_used = False
        if self._repeat_requests is not None:
            self._repeat_requests.clear()

    async def _clear_session_clipboard(self) -> bool:
        budget_s = min(self._CLIPBOARD_CLEAR_TIMEOUT_S, self._action_timeout_s() / 2)
        try:
            return await asyncio.wait_for(self._clear_clipboard(), timeout=budget_s)
        except TimeoutError:
            internal_logger.warning("[Playwright] Could not empty the clipboard in %gs", budget_s)
            return False

    async def _end_session(self) -> bool:
        """Empty the clipboard a keyword used, then close the browser; say whether the clipboard is empty."""
        try:
            return await self._clear_session_clipboard()
        finally:
            await self._cleanup_resources()

    async def _terminate_async(self):
        internal_logger.info("[Playwright] Terminating session")
        self._held_session = False
        cleared = await self._end_session()
        if cleared:
            internal_logger.info("[Playwright] Session terminated successfully")
        else:
            internal_logger.warning("[Playwright] Session terminated; the clipboard may still hold what it set or read")

    def get_driver_session_id(self):
        return None

    @network_action
    def execute_script(self, script: str, *args, event_name: Optional[str] = None) -> Any:
        return self.run(self._execute_script_async(script, *args, event_name=event_name))

    async def _execute_script_async(self, script: str, *args, event_name: Optional[str] = None) -> Any:
        if not self.page:
            raise OpticsError(Code.E0102, self.PAGE_NOT_INITIALIZED_MSG)

        if event_name and self.event_sdk:
            self.event_sdk.capture_event(event_name)

        try:
            result = await self._evaluate(script, args)
            internal_logger.debug(f"[Playwright] Executed script: {script[:100]}...")
            internal_logger.debug(f"[Playwright] Script execution result: {result}")

            return result
        except Exception as e:
            internal_logger.debug(f"[Playwright] Failed to execute script: {e}")
            raise OpticsError(Code.E0401, message=f"Failed to execute script: {plain(e)}", cause=e) from e

    async def _evaluate(self, script: str, args: tuple) -> Any:
        """Run a Playwright expression or function, or a WebDriver-style body that uses ``return`` or ``arguments``."""
        uses_arguments = _ARGUMENTS_RE.search(_STRING_LITERAL_RE.sub("", script))
        if not uses_arguments or _FUNCTION_SOURCE_RE.match(script):
            try:
                if not args:
                    return await self.page.evaluate(script)
                return await self.page.evaluate(script, args[0] if len(args) == 1 else list(args))
            except PlaywrightError as e:
                # Each engine words it differently: "Illegal return statement", "return not in function", ...
                if "SyntaxError" not in str(e) or "return" not in str(e).lower():
                    raise
        return await self.page.evaluate(_FUNCTION_BODY_JS.format(script), list(args))

    def popup_screen(self, source: str | None) -> PopupScreen:
        if not source or self.page is None:
            return BlankScreen()
        try:
            dom = self.run(self.page.evaluate(READ_POPUP_DOM, PlaywrightPopupScreen.visibility_marker))
        except (OpticsError, PlaywrightError, TimeoutError) as error:
            if self.is_dead_session_error(error):
                raise
            internal_logger.debug("Popup guard: Playwright page could not be read: %s", error)
            return BlankScreen()
        return PlaywrightPopupScreen(source, *dom) if dom is not None else BlankScreen()
