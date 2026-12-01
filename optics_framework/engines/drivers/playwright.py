import asyncio
import codecs
import collections
import json
import os
import pathlib
import re
import shutil
import tempfile
import time
import weakref
from dataclasses import dataclass, field
from email.message import Message
from typing import Optional, Any
from urllib.parse import urlsplit
from playwright.async_api import (
    async_playwright,
    Dialog,
    Download,
    Page,
    Response,
    Error as PlaywrightError,
    TimeoutError as PlaywrightTimeoutError,
)
from optics_framework.common.config_handler import env_names, expand_env
from optics_framework.common.driver_interface import CapturedNetworkResponse, DriverInterface
from optics_framework.common.error import OpticsError, Code, plain
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.async_utils import run_async
from optics_framework.common import utils
from optics_framework.common.utils import SpecialKey
from optics_framework.engines.drivers import playwright_profiles
from optics_framework.engines.drivers.electron_app import ElectronApp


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
# The only field in the nearest container that holds one; none when that container holds several.
_NEARBY_FIELD_JS = """(el, selector) => {
    for (let node = el; node; node = node.parentElement) {
        const fields = node.querySelectorAll(selector);
        if (fields.length) return fields.length === 1 ? fields[0] : null;
    }
    return null;
}"""


def _unused_path(target: pathlib.Path) -> pathlib.Path:
    """``target``, or ``name (n).ext`` as browsers name a repeated download, so an earlier file stays."""
    n = 0
    path = target
    while path.exists():
        n += 1
        path = target.with_name(f"{target.stem} ({n}){target.suffix}")
    return path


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


class Playwright(DriverInterface):
    DEPENDENCY_TYPE = "driver_sources"
    NAME = "playwright"
    PAGE_NOT_INITIALIZED_MSG = "Playwright page not initialized"
    DEFAULT_ELEMENT_TIMEOUT_MS = 10000
    DEFAULT_NAVIGATION_TIMEOUT_MS = 60000
    DEFAULT_SETTLE_TIMEOUT_MS = 3000
    DEFAULT_ACTION_TIMEOUT_MS = 15000
    DEFAULT_CONNECT_TIMEOUT_MS = 90000
    _CONNECT_METHODS = {"cdp": "connect_over_cdp", "playwright": "connect"}
    SETTLE_QUIET_S = 0.5
    SETTLE_POLL_S = 0.1
    _CAN_GO_BACK_SCRIPT = "() => window.navigation && 'canGoBack' in navigation ? navigation.canGoBack : history.length > 1"
    # None while the document is still parsing, so "loading" never counts as stable.
    _DOM_FINGERPRINT_SCRIPT = """() => {
        if (document.readyState === 'loading' || !document.body) return null;
        const body = document.body;
        return [location.href, body.getElementsByTagName('*').length, body.textContent.length].join('|');
    }"""

    _SPECIAL_KEYS = {
        SpecialKey.ENTER: "Enter",
        SpecialKey.TAB: "Tab",
        SpecialKey.BACKSPACE: "Backspace",
        SpecialKey.SPACE: "Space",
        SpecialKey.ESCAPE: "Escape",
        SpecialKey.LEFT: "ArrowLeft",
        SpecialKey.RIGHT: "ArrowRight",
        SpecialKey.UP: "ArrowUp",
        SpecialKey.DOWN: "ArrowDown",
        SpecialKey.INSERT: "Insert",
        SpecialKey.DELETE: "Delete",
        SpecialKey.HOME: "Home",
        SpecialKey.END: "End",
        SpecialKey.PAGE_UP: "PageUp",
        SpecialKey.PAGE_DOWN: "PageDown",
        **{SpecialKey(f"f{n}"): f"F{n}" for n in range(1, 13)},
    }

    _CAPABILITIES = frozenset({
        "action_timeout_ms", "app", "args", "browser", "channel", "connect_timeout_ms", "context", "device",
        "element_timeout_ms", "env", "headers", "headless", "navigation_timeout_ms", "navigation_wait_until", "profile",
        "protocol", "settle_timeout_ms", "storage_state", "user_data_dir", "viewport",
    })

    _KEY_ALIASES = {
        "esc": "escape", "return": "enter", "del": "delete", "spacebar": "space",
        "arrowleft": "left", "arrowright": "right", "arrowup": "up", "arrowdown": "down",
        "dpadleft": "left", "dpadright": "right", "dpadup": "up", "dpaddown": "down", "moveend": "end", "movehome": "home",
    }

    _CLOSED_SESSION_MARKERS = ("has been closed", "target closed", "target crashed")
    MAX_NETWORK_RESPONSES = 200
    MAX_NETWORK_BODY_BYTES = 1_048_576
    MAX_TOTAL_NETWORK_BODY_BYTES = 16 * 1024 * 1024
    _NETWORK_BODY_READ_TIMEOUT_S = 5.0
    _SKIP_BODY_STATUSES = frozenset({204, 205, 304})
    _SKIP_BODY_METHODS = frozenset({"HEAD", "OPTIONS"})
    _STREAMING_CONTENT_TYPES = ("text/event-stream",)
    _TEXT_CONTENT_TYPE_MARKERS = (
        "application/json",
        "+json",
        "text/",
        "application/xml",
        "+xml",
        "application/x-www-form-urlencoded",
        "application/javascript",
        "application/ecmascript",
    )

    @staticmethod
    def is_dead_session_error(exc: BaseException) -> bool:
        if not isinstance(exc, PlaywrightError):
            return False
        message = str(exc).lower()
        return any(marker in message for marker in Playwright._CLOSED_SESSION_MARKERS)

    def __init__(self, config: dict, event_sdk: Optional[EventSDK] = None):
        self.config = config or {}
        self.event_sdk = event_sdk

        self._pw = None
        self._browser = None
        self._context = None
        self.page: Optional[Page] = None
        self._touch = False
        self._profile_copy: pathlib.Path | None = None
        self._electron: ElectronApp | None = None
        self._dialog_answer: tuple[bool, str | None] = (False, None)
        self._dialog_message: str | None = None
        self._downloads: list[Download] = []
        self._network_responses: collections.deque[CapturedNetworkResponse] = collections.deque(
            maxlen=self.MAX_NETWORK_RESPONSES
        )
        self._network_body_bytes: int = 0
        self._network_context: Any = None
        self._network_pages: weakref.WeakSet[Any] = weakref.WeakSet()
        self._pending_body_events: dict[int, asyncio.Event] = {}
        self._consumed_response_ids: set[int] = set()
        self._network_waiters: list[asyncio.Event] = []
        self._network_clear_generation: int = 0

        internal_logger.info("[Playwright] Driver initialized")

    def _setting(self, key, default):
        """A driver setting from config.yaml's `capabilities`, where
        `optics configure` puts it, or from the top level of the driver entry."""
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
        return self._call_budget_s((self._connect_timeout_ms() + self._navigation_timeout_ms()) / 1000)

    def run(self, coro, timeout_s: float | None = None):
        """Run a Playwright coroutine on the shared loop, bounded by ``timeout_s`` or ``action_timeout_ms``."""
        return run_async(coro, timeout=self._action_timeout_s() if timeout_s is None else timeout_s)

    def _settle_timeout_s(self) -> float:
        return int(self._setting("settle_timeout_ms", self.DEFAULT_SETTLE_TIMEOUT_MS)) / 1000

    def wait_for_page_settled(self) -> None:
        """Wait, at most ``settle_timeout_ms``, until the page stops navigating and its
        DOM stops changing.

        ``goto`` returns at ``domcontentloaded``, before a single-page app renders or
        runs its client-side redirects, so a snapshot taken straight after it can see
        an empty shell or hit a page mid-navigation. Appium's page source already waits
        for UI idle and Selenium's ``get`` waits for load; this gives Playwright reads
        the same footing. Reaching the cap is not an error: a page that never goes
        quiet (a live stream, a ticking clock) is read as it is.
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

    # =====================================================
    # APP / SESSION
    # =====================================================

    def launch_app(self, app_identifier=None, app_activity=None, event_name=None):
        """Open the browser, or navigate the one already open."""
        return self.run(
            self._launch_app_async(app_identifier, event_name=event_name),
            timeout_s=self._launch_budget_s(),
        )

    async def _launch_app_async(self, app_identifier, event_name):
        started_browser = False
        try:
            if self.page is None or self.page.is_closed():
                await self._cleanup_resources()
                started_browser = True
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
        unknown = sorted(set(self.config.get("capabilities") or {}) - self._CAPABILITIES)
        if unknown:
            internal_logger.warning("[Playwright] Ignoring capabilities it does not use: %s", ", ".join(unknown))
        remote = self._remote()
        local_only = next((key for key in ("profile", "user_data_dir") if self._setting(key, None)), None)
        if remote and local_only:
            raise OpticsError(Code.E0501, f"{local_only} applies to a browser Optics launches, not to a remote one in url")
        self._pw = await async_playwright().start()
        browser_type = getattr(self._pw, self._setting("browser", "chromium"))
        if self._setting("app", None):
            await self._open_electron(browser_type)
        elif remote:
            await self._open_remote(browser_type, remote)
        elif local_only:
            await self._open_persistent(browser_type)
        else:
            internal_logger.info("[Playwright] Launching browser")
            self._browser = await browser_type.launch(headless=self._setting("headless", False), **self._launch_options())
            await self._open_new_context()
        self._context.set_default_timeout(self.element_timeout_s() * 1000)
        self._follow_pages()

    def _follow_pages(self):
        """Keep ``self.page`` on the tab in front: a tab or popup the page opens, and its opener once it closes."""
        if self._context is None:
            return
        if self._network_context is not self._context:
            self._context.on("page", self._on_page_opened)
            self._context.on("response", self._on_response)
            self._network_context = self._context
        for page in self._context.pages:
            self._watch(page)

    def _on_page_opened(self, page: Page):
        self._watch(page)
        self.page = page

    def _watch(self, page: Page):
        page.on("close", self._on_page_closed)
        page.on("dialog", self._on_dialog)
        page.on("download", self._on_download)
        if self._context is None and page not in self._network_pages:
            page.on("response", self._on_response)
            self._network_pages.add(page)

    def _on_download(self, download: Download):
        self._downloads.append(download)

    async def _on_response(self, response: Response) -> None:
        """Capture response metadata immediately and read eligible bodies within memory bounds."""
        url = response.url
        method = response.request.method.upper() if getattr(response, "request", None) else "GET"
        status = response.status
        headers = {str(k).lower(): str(v) for k, v in (response.headers or {}).items()}
        content_type = headers.get("content-type", "")
        record = CapturedNetworkResponse(
            url=url,
            method=method,
            status=status,
            headers=headers,
            content_type=content_type,
            timestamp=time.time(),
        )
        body_event = asyncio.Event()
        self._pending_body_events[id(record)] = body_event
        self._append_network_response(record)
        self._notify_network_waiters()
        try:
            await self._populate_response_body(response, record)
        finally:
            body_event.set()
            self._pending_body_events.pop(id(record), None)
            self._notify_network_waiters()

    def _notify_network_waiters(self) -> None:
        for waiter in self._network_waiters:
            waiter.set()

    def _append_network_response(self, record: CapturedNetworkResponse) -> None:
        if len(self._network_responses) == self._network_responses.maxlen:
            evicted = self._network_responses[0]
            if evicted.body is not None:
                self._network_body_bytes = max(0, self._network_body_bytes - len(evicted.body.encode("utf-8")))
        self._network_responses.append(record)

    @classmethod
    def _should_read_body(cls, status: int, method: str, content_type: str) -> bool:
        if status in cls._SKIP_BODY_STATUSES or 300 <= status < 400:
            return False
        if method in cls._SKIP_BODY_METHODS:
            return False
        lowered = content_type.split(";", 1)[0].strip().lower()
        if not lowered:
            return True
        if any(stream in lowered for stream in cls._STREAMING_CONTENT_TYPES):
            return False
        return any(marker in lowered for marker in cls._TEXT_CONTENT_TYPE_MARKERS)

    async def _populate_response_body(self, response: Response, record: CapturedNetworkResponse) -> None:
        if not self._should_read_body(record.status, record.method, record.content_type):
            return
        content_length = record.headers.get("content-length")
        if content_length is not None:
            try:
                if int(content_length) > self.MAX_NETWORK_BODY_BYTES:
                    record.body_ok = False
                    record.body_truncated = True
                    record.body_error = f"Response body exceeds {self.MAX_NETWORK_BODY_BYTES} byte limit"
                    return
            except ValueError:
                pass
        try:
            # Playwright's Response API has no streaming/partial reader; unknown-length or
            # compressed bodies buffer transiently inside response.body() before slicing.
            raw_bytes = await asyncio.wait_for(response.body(), timeout=self._NETWORK_BODY_READ_TIMEOUT_S)
        except asyncio.CancelledError:
            raise
        except (PlaywrightError, OSError, ValueError) as e:
            internal_logger.debug("[Playwright] Could not read response body for %s: %s", utils.redact_url(record.url), e)
            record.body_ok = False
            record.body_error = str(e)
            return
        if len(raw_bytes) > self.MAX_NETWORK_BODY_BYTES:
            raw_bytes = raw_bytes[: self.MAX_NETWORK_BODY_BYTES]
            record.body_truncated = True
        in_buffer = any(entry is record for entry in self._network_responses)
        is_claimed = id(record) in self._consumed_response_ids
        if not in_buffer and not is_claimed:
            return
        try:
            text, _encoding = self._decode_response_body(raw_bytes, record.content_type, record.body_truncated)
        except UnicodeDecodeError as e:
            internal_logger.debug("[Playwright] Could not decode response body for %s: %s", utils.redact_url(record.url), e)
            record.body_ok = False
            record.body_error = f"Could not decode response body: {e}"
            return
        record.body = text
        record.body_ok = True
        if any(entry is record for entry in self._network_responses):
            self._network_body_bytes += len(text.encode("utf-8"))
            self._evict_excess_body_bytes()

    @staticmethod
    def _resolve_charset(content_type: str) -> str:
        """Extract a valid Python codec name from ``Content-Type``, defaulting to ``utf-8``."""
        if not content_type:
            return "utf-8"
        msg = Message()
        msg["content-type"] = content_type
        charset = msg.get_param("charset")
        if not isinstance(charset, str) or not charset.strip():
            return "utf-8"
        candidate = charset.strip()
        try:
            codecs.lookup(candidate)
        except LookupError:
            return "utf-8"
        return candidate

    @classmethod
    def _decode_response_body(cls, raw_bytes: bytes, content_type: str, truncated: bool) -> tuple[str, str]:
        """Decode ``raw_bytes`` using the declared ``Content-Type`` charset or UTF-8 fallback."""
        encoding = cls._resolve_charset(content_type)
        try:
            return raw_bytes.decode(encoding), encoding
        except UnicodeDecodeError as e:
            if truncated and e.reason == "unexpected end of data" and e.end == len(raw_bytes):
                return raw_bytes[: e.start].decode(encoding), encoding
            raise

    def _evict_excess_body_bytes(self) -> None:
        if self._network_body_bytes <= self.MAX_TOTAL_NETWORK_BODY_BYTES:
            return
        for entry in self._network_responses:
            if self._network_body_bytes <= self.MAX_TOTAL_NETWORK_BODY_BYTES:
                break
            if entry.body is not None:
                self._network_body_bytes = max(0, self._network_body_bytes - len(entry.body.encode("utf-8")))
                entry.body = None
                entry.body_ok = False
                entry.body_truncated = True
                entry.body_error = "Response body evicted due to memory budget"

    def get_network_responses(self) -> list[CapturedNetworkResponse]:
        """Return a snapshot of buffered network responses."""
        return self.run(self._get_network_responses_async())

    async def _get_network_responses_async(self) -> list[CapturedNetworkResponse]:
        return list(self._network_responses)

    def clear_network_responses(self) -> None:
        """Clear all buffered network responses and reset retained body byte accounting."""
        self.run(self._clear_network_responses_async())

    async def _clear_network_responses_async(self) -> None:
        self._network_clear_generation += 1
        self._network_responses.clear()
        self._network_body_bytes = 0
        self._consumed_response_ids.clear()
        self._pending_body_events.clear()
        self._notify_network_waiters()

    def wait_for_network_response(
        self,
        url_pattern: str,
        timeout_s: float = 10.0,
        method: Optional[str] = None,
        expected_status: Optional[int] = None,
        since: Optional[float] = None,
    ) -> CapturedNetworkResponse:
        """Wait up to ``timeout_s`` for the oldest eligible matching response and consume it."""
        if self.page is None and self._context is None:
            raise OpticsError(Code.E0102, self.PAGE_NOT_INITIALIZED_MSG)
        if timeout_s <= 0:
            raise OpticsError(Code.E0403, message=f"timeout must be positive, not '{timeout_s}'")
        matcher = utils.compile_url_matcher(url_pattern)
        wanted_method = method.strip().upper() if method else None
        return self.run(
            self._wait_for_network_response_async(
                url_pattern, matcher, timeout_s, wanted_method, expected_status, since
            ),
            timeout_s=self._call_budget_s(timeout_s),
        )

    async def _await_event_until(
        self,
        event: asyncio.Event,
        deadline: float,
        url_pattern: str,
        timeout_s: float,
        wanted_method: Optional[str],
        expected_status: Optional[int],
    ) -> None:
        """Wait for ``event`` until ``deadline`` or raise E0401 timeout."""
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            raise self._network_timeout_error(url_pattern, timeout_s, wanted_method, expected_status)
        try:
            await asyncio.wait_for(event.wait(), timeout=remaining)
        except TimeoutError as e:
            raise self._network_timeout_error(url_pattern, timeout_s, wanted_method, expected_status) from e

    def _ensure_network_session_active(self) -> None:
        if self.page is None and self._context is None:
            raise OpticsError(Code.E0106, message="Playwright session ended while waiting for network response")

    async def _resolve_claimed_response(
        self,
        found: CapturedNetworkResponse,
        deadline: float,
        url_pattern: str,
        timeout_s: float,
        wanted_method: Optional[str],
        expected_status: Optional[int],
    ) -> Optional[CapturedNetworkResponse]:
        """Claim ``found``, await any pending body read, and return it if still valid."""
        claimed_id = id(found)
        gen = self._network_clear_generation
        self._consumed_response_ids.add(claimed_id)
        try:
            pending = self._pending_body_events.get(claimed_id)
            if pending is not None:
                await self._await_event_until(
                    pending, deadline, url_pattern, timeout_s, wanted_method, expected_status
                )
            self._ensure_network_session_active()
            if self._network_clear_generation != gen:
                return None
            self._consume_response(found)
            claimed_id = 0
            return found
        finally:
            if claimed_id:
                self._consumed_response_ids.discard(claimed_id)
                self._notify_network_waiters()

    async def _wait_for_network_response_async(
        self,
        url_pattern: str,
        matcher: Any,
        timeout_s: float,
        wanted_method: Optional[str],
        expected_status: Optional[int],
        since: Optional[float],
    ) -> CapturedNetworkResponse:
        deadline = asyncio.get_running_loop().time() + timeout_s
        waiter = asyncio.Event()
        self._network_waiters.append(waiter)
        try:
            while True:
                waiter.clear()
                self._ensure_network_session_active()
                found = self._find_eligible_response(matcher, wanted_method, expected_status, since)
                if found is not None:
                    resolved = await self._resolve_claimed_response(
                        found, deadline, url_pattern, timeout_s, wanted_method, expected_status
                    )
                    if resolved is not None:
                        return resolved
                    continue
                await self._await_event_until(
                    waiter, deadline, url_pattern, timeout_s, wanted_method, expected_status
                )
        finally:
            if waiter in self._network_waiters:
                self._network_waiters.remove(waiter)

    def _find_eligible_response(
        self,
        matcher: Any,
        wanted_method: Optional[str],
        expected_status: Optional[int],
        since: Optional[float],
    ) -> Optional[CapturedNetworkResponse]:
        for record in self._network_responses:
            if id(record) in self._consumed_response_ids:
                continue
            if since is not None and record.timestamp < since:
                continue
            if wanted_method is not None and record.method != wanted_method:
                continue
            if expected_status is not None and record.status != expected_status:
                continue
            if matcher(record.url):
                return record
        return None

    def _consume_response(self, record: CapturedNetworkResponse) -> None:
        self._consumed_response_ids.discard(id(record))
        try:
            self._network_responses.remove(record)
        except ValueError:
            return
        if record.body is not None:
            self._network_body_bytes = max(0, self._network_body_bytes - len(record.body.encode("utf-8")))

    def _network_timeout_error(
        self,
        url_pattern: str,
        timeout_s: float,
        wanted_method: Optional[str],
        expected_status: Optional[int],
    ) -> OpticsError:
        seen = ", ".join(utils.redact_url(r.url) for r in list(self._network_responses)[-10:]) or "none"
        safe_pattern = utils.redact_url_pattern(url_pattern)
        method_part = f"{wanted_method} " if wanted_method else ""
        status_part = f" with status {expected_status}" if expected_status is not None else ""
        return OpticsError(
            Code.E0401,
            message=(
                f"No {method_part}network response matching '{safe_pattern}'{status_part} "
                f"arrived within {timeout_s:g}s; recent responses: {seen}"
            ),
        )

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

    async def _on_page_closed(self, page: Page):
        if page is not self.page or self._context is None:
            return
        open_pages = [p for p in self._context.pages if not p.is_closed()]
        if not open_pages:
            return
        opener = await page.opener()
        self.page = opener if opener in open_pages else open_pages[-1]
        await self.page.bring_to_front()

    def _launch_options(self, channel: str | None = None) -> dict:
        channel = channel or self._setting("channel", None)
        options = {"channel": channel} if channel else {}
        if self._setting("browser", "chromium") != "chromium":
            return options
        # Sites block a browser that reports navigator.webdriver; Playwright's own MCP hides it the same way.
        return options | {
            "args": ["--disable-blink-features=AutomationControlled"], "ignore_default_args": ["--enable-automation"],
        }

    async def _open_persistent(self, browser_type):
        """Launch with a user data directory: ``user_data_dir`` as is, or a copy of the local ``profile``."""
        if self._setting("storage_state", None):
            raise OpticsError(Code.E0501, "storage_state applies to a new context; a profile or user_data_dir has its own")
        options = self._launch_options()
        user_data = self._setting("user_data_dir", None)
        choice = self._setting("profile", None)
        if choice:
            if user_data:
                raise OpticsError(Code.E0501, "Set profile or user_data_dir, not both")
            profile = playwright_profiles.find_profile(str(choice), self._setting("channel", ""))
            self._profile_copy = pathlib.Path(tempfile.mkdtemp(prefix="optics-profile-"))
            playwright_profiles.copy_sign_in_state(profile, self._profile_copy)
            user_data = self._profile_copy
            options = self._launch_options(profile.channel)
            options["args"] = [*options.get("args", []), f"--profile-directory={profile.directory}"]
            # Playwright's mock keychain cannot decrypt the copied cookies; the OS keychain can.
            options["ignore_default_args"] = [
                *options.get("ignore_default_args", []), "--use-mock-keychain", "--password-store=basic",
            ]
        internal_logger.info("[Playwright] Launching browser with a user data directory")
        self._context = await browser_type.launch_persistent_context(
            str(pathlib.Path(user_data).expanduser()), headless=self._setting("headless", False),
            **options, **self._context_options(),
        )
        pages = self._context.pages
        self.page = pages[0] if pages else await self._context.new_page()

    async def _open_electron(self, browser_type):
        """Start the Electron app in ``app`` and drive its windows over CDP."""
        clash = next((k for k in ("url", "profile", "device", "storage_state", "channel") if self._setting(k, None)), None)
        if clash:
            raise OpticsError(Code.E0501, f"{clash} applies to a browser, not to the Electron app in app")
        if self._setting("browser", "chromium") != "chromium":
            raise OpticsError(Code.E0501, "An Electron app is Chromium; set browser: chromium or leave it out")
        user_data = self._setting("user_data_dir", None)
        self._electron = ElectronApp(
            self._project_file(self._setting("app", None)), list(self._setting("args", None) or []),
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

    async def _open_new_context(self):
        options = self._context_options()
        if self._setting("storage_state", None):
            options["storage_state"] = self._storage_state()
        self._context = await self._browser.new_context(**options)
        self.page = await self._context.new_page()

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

    async def _open_remote(self, browser_type, remote: RemoteBrowser):
        internal_logger.info(
            "[Playwright] Connecting to remote browser at %s over %s", utils.redact_url(remote.url), remote.protocol
        )
        connect = getattr(browser_type, self._CONNECT_METHODS[remote.protocol])
        # Expanded values are never bound to a local: tracebacks can be logged with locals.
        # Any Playwright error from here on can repeat the endpoint, not only connect's.
        try:
            self._browser = await connect(
                expand_env(remote.url), headers=remote.expanded_headers(), timeout=self._connect_timeout_ms()
            )
            if remote.context == "existing" and self._browser.contexts:
                self._context = self._browser.contexts[0]
                pages = self._context.pages
                self.page = pages[0] if pages else await self._context.new_page()
                # A tab the browser never activated draws no frames, so screenshots of it time out.
                await self.page.bring_to_front()
            else:
                await self._open_new_context()
            return
        except PlaywrightError as e:
            message = remote.mask(str(e))
        raise OpticsError(Code.E0102, message)

    async def _launch_other_app_async(self, app_name: str, event_name=None):
        """
        Launch another app in a new tab (not a new window).
        Creates a new page in the existing browser context.
        """
        try:
            if self._context is None:
                # If no context exists, initialize browser first
                internal_logger.info("[Playwright] No existing context, initializing browser")
                await self._launch_app_async(None, event_name=event_name)

            # Create a new page (tab) in the existing context
            internal_logger.debug("[Playwright] Creating new tab for %s", app_name)
            self.page = await self._context.new_page()

            # Navigate to the new URL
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

    def launch_other_app(self, app_name: str, event_name=None):
        return self.run(
            self._launch_other_app_async(app_name, event_name=event_name),
            timeout_s=self._launch_budget_s(),
        )

    async def _navigate_to(self, url: str):
        """
        Navigate to a URL with configurable timeout and wait condition.
        If navigation times out but the URL is reached, continue with a warning.
        """
        if not self.page:
            raise OpticsError(Code.E0102, self.PAGE_NOT_INITIALIZED_MSG)

        timeout_ms = self._navigation_timeout_ms()
        wait_until = self._setting("navigation_wait_until", "domcontentloaded")

        try:
            await self.page.goto(url, timeout=timeout_ms, wait_until=wait_until)
        except PlaywrightTimeoutError as e:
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

    def window_titles(self) -> list[str]:
        return [title for _, title in self.run(self._titled_pages())]

    def switch_window(self, title: str) -> None:
        self.run(self._switch_window_async(title))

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
        await self.page.bring_to_front()

    async def _close_window_async(self, title: Optional[str]) -> None:
        page = await self._page_titled(title) if title else self.page
        if page is None:
            raise OpticsError(Code.E0102, self.PAGE_NOT_INITIALIZED_MSG)
        await page.close()

    def handle_dialogs(self, accept: bool, text: Optional[str] = None) -> None:
        self._dialog_answer = (accept, text)

    def dialog_message(self) -> Optional[str]:
        return self._dialog_message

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

    def execute_main_script(self, script: str) -> Any:
        if self._electron is None:
            self._unsupported("execute_main_script")
        return self.run(self._electron.evaluate(script))

    def get_app_version(self) -> str:
        return "get_app_version not supported for Playwright"


    def _normalize_locator(self, element):
        """
        Normalize a selector string for Playwright locator.

        If element is already a Playwright locator object, return it as-is.
        If element is a string and is an XPath, prefix it with 'xpath='.
        Otherwise, return the string as-is.

        Args:
            element: String selector or Playwright locator object

        Returns:
            String selector (with xpath= prefix if needed) or locator object
        """
        # If it's already a locator object, return as-is
        if not isinstance(element, str):
            return element

        # Check if it's an XPath selector
        element_type = utils.determine_element_type(element)
        if element_type == "XPath":
            # If it doesn't already have the xpath= prefix, add it
            if not element.lower().startswith("xpath="):
                return f"xpath={element}"

        return element

    # =====================================================
    # PRESS / CLICK
    # =====================================================

    def press_element(self, element: str, repeat: int = 1, event_name=None):
        timeout_s = self.element_timeout_s()
        self.run(
            self._press_element_async(element, repeat, timeout_s, event_name=event_name),
            timeout_s=self._call_budget_s(timeout_s * (int(repeat) + 1)),
        )

    def select_option(self, element: Any, option: str, event_name: Optional[str] = None) -> bool:
        return self.run(
            self._select_option_async(element, option, event_name),
            timeout_s=self._call_budget_s(self.element_timeout_s()),
        )

    async def _select_option_async(self, element: Any, option: str, event_name: Optional[str]) -> bool:
        """An HTML select draws its options outside the page, so they cannot be pressed."""
        locator = self._as_locator(element)
        if await locator.evaluate("el => el.tagName") != "SELECT":
            return False
        await locator.select_option(label=option, timeout=self.element_timeout_s() * 1000)
        if event_name and self.event_sdk:
            self.event_sdk.capture_event(event_name)
        return True

    async def _press_element_async(self, element, repeat, timeout_s, event_name):
        locator = self._as_locator(element)
        timeout_ms = timeout_s * 1000
        zoomed = self._touch and await self._zoom() != 1
        for _ in range(int(repeat)):
            if zoomed:
                await self._tap_on_screen(locator, timeout_ms)
            else:
                await (locator.tap if self._touch else locator.click)(timeout=timeout_ms)

        if event_name and self.event_sdk:
            self.event_sdk.capture_event(event_name)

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

    def press_coordinates(self, x: int, y: int, event_name=None):
        self.run(self._press_at(x, y))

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

    def press_keycode(self, keycode: str, event_name=None):
        """Press a key by its web name, such as Escape, Enter, ArrowDown or Control+A."""
        self.run(self._press_key(self._web_key(keycode)))

        if event_name and self.event_sdk:
            self.event_sdk.capture_event(event_name)

    # =====================================================
    # TEXT INPUT
    # =====================================================

    def enter_text(self, text, event_name=None):
        self.run(self._type(self.page.keyboard, text))

    def enter_text_using_keyboard(self, text, event_name=None):
        self.run(self._type(self.page.keyboard, text))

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
        for exact in (True, False) if text else ():
            labelled = self.page.get_by_label(text, exact=exact)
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
        """The Playwright name of ``keycode``; case, ``<...>``, ``_`` and an Android ``KEYCODE_`` prefix are ignored."""
        if len(str(keycode)) == 1:
            return str(keycode)
        name = str(keycode).strip().strip("<>")
        if len(name) == 1 or "+" in name:
            return name
        folded = name.upper().removeprefix("KEYCODE_").replace("_", "").lower()
        folded = self._KEY_ALIASES.get(folded, folded)
        try:
            return self._SPECIAL_KEYS[SpecialKey(folded)]
        except (ValueError, KeyError):
            return name

    async def _press_key(self, key: str):
        try:
            await self.page.keyboard.press(key)
        except PlaywrightError as e:
            if "Unknown key" not in str(e):
                raise
            names = ", ".join(sorted(set(self._SPECIAL_KEYS.values())))
            raise OpticsError(Code.E0403, f"Unknown key {key!r}; use a web key name: {names}, or a character") from None

    def _key_name(self, key: SpecialKey) -> str:
        if key not in self._SPECIAL_KEYS:
            self._unsupported(f"<{key.value}>")
        return self._SPECIAL_KEYS[key]

    def clear_text(self, event_name=None):
        self.run(self.page.keyboard.press("ControlOrMeta+A"))
        self.run(self.page.keyboard.press("Backspace"))

    def clear_text_element(self, element: str, event_name=None):
        self.run(self._clear_async(self._as_locator(element)), timeout_s=self._call_budget_s(self.element_timeout_s()))

    async def _clear_async(self, locator):
        await (await self._field_for(locator)).fill("")

    def _as_locator(self, element):
        """A locator for a selector string. Element sources already return a
        Locator, which must not be wrapped in page.locator() again."""
        normalized = self._normalize_locator(element)
        return self.page.locator(normalized) if isinstance(normalized, str) else normalized

    # =====================================================
    # SCROLL / SWIPE
    # =====================================================

    def swipe(self, x, y, direction, swipe_length, event_name=None):
        delta = swipe_length if direction == "down" else -swipe_length
        self.run(self._scroll_by(delta))

    def swipe_percentage(self, x_per: int, y_per: int, direction: str, swipe_length_percentage: int, event_name=None):
        self.run(self._swipe_percentage_async(direction, swipe_length_percentage))

    async def _swipe_percentage_async(self, direction: str, swipe_length_percentage: int):
        vp = await self._viewport()
        delta = int(vp["height"] * swipe_length_percentage / 100)
        if direction != "down":
            delta = -delta
        await self._scroll_by(delta)

    def swipe_element(self, element: str, direction: str, swipe_length: int, event_name=None):
        """
        Playwright-safe swipe_element:
        Translates swipe into scroll on the element's nearest scrollable container.
        """

        if not self.page:
            raise RuntimeError(self.PAGE_NOT_INITIALIZED_MSG)

        # 🔒 Web rule: swipe == scroll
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

        # Calculate scroll delta
        delta = swipe_length if direction == "down" else -swipe_length

        # Scroll nearest scrollable parent
        await locator.evaluate(
            """(el, delta) => {
                let node = el;
                while (node) {
                    if (node.scrollHeight > node.clientHeight) {
                        node.scrollBy(0, delta);
                        return;
                    }
                    node = node.parentElement;
                }
                window.scrollBy(0, delta);
            }""",
            delta
        )


    def scroll(self, direction: str = "down", pixels: int = 120, event_name=None):
        delta_x, delta_y = {"down": (0, pixels), "right": (pixels, 0), "left": (-pixels, 0)}.get(
            direction, (0, -pixels)
        )
        for _ in range(2):
            self.run(self._scroll_by(delta_y, delta_x))
            self.run(self.page.wait_for_timeout(120))


    # =====================================================
    # GETTERS / TERMINATION
    # =====================================================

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
        if await self.page.opener() is not None and not await self.page.evaluate(self._CAN_GO_BACK_SCRIPT):
            # Back in a tab another page opened closes it, as a mobile browser does.
            await self.page.close()
            return
        await self.page.go_back(
            timeout=self._navigation_timeout_ms(),
            wait_until=self._setting("navigation_wait_until", "domcontentloaded"),
        )

    def is_element_enabled(self, element: Any) -> bool:
        return self.run(self._as_locator(element).is_enabled(), timeout_s=self._call_budget_s(self.element_timeout_s()))

    def is_element_checked(self, element: Any) -> bool:
        return self.run(self._as_locator(element).is_checked(), timeout_s=self._call_budget_s(self.element_timeout_s()))

    def get_text_element(self, element: str) -> str:
        return self.run(
            self._as_locator(element).evaluate(utils.TEXT_OR_VALUE_JS),
            timeout_s=self._call_budget_s(self.element_timeout_s()),
        )

    def force_terminate_app(self, app_name: str, event_name=None):
        raise NotImplementedError("force_terminate_app not supported")

    def terminate(self):
        self.run(self._terminate_async())

    def _detach_response_listeners(self, context: Any, pages: list[Any]) -> None:
        if context is not None and hasattr(context, "remove_listener"):
            context.remove_listener("response", self._on_response)
        for page in pages:
            if hasattr(page, "remove_listener"):
                page.remove_listener("response", self._on_response)

    async def _cleanup_resources(self):
        """Close the browser, ending any remote session but leaving an adopted context's tabs open, then stop Playwright."""
        browser, pw, copy, electron = self._browser or self._context, self._pw, self._profile_copy, self._electron
        watched_context, watched_pages = self._network_context, list(self._network_pages)
        self._detach_response_listeners(watched_context, watched_pages)
        self.page = self._context = self._browser = self._pw = self._profile_copy = self._electron = None
        self._network_context = None
        self._network_pages.clear()
        self._downloads = []
        self._network_clear_generation += 1
        self._network_responses.clear()
        self._network_body_bytes = 0
        self._consumed_response_ids.clear()
        self._pending_body_events.clear()
        self._notify_network_waiters()
        try:
            if browser is not None:
                await browser.close()
        except Exception as e:
            internal_logger.warning("[Playwright] Error closing the browser: %s", e)
        finally:
            if copy is not None:
                shutil.rmtree(copy, ignore_errors=True)
            if electron is not None:
                # Closing the CDP connection leaves the app running.
                try:
                    await asyncio.to_thread(electron.stop)
                except Exception as e:
                    internal_logger.warning("[Playwright] Error stopping the Electron app: %s", e)
            # Also on cancellation: stopping Playwright ends its driver and any connection a stuck close left open.
            try:
                if pw is not None:
                    await pw.stop()
            except Exception as e:
                internal_logger.warning("[Playwright] Error stopping Playwright: %s", e)

    async def _terminate_async(self):
        internal_logger.info("[Playwright] Terminating session")
        await self._cleanup_resources()
        if self.event_sdk:
            self.event_sdk.send_all_events()
        internal_logger.info("[Playwright] Session terminated successfully")

    def get_driver_session_id(self):
        return None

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
        return self.run(self._execute_script_async(script, *args, event_name=event_name))

    async def _execute_script_async(self, script: str, *args, event_name: Optional[str] = None) -> Any:
        """Async helper for execute_script."""
        if not self.page:
            raise OpticsError(Code.E0102, self.PAGE_NOT_INITIALIZED_MSG)

        if event_name and self.event_sdk:
            self.event_sdk.capture_event(event_name)

        try:
            result = await self._evaluate(script, args)
            internal_logger.debug(f"[Playwright] Executed script: {script[:100]}...")  # Log first 100 chars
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
