import asyncio
import json
import os
import pathlib
import re
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from typing import Optional, Any
from urllib.parse import urlsplit
from playwright.async_api import (
    async_playwright,
    Dialog,
    Download,
    Page,
    Error as PlaywrightError,
    TimeoutError as PlaywrightTimeoutError,
)
from optics_framework.common.config_handler import env_names, expand_env
from optics_framework.common.driver_interface import DriverInterface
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
        self._context.on("page", self._on_page_opened)
        for page in self._context.pages:
            self._watch(page)

    def _on_page_opened(self, page: Page):
        self._watch(page)
        self.page = page

    def _watch(self, page: Page):
        page.on("close", self._on_page_closed)
        page.on("dialog", self._on_dialog)
        page.on("download", self._on_download)

    def _on_download(self, download: Download):
        self._downloads.append(download)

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
        try:
            opener = await page.opener()
        except PlaywrightError:
            opener = None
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
        try:
            await locator.select_option(label=option, timeout=self.element_timeout_s() * 1000)
        except PlaywrightTimeoutError as exc:
            raise OpticsError(Code.E0201, f"Could not select option {option!r} in the native dropdown") from exc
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
        if self.event_sdk:
            self.event_sdk.send_all_events()

    async def _cleanup_resources(self):
        """Close the browser, ending any remote session but leaving an adopted context's tabs open, then stop Playwright."""
        browser, pw, copy, electron = self._browser or self._context, self._pw, self._profile_copy, self._electron
        self.page = self._context = self._browser = self._pw = self._profile_copy = self._electron = None
        self._downloads = []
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
        internal_logger.info("[Playwright] Session terminated successfully")

    def get_driver_session_id(self):
        return None

    @property
    def supports_session_migration(self) -> bool:
        """Remote CDP browsers using an existing context and open active tab can migrate."""
        remote = self._remote()
        return bool(
            remote is not None
            and remote.protocol == "cdp"
            and remote.context == "existing"
            and self._browser is not None
            and self.page is not None
            and not self.page.is_closed()
        )

    async def _page_target_id_async(self, context: Any, page: Any) -> tuple[Optional[str], bool]:
        """Return ``(targetId, probe_ok)`` for ``page`` so closed tabs stay distinct from probe errors."""
        cdp = None
        try:
            cdp = await context.new_cdp_session(page)
            info = await cdp.send("Target.getTargetInfo")
            target_info = info.get("targetInfo") if isinstance(info, dict) else None
            target_id = target_info.get("targetId") if isinstance(target_info, dict) else None
            return (str(target_id) if target_id else None), bool(target_id)
        except Exception:
            return None, False
        finally:
            if cdp is not None:
                try:
                    await cdp.detach()
                except Exception as exc:
                    internal_logger.debug("[Playwright] Failed to detach CDP helper session: %s", exc)

    async def _probe_reattach_target_async(self) -> tuple[Optional[str], Optional[str], bool]:
        """Read ``(page.url, targetId, probe_ok)`` atomically on the Playwright loop."""
        page = self.page
        ctx = getattr(page, "context", None) if page is not None else self._context
        if ctx is None:
            ctx = self._context
        if page is None or page.is_closed() or ctx is None:
            return None, None, False
        active_page_url = page.url
        target_id, probe_ok = await self._page_target_id_async(ctx, page)
        return active_page_url, target_id, probe_ok

    def get_reattach_params(self, *, strict: bool = False) -> dict[str, Any]:
        """Return CDP endpoint and active tab identity when backed by a live remote CDP session."""
        if not self.supports_session_migration:
            return {}
        url = str(self.config["url"])
        active_page_url, active_target_id, probe_ok = self.run(self._probe_reattach_target_async())
        if strict and (not probe_ok or not active_target_id):
            raise OpticsError(
                Code.E0102,
                "Failed to verify active CDP tab target ID for session migration.",
            )
        return {
            "session_id": url,
            "executor_url": url,
            "capabilities": {
                "protocol": "cdp",
                "context": "existing",
                "browser": self._setting("browser", "chromium"),
                "active_page_url": active_page_url,
                "active_target_id": active_target_id,
            },
        }

    def detach(self) -> None:
        """Disconnect from a remote CDP browser without ending external tabs; sticky sessions terminate."""
        if self.supports_session_migration:
            self.run(self._terminate_async())
        else:
            self.terminate()

    def attach_to_existing(self, reattach_params: dict[str, Any], *, strict: bool = True) -> None:
        """Reattach to an existing remote Chromium browser over CDP without opening a fresh browser."""
        executor_url = reattach_params.get("executor_url") or reattach_params.get("session_id") or self.config.get("url")
        if not executor_url:
            raise OpticsError(Code.E0104, message="Cannot reattach Playwright driver without a CDP endpoint URL.")
        caps = dict(self.config.get("capabilities") or {})
        extra_caps = reattach_params.get("capabilities") or {}
        if isinstance(extra_caps, dict):
            for key in ("protocol", "context", "browser"):
                if key in extra_caps and key not in caps:
                    caps[key] = extra_caps[key]
        caps.setdefault("protocol", "cdp")
        caps.setdefault("context", "existing")
        self.config = {**self.config, "url": str(executor_url), "capabilities": caps}
        remote = self._remote()
        if remote is None or remote.protocol != "cdp" or remote.context != "existing":
            raise OpticsError(Code.E0102, message="Playwright reattachment requires protocol='cdp' and context='existing'.")
        active_page_url = extra_caps.get("active_page_url") if isinstance(extra_caps, dict) else None
        active_target_id = extra_caps.get("active_target_id") if isinstance(extra_caps, dict) else None
        self.run(
            self._attach_cdp_async(
                remote,
                active_page_url,
                active_target_id,
                strict=strict,
            ),
            timeout_s=self._launch_budget_s(),
        )

    async def _find_page_by_target_id(self, pages: list[Any], active_target_id: str) -> tuple[Any, bool]:
        all_probes_ok = True
        for candidate in pages:
            ctx = getattr(candidate, "context", None) or self._context
            target_id, probe_ok = await self._page_target_id_async(ctx, candidate)
            if not probe_ok:
                all_probes_ok = False
            elif target_id == active_target_id:
                return candidate, True
        return None, all_probes_ok

    async def _reattach_page_by_target_id(self, pages: list[Any], active_target_id: str, *, strict: bool) -> Any:
        matched, all_probes_ok = await self._find_page_by_target_id(pages, active_target_id)
        if matched is not None:
            return matched
        if strict:
            msg = (
                "Exported CDP tab is no longer open to reattach to."
                if all_probes_ok
                else "Failed to probe CDP tab identity during reattachment."
            )
            raise OpticsError(Code.E0102, msg, meta={"dead_backend": True} if all_probes_ok else None)
        return None

    async def _select_reattach_page_async(
        self,
        pages: list[Any],
        active_page_url: Optional[str],
        active_target_id: Optional[str],
        *,
        strict: bool,
    ) -> Any:
        if strict:
            if not pages:
                raise OpticsError(
                    Code.E0102,
                    "Remote CDP browser context has no open pages to reattach to.",
                    meta={"dead_backend": True},
                )
            if not active_target_id:
                raise OpticsError(
                    Code.E0102,
                    "Strict CDP reattachment requires active_target_id.",
                )
            return await self._reattach_page_by_target_id(pages, active_target_id, strict=True)
        if active_target_id:
            matched = await self._reattach_page_by_target_id(pages, active_target_id, strict=False)
            if matched is not None:
                return matched
        if active_page_url:
            matched_by_url = next((p for p in pages if p.url == active_page_url), None)
            if matched_by_url is not None:
                return matched_by_url
        return pages[0] if pages else await self._context.new_page()

    async def _attach_cdp_async(
        self,
        remote: RemoteBrowser,
        active_page_url: Optional[str],
        active_target_id: Optional[str] = None,
        *,
        strict: bool,
    ) -> None:
        await self._cleanup_resources()
        try:
            self._pw = await async_playwright().start()
            browser_type = getattr(self._pw, self._setting("browser", "chromium"))
            self._browser = await browser_type.connect_over_cdp(
                expand_env(remote.url), headers=remote.expanded_headers(), timeout=self._connect_timeout_ms()
            )
            contexts = self._browser.contexts
            if not contexts:
                raise OpticsError(
                    Code.E0102,
                    "Remote CDP browser has no active context to reattach to.",
                    meta={"dead_backend": True},
                )
            self._context = contexts[0]
            pages = [p for ctx in contexts for p in ctx.pages if not p.is_closed()]
            self.page = await self._select_reattach_page_async(
                pages, active_page_url, active_target_id, strict=strict
            )
            matched_ctx = getattr(self.page, "context", None)
            if matched_ctx is not None:
                self._context = matched_ctx
            await self.page.bring_to_front()
            self._context.set_default_timeout(self.element_timeout_s() * 1000)
            self._follow_pages()
        except OpticsError:
            await self._cleanup_resources()
            raise
        except PlaywrightError as e:
            await self._cleanup_resources()
            msg = str(e)
            is_dead = "has been closed" in msg
            raise OpticsError(
                Code.E0102,
                remote.mask(msg),
                meta={"dead_backend": True} if is_dead else None,
            ) from None
        except BaseException:
            await self._cleanup_resources()
            raise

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
