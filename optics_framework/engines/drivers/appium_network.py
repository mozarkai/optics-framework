"""ChromeDriver performance-log capture through an Android Appium session."""

from collections import deque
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
from optics_framework.engines.drivers.cdp_responses import BodyReadPending, CdpResponses, decode_body, is_number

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
            try:
                self._finish_network_capture()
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


def _read_body(driver: WebDriver, request_id: str, *, defer_failure: bool = False) -> bytes | None:
    try:
        return decode_body(execute_cdp(driver, "Network.getResponseBody", requestId=request_id))
    except WebDriverException as error:
        raise_if_session_dead(error)
        if defer_failure:
            raise BodyReadPending from error
        # Chrome evicts old bodies and does not retain every response.
        return None
    except (KeyError, AttributeError, TypeError, ValueError):
        return None


def _parse_event(scope: tuple[str, str, str], record: dict[str, Any]) -> tuple[str, dict[str, Any], str] | None:
    try:
        event = json.loads(record["message"])
        if event["webview"] != scope[2]:
            return None
        message = event["message"]
        method, params = message["method"], message["params"]
        request_id = params["requestId"]
    except (KeyError, TypeError, ValueError):
        return None
    if not isinstance(method, str) or not isinstance(params, dict) or not isinstance(request_id, str):
        return None
    return method, params, request_id


class AppiumNetwork:
    """One Appium session owns the active target, cutoff and response buffer."""

    def __init__(self) -> None:
        self._capture = NetworkCapture()
        self._responses = CdpResponses(self._capture)
        self._configured: tuple[str, str, str] | None = None
        self._active: tuple[str, str, str] | None = None
        self._backlog: deque[dict[str, Any]] = deque()

    def action_started(self) -> None:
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
        _performance_log(driver)
        self._responses.cutoff = _timestamp(driver)
        self._active = scope
        self._capture.open_scope(scope)

    def _configure(self, driver: WebDriver, scope: tuple[str, str, str]) -> None:
        if self._configured == scope:
            return
        execute_cdp(driver, "Network.enable", maxTotalBufferSize=20 * BODY_LIMIT, maxResourceBufferSize=BODY_LIMIT)
        execute_cdp(driver, "Performance.enable")
        self._configured = scope

    @property
    def armed(self) -> bool:
        return self._active is not None

    def finish(self, driver: WebDriver) -> None:
        """Read the bodies of the responses the action started while Chrome still holds them."""
        scope = _target(driver)
        if scope != self._active:
            return
        self._drain(driver, scope, monotonic() + 2.0, defer_failures=True)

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

    def _drain(
        self, driver: WebDriver, scope: tuple[str, str, str], deadline: float, *, defer_failures: bool = False,
    ) -> None:
        failed: deque[dict[str, Any]] = deque()
        try:
            self._backlog.extend(_performance_log(driver))
            while self._backlog and monotonic() < deadline:
                record = self._backlog[0]
                try:
                    self._event(driver, scope, record, defer_failures=defer_failures)
                except BodyReadPending:
                    failed.append(self._backlog.popleft())
                    continue
                self._backlog.popleft()
        except TRANSPORT_TIMEOUTS as error:
            raise_if_session_dead(error)
            if monotonic() < deadline:
                raise
        finally:
            self._backlog.extendleft(reversed(failed))

    def _verify(self, driver: WebDriver, scope: tuple[str, str, str]) -> None:
        self._configure(driver, scope)
        _performance_log(driver)
        _timestamp(driver)

    def _event(
        self, driver: WebDriver, scope: tuple[str, str, str], record: dict[str, Any], *, defer_failures: bool = False,
    ) -> None:
        parsed = _parse_event(scope, record)
        if parsed is not None:
            method, params, _ = parsed
            self._responses.event(
                scope, method, params,
                lambda request_id: _read_body(driver, request_id, defer_failure=defer_failures),
            )
