"""ChromeDriver performance-log capture through an Android Appium session."""

import asyncio
import json
from base64 import b64decode
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from math import isfinite
from time import monotonic
from typing import Any

from appium.webdriver.webdriver import WebDriver
from selenium.common.exceptions import WebDriverException
from urllib3.exceptions import MaxRetryError, TimeoutError as HTTPTimeout

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.network_capture import BODY_LIMIT, NetworkCapture, RawResponse, RequestStart
from optics_framework.common.session_liveness import raise_if_session_dead

_CAPTURE_TYPES = {"Fetch", "XHR"}
_MAX_PENDING = 200
_CDP_EXECUTE = "opticsExecuteCdp"
_RECREATE = ("appium:recreateChromeDriverSessions", "recreateChromeDriverSessions")
UNSUPPORTED_CAPTURE = "Wait For Response needs a debuggable Android web page and Appium access to ChromeDriver performance logs and CDP."
_COMMAND_DEADLINE: ContextVar[float | None] = ContextVar("appium_command_deadline", default=None)
_TRANSPORT_TIMEOUTS = (HTTPTimeout, MaxRetryError)


@contextmanager
def command_deadline(deadline: float | None):
    token = _COMMAND_DEADLINE.set(deadline)
    try:
        yield
    finally:
        _COMMAND_DEADLINE.reset(token)


def remaining_command_time() -> float | None:
    deadline = _COMMAND_DEADLINE.get()
    if deadline is None:
        return None
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise HTTPTimeout("Appium network capture command deadline exceeded")
    return remaining


def network_action(method):
    """Arm once for an Appium input, even when it delegates to another public action."""
    @wraps(method)
    def marked(self, *args, **kwargs):
        if not self._capture_responses or self._network_action_active:
            return method(self, *args, **kwargs)
        self._network_action_active = True
        try:
            self._arm_network_capture()
            return method(self, *args, **kwargs)
        finally:
            self._network_action_active = False
    return marked


def enable_performance_log(caps: dict[str, Any]) -> None:
    prefs = caps.pop("chromeLoggingPrefs", {})
    named_prefs = caps.get("appium:chromeLoggingPrefs", prefs)
    if isinstance(named_prefs, dict):
        caps["appium:chromeLoggingPrefs"] = {**named_prefs, "performance": "ALL"}


def can_keep_chromedriver(caps: dict[str, Any]) -> bool:
    return not any(caps.get(key) is True for key in _RECREATE)


def execute_cdp(driver: WebDriver, method: str, **params: Any) -> Any:
    driver.command_executor.add_command(_CDP_EXECUTE, "POST", "/session/$sessionId/goog/cdp/execute")
    return driver.execute(_CDP_EXECUTE, {"cmd": method, "params": params})["value"]


def _target(driver: WebDriver) -> tuple[str, str, str]:
    return driver.session_id, driver.current_context, driver.current_window_handle


def _performance_log(driver: WebDriver) -> list[dict]:
    records = driver.get_log("performance")
    if not isinstance(records, list):
        raise OpticsError(Code.E0105, message=UNSUPPORTED_CAPTURE)
    return records


def _timestamp(driver: WebDriver) -> float:
    result = execute_cdp(driver, "Performance.getMetrics")
    metrics = result.get("metrics", []) if isinstance(result, dict) else []
    stamp = next((metric.get("value") for metric in metrics if metric.get("name") == "Timestamp"), None)
    if not isinstance(stamp, (int, float)) or not isfinite(stamp):
        raise OpticsError(Code.E0105, message=UNSUPPORTED_CAPTURE)
    return float(stamp)


def _read_body(driver: WebDriver, request_id: str) -> bytes | None:
    try:
        data = execute_cdp(driver, "Network.getResponseBody", requestId=request_id)
        body = data["body"]
        if data.get("base64Encoded"):
            return b64decode(body, validate=True)
        return body.encode("utf-8")
    except (WebDriverException, *_TRANSPORT_TIMEOUTS) as error:
        raise_if_session_dead(error)
        # Chrome evicts old bodies and does not retain every response.
        return None
    except (KeyError, AttributeError, TypeError, ValueError):
        return None


@dataclass
class _Pending:
    start: RequestStart
    method: str
    response: dict[str, Any] | None = None
    decoded_bytes: int = 0

    @property
    def empty_body(self) -> bool:
        return self.method == "HEAD" or (
            self.response is not None and self.response["status"] in (204, 205, 304)
        )


class AppiumNetwork:
    """One Appium session owns the active target, cutoff and response buffer."""

    def __init__(self) -> None:
        self._capture = NetworkCapture()
        self._configured: tuple[str, str, str] | None = None
        self._active: tuple[str, str, str] | None = None
        self._cutoff = 0.0
        self._pending: dict[str, _Pending] = {}

    def action_started(self) -> None:
        self._active = None
        self._pending.clear()
        self._capture.clear()
        self._capture.action_started()

    def arm(self, driver: WebDriver) -> None:
        """Negotiate while routed to ChromeDriver, then let the native action run."""
        scope = _target(driver)
        self._configure(driver, scope)
        # ChromeDriver retains logs across proxy suspension. Drain the previous batch; request timestamps
        # also guard against old starts arriving after this drain or in a later batch.
        _performance_log(driver)
        self._cutoff = _timestamp(driver)
        self._active = scope
        self._capture.open_scope(scope)

    def _configure(self, driver: WebDriver, scope: tuple[str, str, str]) -> None:
        if self._configured == scope:
            return
        execute_cdp(driver, "Network.enable", maxTotalBufferSize=20 * BODY_LIMIT, maxResourceBufferSize=BODY_LIMIT)
        execute_cdp(driver, "Performance.enable")
        self._configured = scope

    async def wait(
        self, driver: WebDriver, url: str, method: str | None,
        status: int | None, timeout_s: float, deadline: float,
    ) -> dict[str, Any]:
        scope = await asyncio.to_thread(_target, driver)
        if scope != self._active:
            # Verify support even if no action was armed for this target.
            await asyncio.to_thread(self._verify, driver, scope)

        async def poll() -> None:
            try:
                records = await asyncio.to_thread(_performance_log, driver)
                for record in records:
                    if monotonic() >= deadline:
                        break
                    await self._event(driver, scope, record)
            except _TRANSPORT_TIMEOUTS as error:
                raise_if_session_dead(error)
                if monotonic() < deadline:
                    raise

        if not timeout_s and scope == self._active:
            await poll()
            return await self._capture.wait(scope, url, method, status, timeout_s)
        return await self._capture.wait(scope, url, method, status, timeout_s, poll=poll, deadline=deadline)

    def _verify(self, driver: WebDriver, scope: tuple[str, str, str]) -> None:
        self._configure(driver, scope)
        _performance_log(driver)
        _timestamp(driver)

    async def _event(self, driver: WebDriver, scope: tuple[str, str, str], record: dict) -> None:
        try:
            event = json.loads(record["message"])
            if event["webview"] != scope[2]:
                return
            message = event["message"]
            method, params = message["method"], message["params"]
            request_id = params["requestId"]
        except (KeyError, TypeError, ValueError):
            return
        if not isinstance(request_id, str):
            return
        pending = self._pending.get(request_id)
        if method == "Network.requestWillBeSent":
            await self._request(driver, scope, request_id, params, pending)
        elif pending is not None:
            await self._update(driver, request_id, pending, method, params)

    async def _request(
        self, driver: WebDriver, scope: tuple[str, str, str], request_id: str,
        params: dict[str, Any], pending: _Pending | None,
    ) -> None:
        if pending is not None and (redirect := params.get("redirectResponse")):
            await self._store(driver, request_id, pending, redirect, redirected=True)
        self._pending.pop(request_id, None)
        stamp = params.get("timestamp")
        if params.get("type") not in _CAPTURE_TYPES or not isinstance(stamp, (int, float)):
            return
        if not isfinite(stamp) or stamp <= self._cutoff:
            return
        if len(self._pending) >= _MAX_PENDING:
            self._pending.pop(next(iter(self._pending)))
        self._pending[request_id] = _Pending(self._capture.request_started(scope), params["request"]["method"])

    async def _update(
        self, driver: WebDriver, request_id: str, pending: _Pending, method: str, params: dict[str, Any],
    ) -> None:
        if method == "Network.responseReceived":
            pending.response = params["response"]
        elif method == "Network.dataReceived":
            pending.decoded_bytes += params["dataLength"]
        elif method in ("Network.loadingFinished", "Network.loadingFailed"):
            self._pending.pop(request_id)
            # Chromium sends ERR_ABORTED for a valid 204 fetch after delivering its headers.
            finished = method == "Network.loadingFinished" or (
                pending.empty_body and params.get("errorText") == "net::ERR_ABORTED" and params.get("canceled") is True
            )
            if pending.response is not None and finished:
                await self._store(driver, request_id, pending, pending.response)

    async def _store(
        self, driver: WebDriver, request_id: str, pending: _Pending, response: dict[str, Any],
        *, redirected: bool = False,
    ) -> None:
        async def describe() -> RawResponse:
            async def read_body() -> bytes | None:
                return await asyncio.to_thread(_read_body, driver, request_id)

            headers = {name.lower(): str(value) for name, value in response["headers"].items()}
            body_size = 0 if pending.empty_body else pending.decoded_bytes or None
            return RawResponse(
                response["url"], pending.method, int(response["status"]), headers, read_body,
                redirected, body_size,
            )

        await self._capture.request_finished(pending.start, describe)
