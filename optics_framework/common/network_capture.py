"""Capture policy for sources that report request starts and completed responses."""

import asyncio
import inspect
from contextlib import suppress
import json
import re
import time
from collections.abc import Awaitable, Callable, Hashable, Iterable
from dataclasses import dataclass, replace
from functools import wraps
from threading import Lock
from typing import Any
from urllib.parse import urlsplit

from jsonpath_ng.exceptions import JsonPathLexerError, JsonPathParserError

from optics_framework.common import expression
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import mask_secret_values, mask_secrets, masked_excerpt

BODY_LIMIT = 1_000_000
# The method a wait names to claim a server-sent event instead of a fetch or XHR response.
EVENT = "EVENT"
_TOO_LARGE = "too large"
_VALIDATORS = ("etag", "last-modified")
_BUFFER_BYTES = 20_000_000
_BUFFER_COUNT = 200
_TEXT_TYPES = ("text/", "json", "xml", "javascript", "x-www-form-urlencoded")
_CHARSET = re.compile(r'charset="?([\w.:-]+)')
_SHOWN_CHARS = 200
_KEPT_BYTES = 20_000_000


def network_action(method):
    """Signal a request-triggering action before handing control to the source."""

    @wraps(method)
    def marked(self, *args, **kwargs):
        self._network.action_started()
        return method(self, *args, **kwargs)

    return marked


@dataclass(frozen=True, eq=False, repr=False)
class RequestStart:
    scope: Hashable
    sequence: int


@dataclass(frozen=True, eq=False, repr=False)
class RawResponse:
    url: str
    method: str
    status: int
    headers: dict[str, str]
    read_body: Callable[[], Awaitable[bytes | None] | bytes | None]
    redirected: bool = False
    body_size: int | None = None
    # The page's own request asked whether the response changed, so a 304 is what the page got; see asks_if_changed.
    page_asked_if_changed: bool = False


@dataclass(frozen=True)
class _KeptResponse:
    status: int
    headers: dict[str, str]
    body: bytes

    def as_the_page_got(self, raw: RawResponse, body: bytes | None) -> RawResponse:
        """``raw``, a response that revalidates this one, as the page got it; ``body`` is what ``raw`` itself carried."""
        # Chromium's 200 carries the 304's headers and the kept body; other bytes, or none, are the response's own.
        if raw.status == 200 and body != self.body:
            return replace(raw, read_body=lambda: body)  # NOSONAR - replace returns the type it is given
        updates = {key: value for key, value in raw.headers.items() if key not in ("content-type", "content-length")}
        return replace(  # NOSONAR - as above
            raw, status=self.status, headers={**self.headers, **updates}, read_body=lambda: self.body,
            body_size=len(self.body))


def asks_if_changed(header_names: Iterable[str]) -> bool:
    """Whether the headers a page set on its request ask the server if the response changed.

    Fetch hands the page a 304 for such a request as it is. A browser that revalidates what it kept adds the header
    itself, after the page's own headers are reported.
    """
    return any(str(name).lower() in ("if-none-match", "if-modified-since") for name in header_names)


def _names_another_version(kept: dict[str, str], revalidation: dict[str, str]) -> bool:
    """Whether the first validator that both name differs. A 304 need not repeat one, and an ETag is compared weakly (RFC 9110, 13.1.2)."""
    for name in _VALIDATORS:
        if name in kept and name in revalidation:
            return kept[name].removeprefix("W/") != revalidation[name].removeprefix("W/")
    return False


class _Revalidations:
    """The last 200 of each GET that a browser can revalidate, so a revalidated response reports what the page got.

    A browser that kept a response asks the server whether it changed; on a 304 the page gets the kept response, with
    the 304's headers merged in. Drivers report that differently: the 304 itself (Firefox, Selenium), or a 200 that
    carries the 304's headers, so no Content-Type, and the kept body (Chromium).
    """

    def __init__(self, size: int) -> None:
        self._kept: dict[str, _KeptResponse] = {}
        self._size, self._used = size, 0

    def kept_for(self, raw: RawResponse) -> _KeptResponse | None:
        """The kept response that ``raw`` may revalidate, else None."""
        kept = self._kept.get(raw.url) if raw.method == "GET" and not raw.page_asked_if_changed else None
        if kept is None or _names_another_version(kept.headers, raw.headers):
            return None
        if raw.status == 304:
            return kept
        # Otherwise only Chromium's 200 that names no type may be one; a body over the limit cannot be the kept one.
        untyped_200 = raw.status == 200 and not raw.headers.get("content-type")
        return kept if untyped_200 and _body_skip_reason(raw) != _TOO_LARGE else None

    def keep(self, raw: RawResponse, payload: bytes | None) -> None:
        revalidates = any(raw.headers.get(name) for name in _VALIDATORS)
        if raw.method != "GET" or raw.status != 200 or not revalidates or not payload or len(payload) > BODY_LIMIT:
            return
        if (old := self._kept.pop(raw.url, None)) is not None:
            self._used -= len(old.body)
        self._kept[raw.url] = _KeptResponse(raw.status, dict(raw.headers), payload)
        self._used += len(payload)
        while self._used > self._size:
            self._used -= len(self._kept.pop(next(iter(self._kept))).body)

    def clear(self) -> None:
        self._kept.clear()
        self._used = 0


@dataclass(frozen=True, eq=False, repr=False)
class _CapturedResponse:
    start: RequestStart
    result: dict[str, Any]
    size: int

    def fits(self, url: str, method: str | None, status: int | None) -> bool:
        return (
            (method is None or self.result.get("method") == method)
            and (status is None or self.result.get("status") == status)
            and url_matches(url, self.result["url"])
        )

    def summary(self) -> str:
        if "event" in self.result:
            return f"event {self.result['event']} {_safe_url(self.result['url'])}"
        return f"{self.result['method']} {self.result['status']} {_safe_url(self.result['url'])}"


class _Buffer:
    """Captured entries in completion order; past ``count`` entries or ``size`` bytes the oldest goes."""

    def __init__(self, count: int, size: int) -> None:
        self.entries: list[_CapturedResponse] = []
        self._count, self._size, self._bytes = count, size, 0

    def keep(self, captured: _CapturedResponse) -> None:
        self.entries.append(captured)
        self._bytes += captured.size
        while len(self.entries) > self._count or self._bytes > self._size:
            self._bytes -= self.entries.pop(0).size

    def drop_scope(self, scope: Hashable) -> None:
        self.entries = [entry for entry in self.entries if entry.start.scope != scope]
        self._bytes = sum(entry.size for entry in self.entries)

    def clear(self) -> None:
        self.entries.clear()
        self._bytes = 0

    def claim(
        self, scope: Hashable, boundary: int, url: str, method: str | None, status: int | None
    ) -> dict[str, Any] | None:
        for index, entry in enumerate(self.entries):
            if entry.start.scope == scope and entry.start.sequence > boundary and entry.fits(url, method, status):
                self._bytes -= self.entries.pop(index).size
                return entry.result
        return None


def url_matches(pattern: str, url: str) -> bool:
    """Whether ``url`` fits ``pattern``.

    A pattern with ``*`` is a glob over the whole URL, query string included: ``**`` matches anything,
    ``*`` anything but ``/``, and every other character itself. Any other pattern is a part of the URL.
    """
    if "*" not in pattern:
        return pattern in url
    ends = {0}
    for part in re.split(r"(\*\*|\*)", pattern):
        ends = _glob_ends(part, ends, url)
        if not ends:
            return False
    return len(url) in ends


def _glob_ends(part: str, ends: set[int], url: str) -> set[int]:
    """Where in ``url`` a glob's ``part`` can end, given where what comes before it can end.

    The places are tracked as a set, never backtracked into, so a pattern with many stars costs
    polynomial time, which a regular expression built from it would not.
    """
    if part == "**":
        return set(range(min(ends), len(url) + 1))
    if part == "*":
        reach: dict[int, int] = {}
        for start in sorted(ends):
            slash = url.find("/", start)
            reach.setdefault(len(url) if slash < 0 else slash, start)
        return {
            end for slash, start in reach.items() for end in range(start, slash + 1)
        }
    return {end + len(part) for end in ends if url.startswith(part, end)}


def _safe_url(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<invalid URL>"
    return parts._replace(
        netloc=parts.netloc.rpartition("@")[2], query="", fragment=""
    ).geturl()


def _media_type(header: str) -> str:
    return header.partition(";")[0].strip().lower()


def _declared_length_reason(headers: dict[str, str]) -> str | None:
    length = headers.get("content-length", "").strip()
    if not (length.isascii() and length.isdecimal()):
        return None
    length = length.lstrip("0") or "0"
    if len(length) > len(str(BODY_LIMIT)) or int(length) > BODY_LIMIT:
        return _TOO_LARGE
    return "empty" if length == "0" else None


def _body_skip_reason(response: RawResponse) -> str | None:
    if response.redirected:
        return "redirect"
    if response.body_size == 0:
        return "empty"
    if response.body_size is not None and response.body_size > BODY_LIMIT:
        return _TOO_LARGE
    if reason := _declared_length_reason(response.headers):
        return reason
    content_type = _media_type(response.headers.get("content-type", ""))
    if content_type and not any(kind in content_type for kind in _TEXT_TYPES):
        return "binary"
    return None


def _decode(raw: bytes, content_type: str) -> Any:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        named = _CHARSET.search(content_type)
        try:
            text = raw.decode(named[1] if named else "utf-8", errors="replace")
        except (LookupError, ValueError):
            text = raw.decode("utf-8", errors="replace")
    if "json" in _media_type(content_type):
        with suppress(ValueError, RecursionError):
            return json.loads(text)
    return text


def _finalize_body(raw: bytes | None, content_type: str) -> tuple[Any, str | None, int]:
    if raw is None:
        return None, "unavailable", 0
    if not raw:
        return None, "empty", 0
    if len(raw) > BODY_LIMIT:
        return None, _TOO_LARGE, 0
    return _decode(raw, content_type), None, len(raw)


class NetworkCapture:
    """Event sink for a session's source.

    A source opens a scope for each page or web context, retains the token from
    request_started, and calls request_finished in completion order on its event
    loop. Its body reader returns the decoded body; a declared Content-Length
    is checked before the read and the decoded size after it. Only
    action_started may be called from a different thread.
    """

    def __init__(self) -> None:
        self._scopes: set[Hashable] = set()
        self._responses = _Buffer(_BUFFER_COUNT, _BUFFER_BYTES)
        # Events have a buffer of their own, so a busy stream never pushes a response out.
        self._events = _Buffer(_BUFFER_COUNT, _BUFFER_BYTES)
        self._records_events = False
        self._revalidations = _Revalidations(_KEPT_BYTES)
        self._sequence = self._boundary = 0
        self._sequence_lock = Lock()
        self._completion_lock = asyncio.Lock()

    def open_scope(self, scope: Hashable) -> None:
        self._scopes.add(scope)

    def close_scope(self, scope: Hashable) -> None:
        self._scopes.discard(scope)
        self._responses.drop_scope(scope)
        self._events.drop_scope(scope)

    def clear(self) -> None:
        self._scopes.clear()
        self._responses.clear()
        self._events.clear()
        self._revalidations.clear()
        self._records_events = False

    def record_events(self) -> None:
        """Say that the source reports server-sent events through ``event_received``; until then a wait for one is refused."""
        self._records_events = True

    def action_started(self) -> None:
        with self._sequence_lock:
            self._boundary = self._sequence

    def request_started(self, scope: Hashable) -> RequestStart:
        with self._sequence_lock:
            self._sequence += 1
            return RequestStart(scope, self._sequence)

    def request_started_before_action(self, scope: Hashable) -> RequestStart:
        """The start of a request made before the latest action, which a timeout reports but no wait claims."""
        return RequestStart(scope, 0)

    async def request_finished(
        self,
        start: RequestStart,
        describe: Callable[[], Awaitable[RawResponse | None]],
    ) -> None:
        # Serialise transfers so a later completion cannot overtake an earlier one
        # during browser I/O or allocate another body while it is being decoded.
        async with self._completion_lock:
            if start.scope not in self._scopes or (raw := await describe()) is None:
                return
            await self._capture(start, raw)

    def record_response(self, start: RequestStart, raw: RawResponse) -> None:
        """Store a completed response from a synchronous source using the shared policy."""
        if start.scope not in self._scopes:
            return
        if (kept := self._revalidations.kept_for(raw)) is not None:
            raw = kept.as_the_page_got(raw, raw.read_body() if raw.status == 200 else None)  # type: ignore[arg-type]
        skip = _body_skip_reason(raw)
        payload = None if skip else raw.read_body()
        self._revalidations.keep(raw, payload)  # type: ignore[arg-type]
        self._finish_capture(start, raw, payload, skip)  # type: ignore[arg-type]

    async def _capture(self, start: RequestStart, raw: RawResponse) -> None:
        if (kept := self._revalidations.kept_for(raw)) is not None:
            body = raw.read_body() if raw.status == 200 else None
            if inspect.isawaitable(body):
                body = await body
            raw = kept.as_the_page_got(raw, body)
        skip = _body_skip_reason(raw)
        payload = None if skip else raw.read_body()
        if inspect.isawaitable(payload):
            payload = await payload
        self._revalidations.keep(raw, payload)
        self._finish_capture(start, raw, payload, skip)

    def _finish_capture(
        self, start: RequestStart, raw: RawResponse, payload: bytes | None, skip: str | None,
    ) -> None:
        if start.scope not in self._scopes:
            return
        body, reason, size = (None, skip, 0) if skip else _finalize_body(payload, raw.headers.get("content-type", "").lower())
        self._store_result(start, raw, body, reason, size)

    def _store_result(
        self, start: RequestStart, raw: RawResponse, body: Any, reason: str | None, size: int,
    ) -> None:
        headers = {
            key: "***" if key.lower() == "set-cookie" else value
            for key, value in raw.headers.items()
        }
        result = {
            "url": raw.url,
            "method": raw.method,
            "status": raw.status,
            "headers": headers,
            "body": body,
        }
        if reason is not None:
            result["reason"] = reason
        self._responses.keep(_CapturedResponse(start, result, size))

    def event_received(
        self, scope: Hashable, url: str, event: str, data: str, event_id: str
    ) -> None:
        """Queue one server-sent event for a wait with method EVENT; it counts from when it arrives, not when its stream opened."""
        start = self.request_started(scope)
        # No completion lock: events keep a buffer of their own, so one never waits behind a response's body read.
        if scope not in self._scopes:
            return
        raw = data.encode("utf-8", errors="replace")
        result: dict[str, Any] = {"url": url, "event": event, "data": None, "id": event_id}
        if len(raw) > BODY_LIMIT:
            result["reason"] = _TOO_LARGE
            self._events.keep(_CapturedResponse(start, result, 0))
            return
        result["data"] = _decode(raw, "application/json")
        self._events.keep(_CapturedResponse(start, result, len(raw)))

    async def wait(
        self,
        scope: Hashable,
        url: str,
        method: str | None,
        status: int | None,
        timeout_s: float,
    ) -> dict[str, Any]:
        method = self._wanted_method(method)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while (found := self._claim(scope, url, method, status)) is None:
            remaining = deadline - loop.time()
            if remaining <= 0 or scope not in self._scopes:
                raise self._timeout(scope, url, method, status, timeout_s)
            await asyncio.sleep(min(0.1, remaining))
        return found

    def _wanted_method(self, method: str | None) -> str | None:
        method = method.upper() if method else None
        if method == EVENT and not self._records_events:
            raise OpticsError(
                Code.E0105,
                message=f"This driver does not record server-sent events, so a wait with method={EVENT} cannot be met.",
            )
        return method

    def _sleep_until(self, end: float) -> None:
        remaining = end - time.monotonic()
        if remaining > 0:
            time.sleep(min(0.1, remaining))

    def wait_sync(
        self,
        scope: Hashable,
        url: str,
        method: str | None,
        status: int | None,
        timeout_s: float,
        *,
        poll: Callable[[], None] | None = None,
        deadline: float | None = None,
    ) -> dict[str, Any]:
        """Claim a matching response synchronously, calling ``poll`` between checks when provided."""
        method = self._wanted_method(method)
        end = time.monotonic() + timeout_s if deadline is None else deadline
        while (found := self._claim(scope, url, method, status)) is None:
            if end - time.monotonic() <= 0 or scope not in self._scopes:
                raise self._timeout(scope, url, method, status, timeout_s)
            if poll is not None:
                poll()
                if (found := self._claim(scope, url, method, status)) is not None:
                    return found
            self._sleep_until(end)
        return found

    def _claim(
        self, scope: Hashable, url: str, method: str | None, status: int | None
    ) -> dict[str, Any] | None:
        with self._sequence_lock:
            boundary = self._boundary
        if method == EVENT:
            return self._events.claim(scope, boundary, url, None, None)
        return self._responses.claim(scope, boundary, url, method, status)

    def _timeout(
        self,
        scope: Hashable,
        url: str,
        method: str | None,
        status: int | None,
        timeout_s: float,
    ) -> OpticsError:
        events = method == EVENT
        if events:
            wanted = "event"
        else:
            wanted = " ".join(filter(None, (method, str(status) if status else None, "response")))
        same_page = [r for r in (self._events if events else self._responses).entries if r.start.scope == scope]
        seen = ", ".join(r.summary() for r in same_page[-10:]) or "none"
        with self._sequence_lock:
            boundary = self._boundary
        missed_events = not events and any(
            e.start.scope == scope and e.start.sequence > boundary and e.fits(url, None, None)
            for e in self._events.entries
        )
        return OpticsError(
            Code.E0401,
            message=mask_secrets(
                f"No {wanted} to '{_safe_url(url)}' came within {timeout_s:g}s; "
                f"other {'events' if events else 'responses'}: {seen}. "
                "Only a request that started after the last action counts. A server-sent event counts "
                f"from when it arrives and only a wait with method={EVENT} claims it; any other streaming "
                "response is never delivered."
                + (f" Server-sent events to that URL did arrive: add method={EVENT} to wait for them." if missed_events else "")
            ),
        )


def _diagnostic_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            mask_secrets(str(key)): _diagnostic_value(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_diagnostic_value(item) for item in value]
    return mask_secret_values(value)


def prepare_response_assertion(path: str, condition: str | None):
    with suppress(JsonPathLexerError, JsonPathParserError):
        parsed = expression.jsonpath_parse(path)
        if condition is None:
            return parsed
        try:
            expression.validate_condition(condition)
            return parsed
        except OpticsError as error:
            code = error.code
        raise OpticsError(
            code, message=mask_secrets(f"Invalid response condition '{condition}'")
        )
    raise OpticsError(
        Code.E0403, message=mask_secrets(f"'{path}' is not a valid JSONPath")
    )


def _response_value(response: dict[str, Any], path: str, parsed) -> Any:
    if "reason" in response:
        raise OpticsError(
            Code.E0401,
            message=mask_secrets(
                f"Cannot check JSONPath '{path}'; its body is not kept: {response['reason']}"
            ),
        )
    matches = parsed.find(response["data"] if "event" in response else response["body"])
    if matches:
        return matches[0].value
    raise OpticsError(
        Code.E0401,
        message=mask_secrets(f"JSONPath '{path}' found no match in the response body"),
    )


def _condition_matches(condition: str, value: Any) -> bool:
    try:
        return bool(expression.check_condition(condition, value))
    except OpticsError as error:
        code = error.code
    # Conversion errors can quote the matched value. Keep them out of the SDK exception chain.
    raise OpticsError(
        code,
        message=mask_secrets(f"Could not evaluate response condition '{condition}'"),
    )


def check_response_body(
    response: dict[str, Any], path: str, condition: str | None, parsed
) -> None:
    value = _response_value(response, path, parsed)
    if condition and not _condition_matches(condition, value):
        shown = masked_excerpt(
            json.dumps(_diagnostic_value(value), default=str, ensure_ascii=False), _SHOWN_CHARS
        )
        message = mask_secrets(
            f"The response failed '{condition}' at JSONPath '{path}': the value is "
        )
        raise OpticsError(Code.E0401, message=f"{message}{shown}")
