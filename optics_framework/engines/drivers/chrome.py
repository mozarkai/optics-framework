"""The ``chrome`` driver: the user's own Chromium browser, driven through the Optics Chrome Bridge extension."""

from __future__ import annotations

import base64
import os
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import wraps
from typing import Any

from pydantic import ValidationError

from optics_framework.common import poll_wait, utils
from optics_framework.common.driver_interface import DriverInterface, ScreenChange
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.eventSDK import EventSDK
from optics_framework.common.logging_config import execution_logger, internal_logger
from optics_framework.common.models import invalid_fields
from optics_framework.common.popup_screen import BlankScreen, PopupScreen
from optics_framework.common.session_liveness import raise_if_session_dead
from optics_framework.common.session_logs import LogRecord, SessionLog, log_record
from optics_framework.common.utils import SpecialKey
from optics_framework.engines.drivers.chrome_bridge.client import (
    BridgeClient,
    BridgeError,
    BridgeNotConnectedError,
)
from optics_framework.engines.drivers.chrome_bridge.connect import (
    ChromeCapabilities,
    check_origin_allowed,
    connect_browser,
    connect_error,
    refuse_paused,
    wire_code,
)
from optics_framework.engines.drivers.chrome_bridge.install import describe
from optics_framework.engines.drivers.chrome_bridge.locator import ChromeElement, parse_locator
from optics_framework.engines.drivers import mac_front
from optics_framework.engines.drivers.chrome_network import NEEDS_CAPTURE, NETWORK_BUFFERS, ChromeNetwork
from optics_framework.engines.drivers.playwright_popup import PlaywrightPopupScreen
from optics_framework.engines.drivers.web_keys import WEB_KEYS, key_names, written_key

_LOCK_TTL_MS = 60_000
_CLOSE_TIMEOUT_MS = 5_000
_POLL_INTERVAL_S = 0.2
_MATCHES = 50

_TABS_CLOSE = "tabs.close"
_BRIDGE_INFO = "bridge.info"
_CDP_CLICK = "cdp.click"
_CDP_KEY = "cdp.key"
_PAGE_TYPE = "page.type"
_PAGE_CLIPBOARD = "page.clipboard"


_MODIFIERS = {
    "ctrl": "Control",
    "control": "Control",
    "shift": "Shift",
    "alt": "Alt",
    "option": "Alt",
    "meta": "Meta",
    "cmd": "Meta",
    "command": "Meta",
}

_SCROLL_DIRECTIONS: dict[str, tuple[int, int]] = {
    "down": (0, 1),
    "up": (0, -1),
    "right": (1, 0),
    "left": (-1, 0),
}

_PASSKEY = {"protocol": "ctap2", "transport": "internal", "hasResidentKey": True, "hasUserVerification": True,
            "isUserVerified": True, "automaticPresenceSimulation": True}
_SCROLL_ONE_SCREEN = """const at = [scrollX, scrollY], end = document.documentElement.scrollHeight - innerHeight;
scrollBy({top: scrollY > 0 && scrollY >= end ? -innerHeight : innerHeight, behavior: 'instant'}); return at;"""

_ELEMENT_REFUSALS = frozenset({"element_gone", "not_found", "covered"})
_SESSION_LOST = frozenset({"not_connected", "no_tab", "version_skew", "unauthorized", "duplicate_instance", "control_disabled"})
_REFUSALS = {
    "element_gone": "The element is no longer on the page.",
    "not_found": "Chrome found no such element on the page.",
    "covered": "Another element covers the element, so a user could not press it",
    "not_actionable": "A user could not act on the element",
    "no_file_chooser": "The press opened no file chooser: the element is not a file field or the control that opens one.",
    "one_file_field": "Upload File gave more files than the field takes.",
    "dialog_open": "A browser dialog is open on the tab; use Handle Dialogs before the step that opens it.",
    "not_scriptable": "Chrome does not let extensions read this page (a browser page, the Chrome Web Store, or a file "
                      "the extension may not open).",
    "origin_blocked": "The page origin is outside capabilities.allowed_origins.",
    "script_error": "The script threw an error.",
    "timeout": "Chrome did not finish the request in time.",
    "message_too_large": "The data is larger than the Optics Chrome Bridge can carry.",
    "bad_params": "The Optics Chrome Bridge refused the request.",
    "not_connected": "The browser profile this run drives is no longer connected to Optics.",
    "no_tab": "The tab this run drives was closed.",
    "version_skew": "The Optics extension in the browser is another version than Optics; reload the Optics extension.",
    "unauthorized": "The Optics Chrome Bridge broker refused this client.",
    "duplicate_instance": "Another connection claims the browser profile this run drives.",
    "control_disabled": "Optics control is paused in the extension popup for this profile; turn on 'Allow Optics to control this profile'.",
    "ambiguous_target": "More than one connected browser profile matches.",
}


@dataclass
class _Tab:
    """A tab this session drives: one it opened (``owned``) or the user's tab it attached to."""

    owned: bool
    opener: int | None = None
    lock_id: str = ""
    log_seq: int = 0
    armed: bool = False
    click_front: int | None = None
    click_until: float = 0.0

    def recent_front(self) -> int | None:
        # None preserves the live target when sampling failed. Zero requests window order.
        return self.click_front if time.monotonic() < self.click_until else 0


def _scroll_delta(direction: str, pixels: int) -> tuple[int, int]:
    vec = _SCROLL_DIRECTIONS.get(direction.strip().lower())
    if vec is None:
        raise OpticsError(Code.E0403, f"Unsupported scroll direction '{direction}'. Use up, down, left, or right.")
    return vec[0] * pixels, vec[1] * pixels


def _special_key(key: SpecialKey) -> str:
    if key not in WEB_KEYS:
        raise OpticsError(Code.E0105, f"'<{key.value}>' is not supported by the Chrome driver.")
    return WEB_KEYS[key]


def _key_name(raw: str) -> str:
    """The key ``raw`` names; an unknown name is refused, since the extension would send a key no page sees."""
    key = written_key(raw)
    if key is None:
        raise OpticsError(Code.E0403, f"Unknown key '{raw}'. Use one character or a key name: {key_names()}.")
    return key if isinstance(key, str) else _special_key(key)


def _modifier(name: str, keycode: str) -> str:
    modifier = _MODIFIERS.get(name.strip().lower())
    if modifier is None:
        raise OpticsError(Code.E0403, f"Unknown modifier '{name}' in '{keycode}'. Use ctrl, shift, alt or meta.")
    return modifier


def _key_press(keycode: str | SpecialKey) -> dict[str, Any]:
    """The ``cdp.key`` params of a key name, a ``SpecialKey`` or a chord such as ``ctrl+a``."""
    if isinstance(keycode, SpecialKey):
        return {"key": _special_key(keycode)}
    raw = utils.strip_sensitive_prefix(str(keycode))
    raw = raw.strip() or raw[:1]
    parts = [part.strip() for part in raw.split("+")]
    if len(parts) < 2 or not all(parts):
        return {"key": _key_name(raw)}
    return {"key": _key_name(parts[-1]), "modifierKeys": [_modifier(name, raw) for name in parts[:-1]]}


def _refusal(exc: BridgeError, code: str) -> str:
    text = _REFUSALS.get(code, "The Optics Chrome Bridge extension failed.")
    if code == "covered" and exc.data.get("coveredBy"):
        return f"{text} ({exc.data['coveredBy']})"
    if code == "not_actionable" and exc.data.get("reason"):
        return f"{text}: it is {str(exc.data['reason']).replace('_', ' ')}"
    return text.rstrip(".")


def _mid_run_error(exc: BridgeError) -> OpticsError:
    """The Optics error for a bridge failure during a step (contract C1, mid-run column)."""
    code = wire_code(exc)
    if code in _SESSION_LOST:
        optics_code = Code.E0106
    elif code in _ELEMENT_REFUSALS:
        optics_code = Code.E0201
    elif code == "ambiguous_target":
        optics_code = Code.E0501
    elif code in ("no_file_chooser", "one_file_field"):
        # The press ran, so another press could repeat what it did.
        optics_code = Code.E0405
    else:
        optics_code = Code.E0401
    return OpticsError(optics_code, message=_refusal(exc, code), cause=exc)


def _network_conditions(offline: bool) -> list[Any]:
    return ["Network.emulateNetworkConditions", {"offline": offline, "latency": 0, "downloadThroughput": -1, "uploadThroughput": -1}]


def _color_scheme(*value: str) -> list[Any]:
    return ["Emulation.setEmulatedMedia", {"features": [{"name": "prefers-color-scheme", "value": v} for v in value]}]


def _tab_ref(value: Any) -> int | None:
    return value if isinstance(value, int) else None


def _network_action(method):
    """An action that may send requests or open a window: with capture on, a wait after it counts only the requests that
    start from it on, on the tab the run is on once it is done; in background mode, a window it opens gives the front
    back. A nested action does neither again."""

    @wraps(method)
    def marked(self: Chrome, *args: Any, **kwargs: Any) -> Any:
        if self._network_action_active:
            return method(self, *args, **kwargs)
        network = self._network
        self._network_action_active = True
        try:
            if network is not None:
                self._arm_network()
            result = method(self, *args, **kwargs)
            if network is not None and self._tab_id != network.tab:
                # The action moved the run to another tab, whose requests count from here on.
                self._arm_network()
            return result
        finally:
            self._network_action_active = False
            if self.capabilities.background:
                # Lookup can outlast the adoption watch. Cover a full interval after completion.
                self._popup_watch.extend(self._browser_pid, None)

    return marked


def _tab_gone(exc: OpticsError, tab_id: int | None = None) -> bool:
    """Whether ``exc`` says a tab closed: ``tab_id``, or any tab when none is given."""
    cause = exc.__cause__
    return isinstance(cause, BridgeError) and cause.code == "no_tab" and (tab_id is None or cause.data.get("tabId", tab_id) == tab_id)


class Chrome(DriverInterface):
    """Drives the user's real Chromium browser via the Optics Chrome Bridge extension."""

    DEPENDENCY_TYPE = "driver_sources"
    NAME = "chrome"

    def __init__(self, config: dict[str, Any], event_sdk: EventSDK | None = None) -> None:
        self.config = config or {}
        self.event_sdk = event_sdk
        raw_caps = self.config.get("capabilities") or {}
        try:
            self.capabilities = ChromeCapabilities.model_validate(raw_caps)
        except ValidationError as exc:
            raise OpticsError(
                Code.E0501,
                message=f"Invalid chrome capabilities: {invalid_fields(exc, raw_caps, 'capabilities')}",
            ) from exc
        if self.capabilities.background and sys.platform != "darwin":
            raise OpticsError(Code.E0501, message="background: true keeps the browser behind on macOS only")
        self._client = BridgeClient(auto_start=True)
        self._instance_id: str | None = None
        self._browser_pid: int | None = None
        self._browser_name = ""
        self._connect_failure: OpticsError | None = None
        self._launched = False
        self._tab_id: int | None = None
        self._tabs: dict[int, _Tab] = {}
        self._last_dialog_message: str | None = None
        self._clipboard_used = False
        self._logs = SessionLog()
        self._network = ChromeNetwork(self._rpc) if self.capabilities.capture_responses else None
        self._network_action_active = False
        self._popup_watch = mac_front.PopupWatch()
        self._held: dict[str, dict[str, Any]] = {}
        self._pending_releases: dict[str, tuple[list[Any], set[int]]] = {}

    @property
    def driver(self) -> BridgeClient | None:
        """The bridge client while a tab is bound; ``None`` before Launch App and after terminate."""
        return self._client if self._tab_id is not None else None

    def element_timeout_s(self) -> float:
        return self.capabilities.element_timeout_ms / 1000.0

    @staticmethod
    def is_dead_session_error(exc: BaseException) -> bool:
        return isinstance(exc, BridgeNotConnectedError)

    def uses_host_clipboard(self) -> bool:
        return True

    def session_notes(self) -> list[str]:
        if not self.capabilities.background or self._instance_id is None:
            return []
        return [mac_front.background_note(self._browser_pid is not None, "Optics does not bring its window to the front")]

    def _capture_event(self, event_name: str | None) -> None:
        if event_name and self.event_sdk:
            self.event_sdk.capture_event(event_name)

    def _payload(self, params: dict[str, Any] | None, timeout_ms: int) -> dict[str, Any]:
        payload = {"timeoutMs": timeout_ms, **(params or {})}
        if self.capabilities.allowed_origins:
            payload.setdefault("allowedOrigins", self.capabilities.allowed_origins)
        if self._tab_id is not None:
            payload.setdefault("tabId", self._tab_id)
        if self.capabilities.background:
            payload.setdefault("background", True)
        tab = self._tabs.get(payload.get("tabId"))
        if tab is not None and tab.lock_id:
            payload.setdefault("lockId", tab.lock_id)
        return payload

    def _remember_click(self, tab: _Tab, front: int | None) -> None:
        # A later reply can drain the opener's popup queue.
        tab.click_front = front if front != self._browser_pid else None
        tab.click_until = time.monotonic() + mac_front.WINDOW_WATCH_S
        if tab.click_front:
            self._popup_watch.extend(self._browser_pid, tab.click_front)

    def _request(self, method: str, params: dict[str, Any] | None, timeout_ms: int) -> Any:
        # Once a click opens a window, the window stack cannot identify a front app that had no visible windows.
        front = previous = None

        def remember_front() -> None:
            nonlocal front, previous
            if previous is not None:
                self._popup_watch.rollback(previous)
                previous = None
            front = mac_front.front_pid()
            if front and front != self._browser_pid:
                # Keep the sample for a replacement if this watch expires before the reply.
                previous = self._popup_watch.sample(front)

        # A user can switch apps while a disconnected extension is coming back.
        watch_click = self._browser_pid is not None and method in {"page.click", _CDP_CLICK}
        payload = self._payload(params, timeout_ms)
        tab = self._tabs.get(payload.get("tabId"))
        try:
            result = self._client.request(
                method,
                payload,
                timeout_s=timeout_ms / 1000.0 + 2.0,
                target=self._instance_id,
                reconnect_timeout_s=self.capabilities.connect_timeout_ms / 1000.0,
                before_send=remember_front if watch_click else None,
            )
        except BridgeError:
            if previous is not None:
                self._popup_watch.rollback(previous)
            raise
        if watch_click and tab is not None:
            self._remember_click(tab, front)
        self._record_notices(result)
        return result

    def _rpc(self, method: str, params: dict[str, Any] | None = None, *, timeout_ms: int | None = None) -> Any:
        """One bridge call on the bound tab; a closed bound tab moves the session to its opener and tries again."""
        try:
            return self._request(method, params, timeout_ms or self.capabilities.action_timeout_ms)
        except BridgeError as exc:
            if self._left_closed_tab(exc, params):
                return self._rpc(method, params, timeout_ms=timeout_ms)
            raise _mid_run_error(exc) from exc

    def _bound_tab(self) -> int:
        if self._tab_id is not None:
            return self._tab_id
        if self._launched:
            raise OpticsError(Code.E0106, message="This run has no open Chrome tab any more; Launch App opens one.")
        raise OpticsError(Code.E0101, message="The chrome driver has no tab yet; run Launch App first.")

    def _page_rpc(self, method: str, params: dict[str, Any] | None = None, *, timeout_ms: int | None = None) -> Any:
        self._bound_tab()
        return self._rpc(method, params, timeout_ms=timeout_ms)

    def connect(self) -> tuple[str, str] | None:
        """Pick the connected browser profile the capabilities name, launching or guiding once; a failure is kept."""
        if self._instance_id is None:
            if self._connect_failure is not None:
                raise self._connect_failure
            self._connect(launch=True)
        return (self.NAME, str(self._instance_id))

    def _connect(self, *, launch: bool) -> None:
        front = mac_front.front_pid() if self.capabilities.background else None
        try:
            conn = connect_browser(self._client, self.capabilities, launch=launch)
            self._opened(conn, front)
        except OpticsError as exc:
            self._connect_failure = exc
            raise
        except (BridgeError, OSError) as exc:
            self._connect_failure = connect_error(exc)
            raise self._connect_failure from exc
        self._connect_failure = None
        self._instance_id = str(conn["instanceId"])
        self._browser_name = str(conn.get("browserName") or conn.get("browser") or "Chromium")
        internal_logger.info("[Chrome] Connected to %s", describe(conn))
        if self.capabilities.background:
            try:
                self._keep_behind()
            except OpticsError:
                self._instance_id = None
                raise

    def _opened(self, conn: dict[str, Any], front: int | None) -> None:
        """Give the front back if opening the browser took it, then refuse a profile whose control is paused."""
        if self.capabilities.background:
            pid = conn.get("browserPid")
            self._browser_pid = pid if isinstance(pid, int) and pid > 0 else None
            if conn.get("opened") and front != self._browser_pid:
                mac_front.give_front_back(self._browser_pid, mac_front.START_WATCH_S, front, owner=self)
        refuse_paused(conn)

    def _keep_behind(self) -> None:
        """Refuse an extension too old to keep the browser behind."""
        if not self._rpc(_BRIDGE_INFO, {}).get("background"):
            raise OpticsError(
                Code.E0501,
                message="The Optics extension in the browser is older than this Optics and cannot keep the browser behind.",
                hint='Run "optics chrome setup", then reload the Optics extension.',
            )
        for note in self.session_notes():
            execution_logger.info(note)

    def _open_session(self) -> None:
        """Connect for a launch: after a kept failure, only to a profile that has connected since, without a new launch."""
        if self._instance_id is None and self._connect_failure is not None:
            self._connect(launch=False)
        self.connect()
        if self._tab_id is None:
            self._logs = SessionLog()

    def _lock_tab(self, tab_id: int) -> str:
        try:
            return self._client.acquire_lock(tab_id, target=str(self._instance_id), ttl_ms=_LOCK_TTL_MS)
        except BridgeError as exc:
            if exc.code == "locked":
                raise OpticsError(
                    Code.E0401,
                    message=f"Tab {tab_id} is in use by another Optics run (pid {exc.data.get('ownerPid')}).",
                    cause=exc,
                ) from exc
            raise _mid_run_error(exc) from exc

    def _take_tab(self, tab_id: int, *, owned: bool, opener: int | None = None) -> None:
        """Lock ``tab_id``, turn on its console capture, start its log cursor and act on it from now on."""
        # An attached tab starts clean: what its queue holds is from before this run.
        fresh = not owned and tab_id not in self._tabs
        tab = self._tabs.get(tab_id) or _Tab(owned=owned, opener=opener)
        if not tab.lock_id:
            tab.lock_id = self._lock_tab(tab_id)
        self._tabs[tab_id] = tab
        self._rpc("tabs.own", {"tabId": tab_id, "capture": True, "fresh": fresh})
        for held in self._held.values():
            self._rpc("cdp.hold", {"tabId": tab_id, **held})
        if not owned:
            tab.log_seq = int(self._rpc("page.logs", {"tabId": tab_id, "sinceSeq": None}).get("nextSeq") or 0)
        self._tab_id = tab_id

    def _attach_active_tab(self) -> None:
        active = self._rpc("tabs.active", {})
        self._take_tab(int(active["tab"]["id"]), owned=False)

    def _check_loaded(self, load: dict[str, Any]) -> None:
        """Refuse a page that Chrome did not start to show in time; one that is shown and still loads only warns."""
        if load.get("loaded") or load.get("dialog"):
            return
        limit = self.capabilities.navigation_timeout_ms
        if not load.get("committed"):
            raise OpticsError(Code.E0401, message=f"The page did not load within {limit} ms (navigation_timeout_ms).")
        internal_logger.warning("[Chrome] The page was still loading after %s ms; the run goes on.", limit)

    def _open_owned_tab(self, url: str | None) -> None:
        params: dict[str, Any] = {"url": url, "active": True, "holds": list(self._held.values())}
        if self._network is not None and url:
            # The tab opens blank and is armed before it loads the URL, so the requests the page makes as it loads count.
            params["network"] = NETWORK_BUFFERS
        created = self._rpc("tabs.create", params, timeout_ms=self.capabilities.navigation_timeout_ms)
        tab_id = int(created["tab"]["id"])
        try:
            self._check_loaded(created)
        except OpticsError:
            self._rpc(_TABS_CLOSE, {"tabId": tab_id}, timeout_ms=_CLOSE_TIMEOUT_MS)
            raise
        self._take_tab(tab_id, owned=True)
        if self._network is not None and url:
            self._network.opened(tab_id, created)

    def _navigate(self, url: str) -> bool:
        """Load ``url`` in the bound tab; False when that tab had closed, so the launch picks its tab again."""
        tab_id = self._bound_tab()
        if self._network is not None:
            self._network.arm(tab_id)
        try:
            load = self._rpc("page.navigate", {"tabId": tab_id, "url": url}, timeout_ms=self.capabilities.navigation_timeout_ms)
        except OpticsError as exc:
            if not _tab_gone(exc, tab_id):
                raise
            self._forget_tab(tab_id)
            return False
        self._check_loaded(load)
        return True

    def _fallback_tab(self, opener: int | None) -> int | None:
        if opener in self._tabs:
            return opener
        owned = [tab_id for tab_id, tab in self._tabs.items() if tab.owned]
        return (owned or list(self._tabs) or [None])[-1]

    def _release_lock(self, tab_id: int, tab: _Tab) -> None:
        if not tab.lock_id:
            return
        try:
            self._client.release_lock(tab_id, tab.lock_id)
        except BridgeError as exc:
            # The broker frees a lock when its holder ends or its time runs out.
            internal_logger.debug("[Chrome] The lock of tab %s was not released: %s", tab_id, exc.code)

    def _forget_tab(self, tab_id: int, opener: int | None = None) -> None:
        if self._network is not None:
            self._network.forget(tab_id)
        tab = self._tabs.pop(tab_id, None)
        if tab is not None:
            self._release_lock(tab_id, tab)
            opener = tab.opener if opener is None else opener
        if self._tab_id == tab_id:
            self._tab_id = self._fallback_tab(opener)

    def _left_closed_tab(self, exc: BridgeError, params: dict[str, Any] | None) -> bool:
        """After ``no_tab`` for the bound tab: forget it and say whether the session moved to another of its tabs."""
        closed = self._tab_id
        if exc.code != "no_tab" or closed is None or "tabId" in (params or {}) or exc.data.get("tabId", closed) != closed:
            return False
        self._forget_tab(closed, _tab_ref(exc.data.get("openerTabId")))
        return self._tab_id is not None

    def _on_notice(self, notice: dict[str, Any]) -> None:
        kind, tab_id, opener = notice.get("kind"), _tab_ref(notice.get("tabId")), _tab_ref(notice.get("openerTabId"))
        if kind == "dialog" and notice.get("message") is not None:
            self._last_dialog_message = str(notice["message"])
        elif kind == "popup" and tab_id is not None and tab_id not in self._tabs:
            self._adopt_popup(tab_id, opener)
        elif kind == "closed" and tab_id in self._tabs:
            self._forget_tab(tab_id, opener)

    def _adopt_popup(self, tab_id: int, opener: int | None) -> None:
        """Act on a popup from now on; one that closed before the run could take it is let go, and the run stays where it is."""
        try:
            self._take_tab(tab_id, owned=True, opener=opener)
            # An action that moves to the popup as it looks for its element sends its requests from the popup.
            self._arm_network()
        except OpticsError as exc:
            if not _tab_gone(exc, tab_id):
                raise
            self._forget_tab(tab_id)
        finally:
            if self.capabilities.background:
                # Taking ownership and arming capture can outlast the click sample.
                source = self._tabs.get(opener) if opener is not None else None
                self._popup_watch.extend(self._browser_pid, source.recent_front() if source else 0)

    def _record_notices(self, result: Any) -> None:
        if not isinstance(result, dict):
            return
        for notice in result.get("notices") or ():
            if isinstance(notice, dict):
                self._on_notice(notice)
        dialog = result.get("dialog")
        if isinstance(dialog, dict) and dialog.get("dialogMessage") is not None:
            self._last_dialog_message = str(dialog["dialogMessage"])

    def _session_tabs(self) -> list[dict[str, Any]]:
        """The briefs of the tabs this session drives, the bound one first."""
        self._bound_tab()
        tabs = [t for t in self._rpc("tabs.list", {}) or [] if t.get("id") in self._tabs]
        return sorted(tabs, key=lambda t: t.get("id") != self._tab_id)

    def _tab_titled(self, title: str) -> int:
        match = next((t for t in self._session_tabs() if t.get("title") == title), None)
        if match is None:
            raise OpticsError(Code.E0201, f"No tab of this run has the title {title!r}")
        return int(match["id"])

    def _attaches(self, url: str | None) -> bool:
        """Whether Launch App binds the user's active tab: always with ``tab: active``, without a URL with ``auto``."""
        return self.capabilities.tab == "active" or (self.capabilities.tab == "auto" and not url)

    def _navigates_bound_tab(self) -> bool:
        """Whether a URL launch may load in the bound tab: one Optics opened, or any with ``tab: active``."""
        bound = self._tabs.get(self._tab_id) if self._tab_id is not None else None
        return bound is not None and (bound.owned or self.capabilities.tab == "active")

    def _bind_for_launch(self, url: str | None) -> None:
        if self._tab_id is None and self._attaches(url):
            self._attach_active_tab()
        # The tab a closed popup leaves the run on is the user's when the run attached to it: it is not loaded over.
        while url and self._navigates_bound_tab():
            if self._navigate(url):
                return
        if url or self._tab_id is None:
            self._open_owned_tab(url)

    def _settle(self) -> None:
        if self.capabilities.settle_timeout_ms <= 0:
            return
        try:
            self._page_rpc("page.waitUntilIdle", {"idleMs": 250}, timeout_ms=self.capabilities.settle_timeout_ms)
        except OpticsError as exc:
            raise_if_session_dead(exc)
            internal_logger.debug("[Chrome] The page did not settle: %s", exc.code)

    @_network_action
    def launch_app(
        self,
        app_identifier: str | None = None,
        app_activity: str | None = None,  # noqa: ARG002
        event_name: str | None = None,
    ) -> str | None:
        if app_identifier:
            check_origin_allowed(app_identifier, self.capabilities.allowed_origins)
        self._open_session()
        self._bind_for_launch(app_identifier)
        self._launched = True
        self._settle()
        self._capture_event(event_name)
        return self.get_driver_session_id()

    @_network_action
    def launch_other_app(self, app_name: str, event_name: str | None = None) -> None:
        check_origin_allowed(app_name, self.capabilities.allowed_origins)
        self._open_session()
        self._open_owned_tab(app_name)
        self._launched = True
        self._capture_event(event_name)

    def _on_tabs(self, method: str, params: dict[str, Any]) -> None:
        for tab_id in list(self._tabs):  # NOSONAR - _forget_tab mutates _tabs
            try:
                self._rpc(method, {"tabId": tab_id, **params})
            except OpticsError as exc:
                if not _tab_gone(exc, tab_id):
                    raise
                self._forget_tab(tab_id)
        # The tab the run is on can be one that closed; the step then fails as any other step does.
        self._bound_tab()

    def _hold(self, key: str, commands: list[Any], undo: list[Any], data: Any = None) -> None:
        """Keep CDP ``commands`` in force on every tab of the run, and on each tab it takes later, until ``_release`` sends ``undo``."""
        self._bound_tab()
        self._pending_releases.pop(key, None)
        self._held[key] = {"key": key, "commands": commands, "data": data, "undo": undo}
        try:
            self._on_tabs("cdp.hold", self._held[key])
        except OpticsError:
            self._release(key)
            raise

    def _release_tabs(self, key: str, undo: list[Any], tab_ids: list[int]) -> None:
        failed: set[int] = set()
        refusals: list[OpticsError] = []
        for tab_id in tab_ids:
            try:
                self._rpc("cdp.release", {"tabId": tab_id, "key": key, "commands": undo})
            except OpticsError as exc:
                if _tab_gone(exc, tab_id):
                    self._forget_tab(tab_id)
                    continue
                refusals.append(exc)
                # Do not retry undo on a tab now held by another run.
                if not (isinstance(exc.__cause__, BridgeError) and exc.__cause__.code == "locked"):
                    failed.add(tab_id)
        if failed:
            self._pending_releases[key] = (undo, failed)
        self._bound_tab()
        if refusals:
            raise refusals[0]

    def _release(self, key: str) -> None:
        held = self._held.pop(key, None)
        pending = self._pending_releases.pop(key, None)
        if held is not None:
            self._release_tabs(key, held["undo"], list(self._tabs))  # NOSONAR - _forget_tab mutates _tabs
        elif pending is not None:
            undo, tabs = pending
            self._release_tabs(key, undo, [tab_id for tab_id in tabs if tab_id in self._tabs])

    @_network_action
    def set_network(self, state: str, event_name: str | None = None) -> None:
        """Take every tab of the run offline or back online; a tab it takes later goes offline when it takes it."""
        if state == "offline":
            self._hold("network", [["Network.enable", NETWORK_BUFFERS], _network_conditions(True)], [_network_conditions(False)])
        else:
            self._release("network")
        self._capture_event(event_name)

    def mock_response(self, url: str, status: int, body: str, content_type: str) -> None:
        mock = {"url": url, "status": status, "headers": [{"name": "Content-Type", "value": content_type}],
                "body": base64.b64encode(body.encode("utf-8")).decode("ascii")}
        others = [m for m in (self._held.get("mocks") or {}).get("data") or [] if m["url"] != url]
        only = {"patterns": [{"resourceType": "XHR"}, {"resourceType": "Fetch"}]}
        self._hold("mocks", [["Fetch.enable", only]], [["Fetch.disable", {}]], [mock, *others])

    def clear_mocks(self) -> None:
        self._release("mocks")

    def use_virtual_authenticator(self) -> None:
        self._hold("passkey", [["WebAuthn.enable", {}], ["WebAuthn.addVirtualAuthenticator", {"options": _PASSKEY}]], [])

    def vary_screen(self, change: ScreenChange, size: tuple[int, int] | None = None) -> Callable[[], None]:
        undo = self._change_screen(change, size)
        self._settle()
        return undo

    def _change_screen(self, change: ScreenChange, size: tuple[int, int] | None) -> Callable[[], None]:
        if change is ScreenChange.VIEWPORT:
            if size is None:
                raise OpticsError(Code.E0403, message="A viewport change needs a width and a height.")
            metrics = {"width": size[0], "height": size[1], "deviceScaleFactor": 0, "mobile": False}
            self._hold("viewport", [["Emulation.setDeviceMetricsOverride", metrics]], [["Emulation.clearDeviceMetricsOverride", {}]])
            return lambda: self._release("viewport")
        if change is ScreenChange.COLOR_SCHEME:
            dark = self.execute_script("return matchMedia('(prefers-color-scheme: dark)').matches")
            self._hold("color_scheme", [_color_scheme("light" if dark else "dark")], [_color_scheme()])
            return lambda: self._release("color_scheme")
        if change is ScreenChange.SCROLL:
            x, y = self.execute_script(_SCROLL_ONE_SCREEN)
            return lambda: self.execute_script(f"scrollTo({{left: {x}, top: {y}, behavior: 'instant'}})")
        self.execute_script("location.reload()")
        return lambda: None

    def _arm_network(self) -> None:
        if self._network is not None and self._tab_id is not None:
            self._network.arm(self._tab_id)

    def supports(self, capability: str) -> bool:
        if capability == "wait_for_response":
            return self._network is not None
        return super().supports(capability)

    def wait_for_response(self, url: str, method: str | None, status: int | None, timeout_s: float) -> dict[str, Any]:
        if self._network is None:
            raise OpticsError(Code.E0105, message=NEEDS_CAPTURE)
        return self._network.wait(self._bound_tab(), url, method, status, timeout_s)

    def get_app_version(self) -> str:
        self.connect()
        info = self._rpc(_BRIDGE_INFO, {})
        return f"{self._browser_name} (Optics Chrome Bridge {info['version']})"

    def get_driver_session_id(self) -> str | None:
        return f"chrome:{self._instance_id}:{self._tab_id}" if self._instance_id else None

    def get_window_size(self) -> dict[str, int]:
        viewport = self._page_rpc(_BRIDGE_INFO, {"viewport": True}).get("viewport") or {}
        if not (viewport.get("width") and viewport.get("height")):
            raise OpticsError(Code.E0401, message="Chrome did not report the size of the tab's viewport.")
        return {"width": int(viewport["width"]), "height": int(viewport["height"])}

    def window_titles(self) -> list[str]:
        return [str(t.get("title") or "") for t in self._session_tabs()]

    @_network_action
    def switch_window(self, title: str) -> None:
        tab_id = self._tab_titled(title)
        self._rpc("tabs.select", {"tabId": tab_id})
        self._tab_id = tab_id

    @_network_action
    def close_window(self, title: str | None = None) -> None:
        if title is not None:
            self._close_tab(self._tab_titled(title))
        elif self._tab_id is not None:
            self._close_tab(self._tab_id)

    def _close_tab(self, tab_id: int) -> None:
        self._rpc(_TABS_CLOSE, {"tabId": tab_id}, timeout_ms=_CLOSE_TIMEOUT_MS)
        self._forget_tab(tab_id)

    def _hand_back(self, tab_id: int, tab: _Tab) -> None:
        if tab.owned:
            self._rpc(_TABS_CLOSE, {"tabId": tab_id}, timeout_ms=_CLOSE_TIMEOUT_MS)
            return
        if tab.armed:
            self._rpc("dialog.disarm", {"tabId": tab_id})
        self._rpc("tabs.disown", {"tabId": tab_id})

    def _let_go_of(self, tab_id: int, tab: _Tab) -> bool:
        """Close or hand back one tab; False when the browser profile is gone, so no other tab is left to close."""
        try:
            self._hand_back(tab_id, tab)
        except OpticsError as exc:
            if exc.code != Code.E0106:
                raise
            return _tab_gone(exc)
        return True

    def _let_go_of_tabs(self) -> None:
        """Let go of every tab, also after one refuses (another run holds it now); the first refusal is raised at the end."""
        refusals: list[OpticsError] = []
        for tab_id, tab in self._tabs.items():
            try:
                if not self._let_go_of(tab_id, tab):
                    break
            except OpticsError as exc:
                refusals.append(exc)
        if refusals:
            raise refusals[0]

    def force_terminate_app(self, app_name: str, event_name: str | None = None) -> None:  # noqa: ARG002
        self.terminate()
        self._capture_event(event_name)

    def terminate(self) -> None:
        """Close the tabs Optics opened, hand attached tabs back to the user and release every lock."""
        try:
            self._empty_clipboard()
            self._let_go_of_tabs()
        finally:
            for tab_id, tab in self._tabs.items():
                self._release_lock(tab_id, tab)
            self._tabs.clear()
            self._tab_id = None
            self._held.clear()
            self._pending_releases.clear()
            if self._network is not None:
                self._network.forget()
            self._popup_watch.stop()
            mac_front.stop_giving_back(self)

    def _resolve_target(self, element: Any) -> ChromeElement:
        """The element to act on; one found on a tab the run has left is refused, since its locator may name another element there."""
        found = element if isinstance(element, ChromeElement) else next(iter(self.locate_raw(str(element), visible_only=True)), None)
        if found is None:
            raise OpticsError(Code.E0201, f"Element not found: {element}")
        if found.tab_id not in (None, self._bound_tab()):
            raise OpticsError(Code.E0201, f"The element is on a tab that this run no longer acts on: {found.selector or found.xpath}")
        return found

    def _tab_rpc(self, tab_id: int | None, method: str, params: dict[str, Any], *, timeout_ms: int | None = None) -> Any:
        """A call for an element or a point of ``tab_id``; naming the tab keeps it off the opener when the tab closed after the lookup."""
        if tab_id is None:
            return self._page_rpc(method, params, timeout_ms=timeout_ms)
        try:
            return self._page_rpc(method, {"tabId": tab_id, **params}, timeout_ms=timeout_ms)
        except OpticsError as exc:
            if not _tab_gone(exc, tab_id):
                raise
            self._forget_tab(tab_id)
            if self._tab_id is None:
                raise
        # Raised after the except block, so the closed tab's E0106 is no cause: the run goes on in the opener.
        raise OpticsError(Code.E0201, message="The tab that held the element was closed.")

    def _element_rpc(self, method: str, element: Any, params: dict[str, Any] | None = None) -> Any:
        found = self._resolve_target(element)
        return self._tab_rpc(found.tab_id, method, {"target": found.target_dict(), "frameId": found.frame_id, **(params or {})})

    @_network_action
    def press_element(self, element: Any, repeat: int = 1, event_name: str | None = None) -> None:
        params = {"repeat": int(repeat or 1), "trusted": self.capabilities.trusted_input}
        result = self._element_rpc("page.click", element, params)
        if not params["trusted"] and any(n.get("kind") == "popupBlocked" for n in result.get("notices") or ()):
            # The page's handler has run, so a second press would repeat what it did.
            raise OpticsError(
                Code.E0405,
                message="Chrome blocked the popup that this press opened, because the press carried no user gesture.",
                hint="Set capabilities.trusted_input: true on the chrome driver; its presses open popups.",
            )
        self._capture_event(event_name)

    @_network_action
    def press_coordinates(self, coor_x: int, coor_y: int, event_name: str | None = None) -> None:
        self._page_rpc(_CDP_CLICK, {"x": coor_x, "y": coor_y, "clickCount": 1})
        self._capture_event(event_name)

    def _at_percentage(self, percentage_x: float, percentage_y: float, size: dict[str, int] | None = None) -> tuple[int, int]:
        size = size or self.get_window_size()
        return round(size["width"] * float(percentage_x) / 100.0), round(size["height"] * float(percentage_y) / 100.0)

    @_network_action
    def press_percentage_coordinates(
        self,
        percentage_x: float,
        percentage_y: float,
        repeat: int = 1,
        event_name: str | None = None,
    ) -> None:
        x, y = self._at_percentage(percentage_x, percentage_y)
        self._page_rpc(_CDP_CLICK, {"x": x, "y": y, "clickCount": int(repeat or 1)})
        self._capture_event(event_name)

    def _gesture_point(self, located: Any, *, scroll: bool = True, to_file_field: bool = False) -> tuple[int, int, int | None]:
        """Where to act on ``located``, and the tab an element's point was measured on."""
        if isinstance(located, tuple):
            return round(located[0]), round(located[1]), None
        found = self._resolve_target(located)
        point = self._element_rpc("page.actionPoint", found, {"scroll": scroll, "toFileField": to_file_field})
        return int(point["x"]), int(point["y"]), found.tab_id

    @_network_action
    def long_press(self, target: Any, seconds: float, event_name: str | None = None) -> None:
        x, y, tab = self._gesture_point(target)
        hold_ms = max(0, round(float(seconds) * 1000))
        self._tab_rpc(tab, "cdp.longPress", {"x": x, "y": y, "holdMs": hold_ms}, timeout_ms=self.capabilities.action_timeout_ms + hold_ms)
        self._capture_event(event_name)

    @_network_action
    def drag(self, source: Any, target: Any, event_name: str | None = None) -> None:
        has_point = isinstance(source, tuple) or isinstance(target, tuple)
        x1, y1, tab = self._gesture_point(source, scroll=not has_point)
        # Avoid scrolling target after source when both are already visible, or source's point would shift.
        try:
            x2, y2, drop_tab = self._gesture_point(target, scroll=False)
        except OpticsError as exc:
            raise_if_session_dead(exc)
            cause = exc.__cause__
            if has_point or not (isinstance(cause, BridgeError) and cause.data.get("reason") == "outside_viewport"):
                raise
            x2, y2, drop_tab = self._gesture_point(target, scroll=True)
            x1, y1, tab = self._gesture_point(source, scroll=False)
        self._tab_rpc(tab or drop_tab, "cdp.drag", {"x1": x1, "y1": y1, "x2": x2, "y2": y2})
        self._capture_event(event_name)

    @_network_action
    def enter_text(self, text: str | SpecialKey, event_name: str | None = None) -> None:
        if isinstance(text, SpecialKey):
            self._page_rpc(_CDP_KEY, _key_press(text))
        else:
            self._page_rpc(_PAGE_TYPE, {"target": None, "text": utils.strip_sensitive_prefix(str(text)), "replace": False})
        self._capture_event(event_name)

    @_network_action
    def enter_text_using_keyboard(self, text: str | SpecialKey, event_name: str | None = None) -> None:
        if isinstance(text, SpecialKey):
            self._page_rpc(_CDP_KEY, _key_press(text))
        else:
            self._page_rpc("cdp.type", {"text": utils.strip_sensitive_prefix(str(text))})
        self._capture_event(event_name)

    @_network_action
    def enter_text_element(self, element: Any, text: str | SpecialKey, event_name: str | None = None) -> None:
        if isinstance(text, SpecialKey):
            # A key goes to the field that has the focus.
            found = self._resolve_target(element)
            self._element_rpc(_PAGE_TYPE, found, {"focusOnly": True})
            self._tab_rpc(found.tab_id, _CDP_KEY, _key_press(text))
        else:
            self._element_rpc(_PAGE_TYPE, element, {"text": utils.strip_sensitive_prefix(str(text)), "replace": True})
        self._capture_event(event_name)

    @_network_action
    def clear_text(self, event_name: str | None = None) -> None:
        self._page_rpc("page.clear", {"target": None})
        self._capture_event(event_name)

    @_network_action
    def clear_text_element(self, element: Any, event_name: str | None = None) -> None:
        self._element_rpc("page.clear", element)
        self._capture_event(event_name)

    @_network_action
    def press_keycode(self, keycode: str, event_name: str | None = None) -> None:
        self._page_rpc(_CDP_KEY, _key_press(keycode))
        self._capture_event(event_name)

    @_network_action
    def select_option(self, element: Any, option: str, event_name: str | None = None) -> bool:
        if not self._element_rpc("page.selectOption", element, {"option": option}).get("handled"):
            return False
        self._capture_event(event_name)
        return True

    @_network_action
    def scroll(self, direction: str, duration: int = 300, event_name: str | None = None) -> None:
        dx, dy = _scroll_delta(direction, max(100, int(duration or 300)))
        self._page_rpc("page.scroll", {"dx": dx, "dy": dy})
        self._capture_event(event_name)

    def _wheel(self, x: int, y: int, direction: str, length: int, tab_id: int | None = None) -> None:
        dx, dy = _scroll_delta(direction, length)
        self._tab_rpc(tab_id, "cdp.wheel", {"x": x, "y": y, "dx": dx, "dy": dy})

    @_network_action
    def swipe(self, x_coor: int, y_coor: int, direction: str, swipe_length: int, event_name: str | None = None) -> None:
        self._wheel(x_coor, y_coor, direction, swipe_length)
        self._capture_event(event_name)

    @_network_action
    def swipe_percentage(
        self,
        x_percentage: int,
        y_percentage: int,
        direction: str,
        swipe_length_percentage: int,
        event_name: str | None = None,
    ) -> None:
        size = self.get_window_size()
        x, y = self._at_percentage(x_percentage, y_percentage, size)
        self._wheel(x, y, direction, round(min(size["width"], size["height"]) * swipe_length_percentage / 100.0))
        self._capture_event(event_name)

    @_network_action
    def swipe_element(self, element: Any, direction: str, swipe_length: int, event_name: str | None = None) -> None:
        found = self._resolve_target(element)
        box = found.bbox()
        if box is None:
            raise OpticsError(Code.E0201, f"Element not found on screen: {element}")
        (left, top), (right, bottom) = box
        self._wheel((left + right) // 2, (top + bottom) // 2, direction, swipe_length, found.tab_id)
        self._capture_event(event_name)

    def get_text_element(self, element: Any) -> str:
        return str(self._element_rpc("page.getText", element).get("text") or "")

    def is_element_enabled(self, element: Any) -> bool:
        return bool(self._element_rpc("page.elementState", element).get("enabled"))

    def is_element_checked(self, element: Any) -> bool:
        return bool(self._element_rpc("page.elementState", element).get("checked"))

    @_network_action
    def execute_script(self, script: str, *args: Any, event_name: str | None = None) -> Any:
        result = self._page_rpc("page.executeScript", {"script": script, "args": list(args)})
        self._capture_event(event_name)
        return result.get("result")

    @_network_action
    def go_back(self, event_name: str | None = None) -> None:
        self._page_rpc("tabs.back", {}, timeout_ms=self.capabilities.navigation_timeout_ms)
        self._capture_event(event_name)

    def handle_dialogs(self, accept: bool, text: str | None = None) -> None:
        params: dict[str, Any] = {"accept": bool(accept)}
        if text is not None:
            params["promptText"] = str(text)
        self._page_rpc("dialog.arm", params)
        self._tabs[self._bound_tab()].armed = True

    def dialog_message(self) -> str | None:
        if self._tab_id is not None:
            last = self._rpc("dialog.get", {}).get("lastMessage")
            if last is not None:
                self._last_dialog_message = str(last)
        return self._last_dialog_message

    @_network_action
    def upload_files(self, element: Any, paths: list[str]) -> None:
        x, y, tab = self._gesture_point(element, to_file_field=True)
        wait_ms = self.capabilities.element_timeout_ms
        result = self._tab_rpc(
            tab,
            "cdp.uploadFiles",
            {"x": x, "y": y, "files": [os.path.abspath(p) for p in paths], "chooserWaitMs": wait_ms},
            timeout_ms=self.capabilities.action_timeout_ms + wait_ms,
        )
        if not result.get("uploaded"):
            # The press ran, so another press could repeat what it did.
            raise OpticsError(Code.E0405, "The press left the page before a file chooser opened, so no file was given.")

    def get_clipboard_text(self) -> str:
        self.connect()
        self._clipboard_used = True
        return str(self._rpc(_PAGE_CLIPBOARD, {"write": False}).get("text") or "")

    def set_clipboard_text(self, text: str, event_name: str | None = None) -> None:
        self.connect()
        self._clipboard_used = True
        self._rpc(_PAGE_CLIPBOARD, {"write": True, "text": text})
        self._capture_event(event_name)

    def _empty_clipboard(self) -> None:
        """Empty the clipboard a clipboard keyword used: it is the computer's own, so a secret must not outlive the run."""
        if not self._clipboard_used:
            return
        self._clipboard_used = False
        try:
            self._rpc(_PAGE_CLIPBOARD, {"write": True, "text": ""})
        except OpticsError as exc:
            internal_logger.warning("[Chrome] Could not empty the clipboard: %s", exc.summary)

    def read_logs(self, since_last_call: bool = False, own_only: bool = False) -> list[LogRecord]:
        # Every line is from a tab this session drives; a remote caller never gets this driver (_LOCAL_ONLY_DRIVER_ERRORS).
        tab = self._tabs.get(self._tab_id) if self._tab_id is not None else None
        if tab is not None:
            res = self._rpc("page.logs", {"sinceSeq": tab.log_seq})
            self._logs.add(
                log_record(str(r.get("source") or "console"), str(r.get("level") or "info"), str(r.get("message") or ""), r.get("ts"))
                for r in res.get("entries") or ()
            )
            tab.log_seq = int(res.get("nextSeq", tab.log_seq))
        return self._logs.read(since_last_call=since_last_call)

    def popup_screen(self, source: str | None) -> PopupScreen:
        if self._tab_id is None:
            return BlankScreen()
        try:
            snapshot = self._rpc("page.popupDom", {})["snapshot"]
        except OpticsError as exc:
            raise_if_session_dead(exc)
            internal_logger.debug("[Chrome] Popup guard could not read the page: %s", exc.code)
            return BlankScreen()
        if not snapshot:
            return BlankScreen()
        return PlaywrightPopupScreen(source or snapshot[0], *snapshot)

    def capture_png(self) -> bytes:
        res = self._page_rpc("page.screenshot", {}, timeout_ms=max(15_000, self.capabilities.action_timeout_ms))
        if not res.get("base64"):
            raise OpticsError(Code.E0303, "Chrome returned an empty screenshot")
        return base64.b64decode(res["base64"])

    def page_source(self) -> dict[str, Any]:
        """The top document's HTML, and each child frame's with where its iframe sits in its parent."""
        return self._page_rpc("page.source", {})

    def interactive_elements(self, filter_config: list[str] | None = None, compact: bool = False) -> list[dict[str, Any]]:
        return list(self._page_rpc("page.interactive", {"filterConfig": filter_config, "compact": compact}).get("elements") or [])

    def _took_new_tab(self) -> bool:
        """Read the bound tab's notices; True when a popup it opened became the bound tab."""
        before = self._tab_id
        self._page_rpc("dialog.get", {})
        return self._tab_id != before

    def _locate(self, element: str, *, exact: bool, visible_only: bool, limit: int, on_screen: bool = False) -> dict[str, Any]:
        """A lookup on the bound tab, done again when the run moved to another tab meanwhile: a popup that opened, or the opener of a tab that closed."""
        query = {"query": {**parse_locator(element, exact=exact, visible_only=visible_only), "limit": limit, "onScreen": on_screen}}
        while True:
            bound = self._tab_id
            result = self._page_rpc("page.locate", query)
            if self._tab_id == bound and (result.get("elements") or not self._took_new_tab()):
                return result

    def locate_raw(
        self, element: str, *, exact: bool = False, visible_only: bool = False, index: int = 0, on_screen: bool = False,
    ) -> list[ChromeElement]:
        """The matches on the bound tab, the page's before its frames': the first 50, or all through ``index``; ``on_screen`` keeps what the window shows now."""
        found = self._locate(element, exact=exact, visible_only=visible_only, limit=max(_MATCHES, index + 1), on_screen=on_screen)
        return [ChromeElement.from_bridge(raw, self._tab_id) for raw in found.get("elements") or []]

    def count_matches(self, element: str, *, exact: bool = False) -> int:
        """How many elements ``element`` names on the bound tab, shown or not."""
        return int(self._locate(element, exact=exact, visible_only=False, limit=1).get("total") or 0)

    def wait_for_element(
        self,
        element: str,
        *,
        exact: bool = False,
        visible_only: bool = False,
        timeout_s: float | None = None,
        index: int = 0,
    ) -> list[ChromeElement]:
        budget = self.element_timeout_s() if timeout_s is None else max(0.0, timeout_s)
        looks = poll_wait.Looks(_POLL_INTERVAL_S, time.monotonic() + budget)
        while True:
            found = self.locate_raw(element, exact=exact, visible_only=visible_only, index=index)
            if len(found) > index or looks.over():
                return found
