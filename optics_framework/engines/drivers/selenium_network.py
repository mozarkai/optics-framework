"""Network responses for the Selenium driver, reported to NetworkCapture over WebDriver BiDi."""

import asyncio
import base64
import ctypes
from http import HTTPStatus
import re
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from typing import Any, Optional

import selenium

from selenium.common.exceptions import WebDriverException

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger
from optics_framework.common.network_capture import NetworkCapture, RawResponse, RequestStart, url_matches

# network.addDataCollector and network.getData arrived in Selenium 4.44, but until 4.50 its network events carried only
# their own field (response, initiator, error text), with no request, context or timestamp to match them by.
BIDI_NETWORK_SELENIUM = (4, 50)
# The browser keeps each response body up to this encoded size for getData. NetworkCapture then applies
# its own 1 MB limit to the decoded body, so a small gzip body that decodes past 1 MB is still "too large".
_KEPT_BODY_BYTES = 20_000_000
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
# Chrome and Edge name a request's resource type, as Playwright does. Firefox gives the Fetch
# standard's initiator type instead; there fetch() and XMLHttpRequest have an empty destination.
_CAPTURED_RESOURCE_TYPES = frozenset({"Fetch", "XHR"})
_CAPTURED_INITIATORS = frozenset({"fetch", "xmlhttprequest"})
# Completions kept while their request's start is still on its way, at most.
_PARKED_LIMIT = 200
# Every action waits for one BiDi round trip, whose reply Selenium polls for this often (its default is 0.1 s).
_BIDI_POLL_S = 0.005
_NO_SESSION = "No Selenium session has started"


if sys.platform == "win32" and time.get_clock_info("time").resolution > 0.001:
    # Before Python 3.13, time.time() on Windows moves in 15.6 ms ticks; 3.13 reads this clock instead.
    _FILETIME_EPOCH_MS = 11_644_473_600_000  # from 1601-01-01, where FILETIME counts, to 1970-01-01

    def _wall_ms() -> float:
        filetime = ctypes.c_uint64()
        ctypes.windll.kernel32.GetSystemTimePreciseAsFileTime(ctypes.byref(filetime))
        return filetime.value / 10_000 - _FILETIME_EPOCH_MS

    def _wall_resolution_ms() -> float:
        return 0.0001
else:
    def _wall_ms() -> float:
        return time.time() * 1000

    def _wall_resolution_ms() -> float:
        return time.get_clock_info("time").resolution * 1000


def _version(version: str) -> tuple[int, ...]:
    return tuple(int(number) for number in re.findall(r"\d+", version)[:2])


def has_bidi_network() -> bool:
    """Whether the installed Selenium can read response bodies over WebDriver BiDi."""
    return _version(selenium.__version__) >= BIDI_NETWORK_SELENIUM


def _field(event: Any, name: str) -> Any:
    """A BiDi event's field from Selenium's dataclass, or from the raw dict when Selenium passes one."""
    if isinstance(event, dict):
        first, *rest = name.split("_")
        return event.get(first + "".join(part.title() for part in rest))
    return getattr(event, name, None)


def _is_fetch_or_xhr(request: dict) -> bool:
    resource_type = request.get("goog:resourceType")
    if resource_type is not None:
        return resource_type in _CAPTURED_RESOURCE_TYPES
    return request.get("destination") == "" and request.get("initiatorType") in _CAPTURED_INITIATORS


def _text(value: dict) -> str:
    if value.get("type") == "base64":
        return base64.b64decode(value.get("value", "")).decode("latin-1")
    return str(value.get("value", ""))


def _headers(response: dict) -> dict[str, str]:
    headers: dict[str, str] = {}
    for header in response.get("headers") or []:
        name = str(header.get("name", "")).lower()
        value = _text(header.get("value") or {})
        headers[name] = f"{headers[name]}, {value}" if name in headers else value
    return headers


def _reason_phrase(status: int) -> str:
    try:
        return HTTPStatus(status).phrase
    except ValueError:
        return "Unknown"


def _bidi_headers(pairs: list[tuple[str, str]]) -> list[dict[str, Any]]:
    return [{"name": name, "value": {"type": "string", "value": value}} for name, value in pairs]


def _is_preflight(request: dict[str, Any], req_headers: dict[str, str]) -> bool:
    return str(request.get("method", "")).upper() == "OPTIONS" and "access-control-request-method" in req_headers


def _mock_reply(
    request: dict[str, Any], mock: dict[str, Any],
) -> tuple[int, list[tuple[str, str]], dict[str, str] | None, bool]:
    req_headers = _headers({"headers": request.get("headers") or []})
    origin = req_headers.get("origin")
    cors = [("Access-Control-Allow-Origin", origin), ("Access-Control-Allow-Credentials", "true")] if origin else []
    if _is_preflight(request, req_headers):
        extra = [
            ("Access-Control-Allow-Methods", req_headers["access-control-request-method"]),
            ("Access-Control-Allow-Headers", req_headers.get("access-control-request-headers", "")),
            ("Access-Control-Max-Age", "0"),
        ]
        return 204, [*cors, *extra], None, True
    return mock["status"], [("Content-Type", mock["content_type"]), *cors], {"type": "base64", "value": mock["body_b64"]}, False


def _decode_remote_value(value: Any) -> Any:
    if not isinstance(value, dict) or not isinstance(value.get("type"), str):
        return value
    kind, inner = value.get("type"), value.get("value")
    if kind in ("null", "undefined"):
        return None
    if kind in ("boolean", "number", "string") and "value" in value:
        return inner
    if kind == "array" and isinstance(inner, list):
        return [_decode_remote_value(item) for item in inner]
    if kind == "object" and isinstance(inner, list):
        return {str(k): _decode_remote_value(v) for k, v in inner}
    return value


def bidi_execute(driver: Any, script: str) -> Any:
    """Run ``script`` via WebDriver BiDi so ChromeDriver does not block network intercepts."""
    fn = f"() => (function() {{\n{script}\n}})()"
    if (run := getattr(driver.script, "execute", None)) is not None:
        return _decode_remote_value(run(fn))
    reply = driver.script.call_function(
        function_declaration=fn, await_promise=True, target={"context": driver.current_window_handle},
    )
    if isinstance(reply, dict) and reply.get("type") == "exception":
        details = reply.get("exceptionDetails") or {}
        raise WebDriverException(details.get("text") or str(details))
    return _decode_remote_value(reply.get("result") if isinstance(reply, dict) else reply)


class BidiNetworkSource:
    """Reports a Selenium session's fetch and XHR responses to a NetworkCapture over WebDriver BiDi.

    Each top-level browsing context, which is a window handle, is a capture scope; a request from a
    frame counts for its window. Selenium runs every BiDi event callback on a thread of its own, so a
    callback only hands its event to this source's event loop, where the NetworkCapture calls run in
    turn. Only action_started reaches the capture from another thread. Each session gets a new event
    loop and so a new capture, whose completion lock belongs to that loop.
    """

    def __init__(self) -> None:
        self.capture = NetworkCapture()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._network: Any = None
        self._contexts: Any = None
        self._collector: Optional[str] = None
        self._parents: dict[str, Optional[str]] = {}
        self._closed: set[str] = set()
        # Each request's start; one made before the latest action has a start that no wait can claim.
        self._started: dict[tuple[Any, int], RequestStart] = {}
        self._parked: dict[tuple[Any, int], Any] = {}
        self._mocks: dict[str, dict[str, Any]] = {}
        self._intercept_id: Optional[str] = None
        self._mocked_bodies: dict[str, bytes] = {}
        # The browser's clock less this machine's, and how far that reading can be off, in ms; None when unread.
        self._clock_offset_ms: Optional[float] = None
        self._clock_error_ms = 0.0
        self._action_ms = float("-inf")
        self.unavailable: Optional[str] = _NO_SESSION

    def attach(self, driver: Any, refuse_endpoint: Callable[[str], Any] = lambda _url: None) -> None:
        """Capture the responses of ``driver``'s session, or record why its WebDriver server cannot report them.

        ``refuse_endpoint`` raises for a BiDi URL the session may not connect to; the server chose that URL."""
        if not has_bidi_network():
            self.unavailable = (
                f"Wait For Response on Selenium needs selenium {'.'.join(map(str, BIDI_NETWORK_SELENIUM))} "
                f"or later for WebDriver BiDi; {selenium.__version__} is installed"
            )
            return
        self._start_loop()
        try:
            client_config = getattr(getattr(driver, "command_executor", None), "client_config", None)
            if client_config is not None:
                client_config.websocket_interval = _BIDI_POLL_S
            refuse_endpoint(str(driver.capabilities.get("webSocketUrl") or ""))
            network = driver.network
            created = network.add_data_collector(data_types=["response"], max_encoded_data_size=_KEPT_BODY_BYTES)
            self._network, self._collector = network, created["collector"]
            for event, handler in (
                ("before_request_sent", self._request_sent),
                ("response_completed", self._response_completed),
                ("fetch_error", self._request_failed),
            ):
                network.add_event_handler(event, self._handing_to_loop(handler))
            contexts = driver.browsing_context
            contexts.add_event_handler("context_created", self._handing_to_loop(self._context_created))
            contexts.add_event_handler("context_destroyed", self._handing_to_loop(self._context_destroyed))
            self._contexts = contexts
            self._read_clock(driver)
            self._run(self.capture.open_scope, driver.current_window_handle)
        except Exception as e:  # capture is optional, so it never stops a session from starting
            internal_logger.debug("[Selenium] Network responses are not captured: %s", e)
            self.detach()
            self.unavailable = f"The WebDriver server did not open a WebDriver BiDi connection, which Wait For Response needs: {e}"
            return
        self.unavailable = None

    def detach(self) -> None:
        """Stop capturing and drop every response kept for the session."""
        loop, thread = self._loop, self._thread
        self._loop = self._thread = self._network = self._contexts = self._collector = None
        self._intercept_id = None
        self._mocks = {}
        self._mocked_bodies.clear()
        self.unavailable = "The Selenium session has ended"
        if loop is None or thread is None:
            return
        with suppress(RuntimeError):
            asyncio.run_coroutine_threadsafe(self._stop_tasks(), loop).result(5)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)
        if not thread.is_alive():
            loop.close()

    def action_started(self) -> None:
        """Move the action cut-off once the events the browser sent before this action are handled.

        No classic WebDriver command waits for the BiDi events, so a request that the last action
        started can still be on its way when the next action begins. The browser sends its earlier
        events before its reply to a BiDi command, and the event loop handles them in turn.
        """
        if self._clock_offset_ms is not None:
            self._action_ms = _wall_ms() + self._clock_offset_ms
        contexts, loop = self._contexts, self._loop
        if contexts is not None and loop is not None:
            try:
                contexts.get_tree(max_depth=0)
                asyncio.run_coroutine_threadsafe(asyncio.sleep(0), loop).result(5)
            except Exception as e:  # the session is ending; the cut-off still moves
                internal_logger.debug("[Selenium] Network events before the action were not awaited: %s", e)
        self.capture.action_started()

    def wait(self, scope: str, url: str, method: Optional[str], status: Optional[int], timeout_s: float) -> dict[str, Any]:
        """Claim the first matching response in window ``scope`` whose request started after the last action."""
        loop = self._require_ready()
        self._run(self.capture.open_scope, scope)
        return asyncio.run_coroutine_threadsafe(self.capture.wait(scope, url, method, status, timeout_s), loop).result()

    def has_mocks(self) -> bool:
        """Whether any response mocks are currently active on the session."""
        return bool(self._mocks)

    def set_mock(self, url: str, status: int, body: str, content_type: str) -> None:
        """Register ``url`` to be answered with the given response over WebDriver BiDi."""
        self._require_ready()
        network = self._network
        if network is None:
            raise OpticsError(Code.E0105, message=self.unavailable or _NO_SESSION)
        if self._intercept_id is None:
            created = network.add_intercept(phases=["beforeRequestSent"])
            self._intercept_id = created.get("intercept") if isinstance(created, dict) else getattr(created, "intercept", None)
        body_bytes = body.encode("utf-8")
        entry = {
            "status": status,
            "content_type": content_type,
            "body_bytes": body_bytes,
            "body_b64": base64.b64encode(body_bytes).decode("ascii"),
        }
        self._run(self._store_mock, url, entry)

    def clear_mocks(self) -> None:
        """Remove all BiDi mocks and their intercept so subsequent requests hit the server."""
        self._require_ready()
        network = self._network
        self._run(self._drop_mocks)
        if self._intercept_id is not None and network is not None:
            try:
                network.remove_intercept(self._intercept_id)
            except Exception as e:
                raise OpticsError(Code.E0401, message=f"Could not clear Selenium network mocks: {e}", cause=e) from e
            self._intercept_id = None

    def _require_ready(self) -> asyncio.AbstractEventLoop:
        loop = self._loop
        if self.unavailable is not None or loop is None:
            raise OpticsError(Code.E0105, message=self.unavailable or _NO_SESSION)
        return loop

    def _store_mock(self, url: str, entry: dict[str, Any]) -> None:
        self._mocks = {url: entry, **{mocked: kept for mocked, kept in self._mocks.items() if mocked != url}}

    def _drop_mocks(self) -> None:
        self._mocks.clear()
        self._mocked_bodies.clear()

    def _read_clock(self, driver: Any) -> None:
        """How far the browser's clock is from this machine's, which a remote browser's can be."""
        self._clock_offset_ms, self._action_ms = None, float("-inf")
        try:
            before = _wall_ms()
            browser_ms = float(driver.execute_script("return Date.now()"))
            after = _wall_ms()
        except Exception as e:  # without the clock, only the order events arrive in decides
            internal_logger.debug("[Selenium] The browser's clock was not read: %s", e)
            return
        self._clock_offset_ms = browser_ms - (before + after) / 2
        # A reading lags by up to its clock's resolution, so the offset can be too large by that much.
        self._clock_error_ms = (after - before) / 2 + 1 + _wall_resolution_ms()

    def _start_loop(self) -> None:
        self.capture = NetworkCapture()
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, name="optics-selenium-network", daemon=True)
        thread.start()
        self._loop, self._thread = loop, thread
        self._parents.clear()
        self._closed.clear()
        self._started.clear()
        self._parked.clear()

    async def _stop_tasks(self) -> None:
        self.capture.clear()
        tasks = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _run(self, call: Callable[..., Any], *args: Any) -> None:
        """Make ``call`` on the event loop and wait for it."""
        async def run() -> None:  # NOSONAR run_coroutine_threadsafe takes a coroutine
            call(*args)

        if self._loop is not None:
            asyncio.run_coroutine_threadsafe(run(), self._loop).result()

    def _handing_to_loop(self, handler: Callable[[Any], None]) -> Callable[[Any], None]:
        def hand_over(event: Any) -> None:
            loop = self._loop
            with suppress(RuntimeError):  # the session ended while the event was on its way
                if loop is not None:
                    loop.call_soon_threadsafe(handler, event)

        return hand_over

    def _top(self, context: Optional[str]) -> Optional[str]:
        seen: set[str] = set()
        while context is not None and (parent := self._parents.get(context)) is not None and context not in seen:
            seen.add(context)
            context = parent
        return context

    def _context_created(self, info: Any) -> None:
        context, parent = _field(info, "context"), _field(info, "parent")
        self._parents[context] = parent
        if parent is None:
            self._closed.discard(context)
            self.capture.open_scope(context)

    def _context_destroyed(self, info: Any) -> None:
        context = _field(info, "context")
        if self._parents.pop(context, None) is not None:
            return
        self._closed.add(context)
        self.capture.close_scope(context)
        self._parents = {child: parent for child, parent in self._parents.items() if self._top(child) != context}
        self._started = {key: start for key, start in self._started.items() if start.scope != context}

    def _captured_scope(self, event: Any) -> Optional[str]:
        """The open window whose capture takes ``event``'s request, or None when no capture takes it."""
        scope = self._top(_field(event, "context"))
        if scope is None or scope in self._closed or not _is_fetch_or_xhr(_field(event, "request") or {}):
            return None
        return scope

    @staticmethod
    def _key(event: Any) -> tuple[Any, int]:
        return (_field(event, "request") or {}).get("request"), _field(event, "redirect_count") or 0

    def _made_before_the_action(self, event: Any) -> bool:
        """Whether the browser stamped this request before the latest action began.

        Chrome and Edge stamp a request when the page makes it, and their BiDi event can arrive after the
        next action has begun. Firefox stamps it when it sends the event, so for it this only confirms
        the order the events came in.
        """
        stamp = _field(event, "timestamp")
        return isinstance(stamp, (int, float)) and stamp < self._action_ms - self._clock_error_ms

    def _request_sent(self, event: Any) -> None:
        scope = self._captured_scope(event)
        if scope is not None:
            self.capture.open_scope(scope)
            if self._made_before_the_action(event):
                # Kept as if its events had come before the action, so that whether a timeout
                # reports it does not depend on when they came.
                start = self.capture.request_started_before_action(scope)
            else:
                start = self.capture.request_started(scope)
            if (completed := self._parked.pop(self._key(event), None)) is not None:
                self._complete(start, completed)
            else:
                self._started[self._key(event)] = start
        if _field(event, "is_blocked"):
            self._handle_blocked(event)

    def _handle_blocked(self, event: Any) -> None:
        request = _field(event, "request") or {}
        request_id = request.get("request")
        network = self._network
        if not isinstance(request_id, str) or network is None:
            return
        loop = asyncio.get_running_loop()
        req_url = str(request.get("url", ""))
        mock = next((entry for pattern, entry in self._mocks.items() if url_matches(pattern, req_url)), None)
        if mock is not None:
            req_headers = _headers({"headers": request.get("headers") or []})
            if _is_preflight(request, req_headers) or _is_fetch_or_xhr(request):
                status_code, pairs, body_payload, is_preflight = _mock_reply(request, mock)
                if not is_preflight:
                    self._mocked_bodies[request_id] = mock["body_bytes"]
                loop.run_in_executor(None, self._provide_response, network, request_id, status_code, pairs, body_payload)
                return
        loop.run_in_executor(None, self._continue_request, network, request_id)

    def _provide_response(
        self, network: Any, request_id: str, status_code: int, headers: list[tuple[str, str]], body: dict[str, str] | None,
    ) -> None:
        if self._network is not network:
            return
        kwargs: dict[str, Any] = {
            "request": request_id,
            "status_code": status_code,
            "reason_phrase": _reason_phrase(status_code),
            "headers": _bidi_headers(headers),
        }
        if body is not None:
            kwargs["body"] = body
        try:
            network.provide_response(**kwargs)
        except Exception as e:
            internal_logger.debug("[Selenium] Mock response failed for %s: %s", request_id, e)

    def _continue_request(self, network: Any, request_id: str) -> None:
        if self._network is not network:
            return
        try:
            network.continue_request(request=request_id)
        except Exception as e:
            internal_logger.debug("[Selenium] Continuing blocked request failed for %s: %s", request_id, e)

    def _request_failed(self, event: Any) -> None:
        self._started.pop(self._key(event), None)
        request_id = (_field(event, "request") or {}).get("request")
        if isinstance(request_id, str):
            self._mocked_bodies.pop(request_id, None)

    def _response_completed(self, event: Any) -> None:
        key = self._key(event)
        if key in self._started:
            self._complete(self._started.pop(key), event)
        elif self._captured_scope(event) is not None:
            # Selenium hands each event to a thread of its own, so this response's start can come after it.
            self._parked[key] = event
            if len(self._parked) > _PARKED_LIMIT:
                self._drop_response(self._parked.pop(next(iter(self._parked))))
        else:
            self._drop_response(event)

    def _complete(self, start: RequestStart, event: Any) -> None:
        request, response = _field(event, "request") or {}, _field(event, "response") or {}
        redirected = response.get("status") in _REDIRECT_STATUSES
        # Tasks made in completion order take NetworkCapture's completion lock in that order.
        asyncio.get_running_loop().create_task(self._finish(start, request, response, redirected))

    def _drop_response(self, event: Any) -> None:
        request_id = (_field(event, "request") or {}).get("request")
        if isinstance(request_id, str):
            self._mocked_bodies.pop(request_id, None)
        if (_field(event, "response") or {}).get("status") not in _REDIRECT_STATUSES:
            self._drop_body(self._key(event)[0])

    async def _finish(self, start: RequestStart, request: dict, response: dict, redirected: bool) -> None:
        request_id = request.get("request")
        mocked_body = None if redirected or not isinstance(request_id, str) else self._mocked_bodies.pop(request_id, None)
        read = False

        async def read_body() -> Optional[bytes]:
            nonlocal read
            read = True
            if mocked_body is not None:
                return mocked_body
            return await asyncio.get_running_loop().run_in_executor(None, self._body, request_id)

        async def describe() -> RawResponse:  # NOSONAR NetworkCapture.request_finished awaits it under its lock
            return RawResponse(
                str(response.get("url", "")), str(request.get("method", "")), int(response.get("status", 0)),
                _headers(response), read_body, redirected,
            )

        try:
            await self.capture.request_finished(start, describe)
        finally:
            if not read and not redirected and mocked_body is None:
                self._drop_body(request_id)

    def _body(self, request_id: Any) -> Optional[bytes]:
        network, collector = self._network, self._collector
        if network is None:
            return None
        try:
            result = network.get_data(data_type="response", collector=collector, request=request_id, disown=True)
        except Exception as e:  # the browser let the body go, or the session is ending
            internal_logger.debug("[Selenium] A response body was unavailable: %s", e)
            return None
        value = (result or {}).get("bytes") or {}
        if value.get("type") == "base64":
            return base64.b64decode(value.get("value", ""))
        return str(value.get("value", "")).encode("utf-8")

    def _drop_body(self, request_id: Any) -> None:
        """Let the browser free a body that no wait will read."""
        network, collector, loop = self._network, self._collector, asyncio.get_running_loop()
        if network is None or request_id is None:
            return

        def drop() -> None:
            with suppress(Exception):  # the body is gone already, or the session is ending
                network.disown_data(data_type="response", collector=collector, request=request_id)

        loop.run_in_executor(None, drop)
