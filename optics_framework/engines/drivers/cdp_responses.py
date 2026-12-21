"""The fetch and XHR responses that a Chrome target's CDP Network events describe, for a ``NetworkCapture``.

A source reads the events its own way (Appium from ChromeDriver's performance log, the chrome driver from its
extension) and hands each one to ``CdpResponses.event``.
"""

from base64 import b64decode
from collections.abc import Callable, Hashable
from dataclasses import dataclass
from math import isfinite
from typing import Any

from optics_framework.common.network_capture import NetworkCapture, RawResponse, RequestStart

CAPTURE_TYPES = frozenset({"Fetch", "XHR"})
_MAX_PENDING = 200

ReadBody = Callable[[str], bytes | None]


def is_number(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float))


def decode_body(data: Any) -> bytes | None:
    """The bytes of a ``Network.getResponseBody`` result, or None where Chrome kept no body."""
    try:
        body = data["body"]
        if data.get("base64Encoded"):
            return b64decode(body, validate=True)
        return body.encode("utf-8")
    except (KeyError, AttributeError, TypeError, ValueError):
        return None


def _accepted_request_method(params: dict[str, Any], cutoff: float) -> str | None:
    stamp = params.get("timestamp")
    request_info = params.get("request")
    req_method = request_info.get("method") if isinstance(request_info, dict) else None
    if params.get("type") not in CAPTURE_TYPES or not isinstance(req_method, str):
        return None
    if not is_number(stamp) or not isfinite(stamp) or stamp <= cutoff:
        return None
    return req_method


def _positive_int(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


@dataclass
class _Pending:
    start: RequestStart
    method: str
    page_asked_if_changed: bool = False
    response: dict[str, Any] | None = None
    decoded_bytes: int = 0

    @property
    def empty_body(self) -> bool:
        return self.method == "HEAD" or (
            self.response is not None and self.response.get("status") in (204, 205, 304)
        )


def _completed_request(pending: _Pending, method: str, params: dict[str, Any]) -> bool:
    # Chromium sends ERR_ABORTED for a valid 204 fetch after delivering its headers.
    return method == "Network.loadingFinished" or (
        pending.empty_body and params.get("errorText") == "net::ERR_ABORTED" and params.get("canceled") is True
    )


class CdpResponses:
    """Records in ``capture`` each fetch or XHR whose request began after ``cutoff``, a CDP monotonic timestamp."""

    def __init__(self, capture: NetworkCapture) -> None:
        self._capture = capture
        self._pending: dict[str, _Pending] = {}
        self.cutoff = 0.0

    def clear(self) -> None:
        self._pending.clear()

    def event(self, scope: Hashable, method: str, params: dict[str, Any], read_body: ReadBody) -> None:
        request_id = params.get("requestId")
        if not isinstance(request_id, str):
            return
        pending = self._pending.get(request_id)
        if method == "Network.requestWillBeSent":
            self._request(scope, request_id, params, pending, read_body)
        elif pending is not None:
            self._update(request_id, pending, method, params, read_body)

    def _request(
        self, scope: Hashable, request_id: str, params: dict[str, Any], pending: _Pending | None, read_body: ReadBody,
    ) -> None:
        if pending is not None and isinstance(redirect := params.get("redirectResponse"), dict):
            self._store(request_id, pending, redirect, read_body, redirected=True)
        self._pending.pop(request_id, None)
        req_method = _accepted_request_method(params, self.cutoff)
        if req_method is None:
            return
        if len(self._pending) >= _MAX_PENDING:
            self._pending.pop(next(iter(self._pending)))
        # requestWillBeSent names the headers the page set; a header the browser adds for its cache comes only later.
        headers = params["request"].get("headers")
        asked = isinstance(headers, dict) and any(str(name).lower() == "if-none-match" for name in headers)
        self._pending[request_id] = _Pending(self._capture.request_started(scope), req_method, asked)

    def _update(
        self, request_id: str, pending: _Pending, method: str, params: dict[str, Any], read_body: ReadBody,
    ) -> None:
        if method == "Network.responseReceived" and isinstance(response := params.get("response"), dict):
            pending.response = response
        elif method == "Network.dataReceived":
            pending.decoded_bytes += _positive_int(params.get("dataLength"))
        elif method in ("Network.loadingFinished", "Network.loadingFailed"):
            if pending.response is not None and _completed_request(pending, method, params):
                self._store(request_id, pending, pending.response, read_body)
            self._pending.pop(request_id, None)

    def _store(
        self, request_id: str, pending: _Pending, response: dict[str, Any], read_body: ReadBody,
        *, redirected: bool = False,
    ) -> None:
        url, status = response.get("url"), response.get("status")
        if not isinstance(url, str) or not is_number(status):
            return
        raw_headers = response.get("headers")
        headers = {str(name).lower(): str(value) for name, value in raw_headers.items()} if isinstance(raw_headers, dict) else {}
        body_size = 0 if pending.empty_body else pending.decoded_bytes or None
        raw = RawResponse(
            url, pending.method, int(status), headers,
            lambda: read_body(request_id), redirected, body_size, pending.page_asked_if_changed,
        )
        self._capture.record_response(pending.start, raw)
