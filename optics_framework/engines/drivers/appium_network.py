"""ChromeDriver performance-log capture through an Android Appium session."""

from collections import deque
from collections.abc import Iterable
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import json
from math import isfinite
from time import monotonic
from typing import Any

from appium.webdriver.webdriver import WebDriver
from selenium.common.exceptions import WebDriverException
from urllib3.exceptions import MaxRetryError, TimeoutError as HTTPTimeout

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.network_capture import BODY_LIMIT, NetworkCapture
from optics_framework.common.session_liveness import raise_if_session_dead
from optics_framework.engines.drivers.cdp_responses import CdpResponses, decode_body, is_number

_STREAM_TYPE = "EventSource"
_FINISHED = ("Network.loadingFinished", "Network.loadingFailed")
_MAX_STREAMS = 200
_CDP_EXECUTE = "opticsExecuteCdp"
_RECREATE = ("appium:recreateChromeDriverSessions", "recreateChromeDriverSessions")
UNSUPPORTED_CAPTURE = "Wait For Response needs a debuggable Android web page and Appium access to ChromeDriver performance logs and CDP."
_COMMAND_DEADLINE: ContextVar[float | None] = ContextVar("appium_command_deadline", default=None)
TRANSPORT_TIMEOUTS = (HTTPTimeout, MaxRetryError)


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
    legacy = caps.pop("chromeLoggingPrefs", None)
    named = caps.get("appium:chromeLoggingPrefs")
    caps["appium:chromeLoggingPrefs"] = {
        **(legacy if isinstance(legacy, dict) else {}),
        **(named if isinstance(named, dict) else {}),
        "performance": "ALL",
    }


def can_keep_chromedriver(caps: dict[str, Any]) -> bool:
    return not any(caps.get(key) is True for key in _RECREATE)


def execute_cdp(driver: WebDriver, method: str, **params: Any) -> Any:
    driver.command_executor.add_command(_CDP_EXECUTE, "POST", "/session/$sessionId/goog/cdp/execute")
    return driver.execute(_CDP_EXECUTE, {"cmd": method, "params": params})["value"]


def _target(driver: WebDriver) -> tuple[str, str, str]:
    return driver.session_id, driver.current_context, driver.current_window_handle


def _performance_log(driver: WebDriver) -> list[dict[str, Any]]:
    records = driver.get_log("performance")
    if not isinstance(records, list):
        raise OpticsError(Code.E0105, message=UNSUPPORTED_CAPTURE)
    return records


def _timestamp(driver: WebDriver) -> float:
    result = execute_cdp(driver, "Performance.getMetrics")
    metrics = result.get("metrics", []) if isinstance(result, dict) else []
    stamp = next((metric.get("value") for metric in metrics if metric.get("name") == "Timestamp"), None)
    if not is_number(stamp) or not isfinite(stamp):
        raise OpticsError(Code.E0105, message=UNSUPPORTED_CAPTURE)
    return float(stamp)


def _read_body(driver: WebDriver, request_id: str) -> bytes | None:
    try:
        return decode_body(execute_cdp(driver, "Network.getResponseBody", requestId=request_id))
    except WebDriverException as error:
        raise_if_session_dead(error)
        # Chrome evicts old bodies and does not retain every response.
        return None
    except (KeyError, AttributeError, TypeError, ValueError):
        return None


def _parse_event(record: dict[str, Any]) -> tuple[str, str, dict[str, Any], str] | None:
    """The tab, method, params and request id of a logged CDP event."""
    try:
        event = json.loads(record["message"])
        webview, message = event["webview"], event["message"]
        method, params = message["method"], message["params"]
        request_id = params["requestId"]
    except (KeyError, TypeError, ValueError):
        return None
    if not isinstance(params, dict) or not all(isinstance(text, str) for text in (webview, method, request_id)):
        return None
    return webview, method, params, request_id


def _after(params: dict[str, Any], cutoff: float) -> bool:
    stamp = params.get("timestamp")
    return is_number(stamp) and isfinite(stamp) and stamp > cutoff


class AppiumNetwork:
    """One Appium session owns the active target, cutoff and response buffer."""

    def __init__(self) -> None:
        self._capture = NetworkCapture()
        self._responses = CdpResponses(self._capture)
        self._configured: tuple[str, str, str] | None = None
        self._active: tuple[str, str, str] | None = None
        # An EventSource's URL by tab and request id. A stream outlives actions and runs while another tab is
        # current, so a new action keeps it and every tab's streams are followed.
        self._streams: dict[tuple[str, str], str] = {}
        self._backlog: deque[dict[str, Any]] = deque()

    def action_started(self) -> None:
        # The backlog belongs to the last action, but a stream it opened outlives it.
        self._follow_streams(self._backlog)
        self._active = None
        self._responses.clear()
        self._backlog.clear()
        self._capture.clear()
        self._capture.action_started()

    def arm(self, driver: WebDriver) -> None:
        """Negotiate while routed to ChromeDriver, then let the native action run."""
        scope = _target(driver)
        self._configure(driver, scope)
        # ChromeDriver retains logs across proxy suspension. Drain the previous batch; request timestamps
        # also guard against old starts arriving after this drain or in a later batch.
        self._skip_log(driver)
        self._responses.cutoff = _timestamp(driver)
        self._active = scope
        self._capture.open_scope(scope)
        self._capture.record_events()

    def _configure(self, driver: WebDriver, scope: tuple[str, str, str]) -> None:
        if self._configured == scope:
            return
        execute_cdp(driver, "Network.enable", maxTotalBufferSize=20 * BODY_LIMIT, maxResourceBufferSize=BODY_LIMIT)
        execute_cdp(driver, "Performance.enable")
        self._configured = scope

    def wait(
        self, driver: WebDriver, url: str, method: str | None,
        status: int | None, timeout_s: float, deadline: float,
    ) -> dict[str, Any]:
        scope = _target(driver)
        if scope != self._active:
            # Verify support even if no action was armed for this target.
            self._verify(driver, scope)

        def poll() -> None:
            self._drain(driver, scope, deadline)

        if not timeout_s and scope == self._active:
            poll()
            return self._capture.wait_sync(scope, url, method, status, timeout_s)
        return self._capture.wait_sync(scope, url, method, status, timeout_s, poll=poll, deadline=deadline)

    def _drain(self, driver: WebDriver, scope: tuple[str, str, str], deadline: float) -> None:
        try:
            self._backlog.extend(_performance_log(driver))
            while self._backlog and monotonic() < deadline:
                self._event(driver, scope, self._backlog[0])
                self._backlog.popleft()
        except TRANSPORT_TIMEOUTS as error:
            raise_if_session_dead(error)
            if monotonic() < deadline:
                raise

    def _verify(self, driver: WebDriver, scope: tuple[str, str, str]) -> None:
        self._configure(driver, scope)
        if self._backlog:
            # A timed-out read left the armed tab's log unread: keep this batch behind it, so each record is
            # still read in log order, a stream's events before its end and its first URL before a redirect.
            self._backlog.extend(_performance_log(driver))
        else:
            self._skip_log(driver)
        _timestamp(driver)

    def _skip_log(self, driver: WebDriver) -> None:
        """Drop the logged batch but keep which streams it opened or closed: their later events still count."""
        self._follow_streams(_performance_log(driver))

    def _follow_streams(self, records: Iterable[dict[str, Any]]) -> None:
        for record in records:
            if (parsed := _parse_event(record)) is not None:
                self._follow_stream(*parsed)

    def _event(self, driver: WebDriver, scope: tuple[str, str, str], record: dict[str, Any]) -> None:
        parsed = _parse_event(record)
        if parsed is None:
            return
        webview, method, params, request_id = parsed
        self._follow_stream(webview, method, params, request_id)
        if webview != scope[2]:
            return
        if method == "Network.eventSourceMessageReceived":
            self._stream_event(scope, request_id, params)
        else:
            self._responses.event(scope, method, params, lambda body_id: _read_body(driver, body_id))

    def _follow_stream(self, webview: str, method: str, params: dict[str, Any], request_id: str) -> None:
        request_info = params.get("request")
        url = request_info.get("url") if isinstance(request_info, dict) else None
        stream = (webview, request_id)
        if method in _FINISHED:
            self._streams.pop(stream, None)
        # A redirect keeps the first URL, as EventSource.url does.
        elif (
            method == "Network.requestWillBeSent" and params.get("type") == _STREAM_TYPE
            and isinstance(url, str) and stream not in self._streams
        ):
            if len(self._streams) >= _MAX_STREAMS:
                self._streams.pop(next(iter(self._streams)))
            self._streams[stream] = url

    def _stream_event(self, scope: tuple[str, str, str], request_id: str, params: dict[str, Any]) -> None:
        url = self._streams.get((scope[2], request_id))
        if url is None or not _after(params, self._responses.cutoff):
            return
        # Chrome reports an unnamed event as "message" and no id as "", as the page's MessageEvent does.
        self._capture.record_event(
            scope, url, str(params.get("eventName", "message")),
            str(params.get("data", "")), str(params.get("eventId", "")),
        )
