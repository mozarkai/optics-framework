"""Shared browser network-response capture, filtering, decoding, masking and action-cutoff logic."""
from __future__ import annotations

import bisect
import json
import re
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlsplit

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger, is_secret_name, mask_secrets

DEFAULT_MAX_RESPONSES = 200
DEFAULT_MAX_TOTAL_BYTES = 20_000_000
DEFAULT_MAX_BODY_BYTES = 1_000_000
RESPONSES_LISTED = 10

_TEXT_TYPES = ("text/", "json", "xml", "javascript", "x-www-form-urlencoded")
_CHARSET = re.compile(r'charset="?([\w.:-]+)', re.IGNORECASE)
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")
_SENSITIVE_HEADERS = frozenset({"set-cookie", "set-cookie2"})
_CREDENTIAL_HEADERS = frozenset({
    *_SENSITIVE_HEADERS,
    "authorization",
    "proxy-authorization",
    "www-authenticate",
    "proxy-authenticate",
})


def is_text_content_type(content_type: str) -> bool:
    """Whether ``content_type`` represents a text-decodable HTTP body."""
    lowered = content_type.lower()
    return any(kind in lowered for kind in _TEXT_TYPES)


def is_credential_header(name: str) -> bool:
    """Whether ``name`` can carry credentials or tokens that must be redacted."""
    return name.lower() in _CREDENTIAL_HEADERS or is_secret_name(name)


def body_skip_reason(
    headers: Mapping[str, str],
    *,
    redirected: bool = False,
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
) -> str | None:
    """Pre-read skip reason (``redirect``, ``too large``, ``empty``, or ``binary``) from metadata, else None."""
    if redirected:
        return "redirect"
    lowered = {k.lower(): v for k, v in headers.items()}
    length = lowered.get("content-length", "").strip()
    if length.isdigit() and int(length) > max_body_bytes:
        return "too large"
    if length == "0":
        return "empty"
    content_type = lowered.get("content-type", "").lower()
    if content_type and not is_text_content_type(content_type):
        return "binary"
    return None


def without_query(url: str) -> str:
    """``url`` without its credentials, query string and fragment, so tokens never reach reports."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "<unparsable url>"
    return parts._replace(netloc=parts.netloc.rpartition("@")[2], query="", fragment="").geturl()


def mask_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Return a copy of ``headers`` with cookie and credential-bearing headers redacted."""
    return {
        name: "***" if is_credential_header(name) else value
        for name, value in headers.items()
    }


def url_matches(pattern: str, url: str) -> bool:
    """Whether ``url`` fits ``pattern``.

    A pattern with ``*`` is a glob over the whole URL, query string included: ``**`` matches anything,
    ``*`` anything but ``/``, and every other character itself. Any other pattern is a substring of the URL.
    """
    if "*" not in pattern:
        return pattern in url
    return _glob_matches(pattern, url, star_matches_slash=False)


def _glob_matches(pattern: str, value: str, *, star_matches_slash: bool) -> bool:
    """Polynomial-time glob matcher tracking reachable end indices instead of regex backtracking."""
    splitter = r"(\*)" if star_matches_slash else r"(\*\*|\*)"
    ends = {0}
    for part in re.split(splitter, pattern):
        if part == "**" or (part == "*" and star_matches_slash):
            ends = set(range(min(ends), len(value) + 1))
        elif part == "*":
            ends = _non_slash_ends(ends, value)
        else:
            ends = {end + len(part) for end in ends if value.startswith(part, end)}
        if not ends:
            return False
    return len(value) in ends


def _non_slash_ends(ends: set[int], value: str) -> set[int]:
    reach: dict[int, int] = {}
    for start in sorted(ends):
        slash = value.find("/", start)
        reach.setdefault(len(value) if slash < 0 else slash, start)
    return {end for slash, start in reach.items() for end in range(start, slash + 1)}


def decode_body(raw: bytes, content_type: str) -> str:
    """Decode ``raw`` as UTF-8 first (Chromium/WebKit hand over UTF-8 text), then by charset."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        named = _CHARSET.search(content_type)
        try:
            return raw.decode(named[1] if named else "utf-8", errors="replace")
        except LookupError:
            return raw.decode("utf-8", errors="replace")


def parse_body(
    raw: bytes | str,
    headers: Mapping[str, str],
    *,
    redirected: bool = False,
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
) -> tuple[Any, str | None, int]:
    """Parse a response body as JSON or text, or return ``(None, reason, 0)`` when skipped."""
    skip = body_skip_reason(headers, redirected=redirected, max_body_bytes=max_body_bytes)
    if skip is not None:
        return None, skip, 0
    if not raw:
        return None, "empty", 0
    raw_bytes = raw.encode("utf-8", errors="replace") if isinstance(raw, str) else raw
    if len(raw_bytes) > max_body_bytes:
        return None, "too large", 0
    content_type = next((v for k, v in headers.items() if k.lower() == "content-type"), "").lower()
    text = raw if isinstance(raw, str) else decode_body(raw_bytes, content_type)
    if "json" in content_type:
        try:
            return json.loads(text), None, len(raw_bytes)
        except (ValueError, RecursionError):
            internal_logger.debug("[NetworkCapture] A %s response body is not valid JSON; keeping it as text", content_type)
    return text, None, len(raw_bytes)


def parse_header_assertions(headers: Any) -> list[tuple[str, str | None]]:
    """Parse header assertions from a mapping, JSON object, ``Name: value`` or newline-separated rules."""
    if headers is None:
        return []
    if isinstance(headers, Mapping):
        return _mapping_header_checks(headers)
    if not isinstance(headers, str):
        raise OpticsError(
            Code.E0403,
            message="headers must be a string or a mapping of header names to expected values",
        )
    text = headers.strip()
    if not text:
        return []
    if text.startswith("{"):
        return _json_header_checks(text)
    return [_parse_header_line(line) for line in text.splitlines() if line.strip()]


def _mapping_header_checks(headers: Mapping[Any, Any]) -> list[tuple[str, str | None]]:
    checks: list[tuple[str, str | None]] = []
    for key, value in headers.items():
        if not isinstance(key, str):
            raise OpticsError(Code.E0403, message=f"Header name must be a string, got {type(key).__name__}")
        name = _valid_header_name(key.strip())
        if value is not None and (isinstance(value, bool) or not isinstance(value, (str, int, float))):
            raise OpticsError(
                Code.E0403,
                message=f"Expected value for header '{name}' must be a string, number, or None",
            )
        checks.append((name, None if value is None else str(value).strip()))
    return checks


def _json_header_checks(text: str) -> list[tuple[str, str | None]]:
    try:
        parsed = json.loads(text)
    except ValueError as e:
        raise OpticsError(Code.E0403, message=f"Invalid headers JSON: {e}", cause=e) from e
    if not isinstance(parsed, dict):
        raise OpticsError(Code.E0403, message="headers JSON must be an object mapping header names to expected values")
    return _mapping_header_checks(parsed)


def _parse_header_line(line: str) -> tuple[str, str | None]:
    if ":" not in line:
        return _valid_header_name(line.strip()), None
    name, expected = line.split(":", 1)
    return _valid_header_name(name.strip()), expected.strip()


def _valid_header_name(name: str) -> str:
    if not name or not _HEADER_NAME_RE.match(name):
        raise OpticsError(
            Code.E0403,
            message=f"Invalid header assertion '{name}': use 'Header-Name: value' or 'Header-Name'",
        )
    return name


def _header_matches(actual: str, expected: str) -> bool:
    candidate = actual.split(";", 1)[0].strip() if ";" not in expected and ";" in actual else actual
    if "*" in expected:
        pattern = expected.casefold()
        return _glob_matches(pattern, actual.casefold(), star_matches_slash=True) or (
            candidate is not actual
            and _glob_matches(pattern, candidate.casefold(), star_matches_slash=True)
        )
    return candidate.casefold() == expected.casefold()


def check_response_headers(
    response_headers: Mapping[str, str],
    checks: Sequence[tuple[str, str | None]],
) -> None:
    """Assert every ``(name, expected)`` rule against ``response_headers``, raising E0401 on mismatch."""
    if not checks:
        return
    by_lower = {k.lower(): v for k, v in response_headers.items()}
    for name, expected in checks:
        key = name.lower()
        shown_name = mask_secrets(name)
        if key not in by_lower:
            raise OpticsError(
                Code.E0401,
                message=f"Response header '{shown_name}' was not present",
            )
        actual = by_lower[key]
        if expected is not None and not _header_matches(actual, expected):
            if is_credential_header(name):
                shown_actual = "***"
                shown_expected = "***"
            else:
                shown_actual = mask_secrets(actual)
                shown_expected = mask_secrets(expected)
            raise OpticsError(
                Code.E0401,
                message=f"Response header '{shown_name}' was '{shown_actual}', expected '{shown_expected}'",
            )


@dataclass(frozen=True, eq=False)
class CapturedResponse:
    """A completed HTTP response kept until a ``Wait For Response`` claims it."""

    seq: int
    url: str
    method: str
    status: int
    headers: dict[str, str]
    body: Any = None
    reason: str | None = None
    size: int = 0
    redirected: bool = False

    def fits(self, url: str, method: Optional[str], status: Optional[int]) -> bool:
        return (
            url_matches(url, self.url)
            and (method is None or self.method == method.upper())
            and (status is not None or not self.redirected)
            and (status is None or self.status == status)
        )

    def result(self) -> dict[str, Any]:
        found = {
            "url": without_query(self.url),
            "method": self.method,
            "status": self.status,
            "headers": mask_headers(self.headers),
            "body": self.body,
        }
        return found if self.reason is None else {**found, "reason": self.reason}

    def summary(self) -> str:
        return f"{self.method} {self.status} {without_query(self.url)}"


class NetworkCapture:
    """Thread-safe bounded response buffer with a driver-independent request-stream cutoff."""

    def __init__(
        self,
        *,
        max_responses: int = DEFAULT_MAX_RESPONSES,
        max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
        on_action: Optional[Callable[[], None]] = None,
    ) -> None:
        if max_responses < 0 or max_total_bytes < 0 or max_body_bytes < 0:
            raise ValueError("NetworkCapture buffer limits must be non-negative")
        self.max_responses = max_responses
        self.max_total_bytes = max_total_bytes
        self.max_body_bytes = max_body_bytes
        self._on_action = on_action
        self._lock = threading.Lock()
        self._responses: list[CapturedResponse] = []
        self._inflight: dict[int, tuple[str, str]] = {}
        self._total_bytes = 0
        self._next_seq = 0
        self._cutoff_seq = 0

    def mark_action(self) -> int:
        """Advance the stream cutoff to exclude any request started before this action."""
        with self._lock:
            self._cutoff_seq = self._next_seq
            cutoff = self._cutoff_seq
        if self._on_action is not None:
            self._on_action()
        return cutoff

    def begin_request(self, url: str = "", method: str = "") -> int:
        """Assign a monotonic stream sequence number when a request starts."""
        with self._lock:
            self._next_seq += 1
            seq = self._next_seq
            self._inflight[seq] = (url, method.upper())
            return seq

    def drop_request(self, seq: int) -> None:
        """Remove a failed or bodyless in-flight request from pending tracking."""
        with self._lock:
            self._inflight.pop(seq, None)

    def record(
        self,
        seq: int,
        url: str,
        method: str,
        status: int,
        headers: Mapping[str, str],
        raw_body: bytes | str,
        *,
        redirected: bool = False,
        unavailable: bool = False,
        skip_reason: str | None = None,
    ) -> CapturedResponse:
        """Mask headers, decode/parse body, and store a captured response ordered by start sequence."""
        masked = mask_headers(headers)
        if unavailable:
            body, reason, size = None, "unavailable", 0
        elif skip_reason is not None:
            body, reason, size = None, skip_reason, 0
        else:
            body, reason, size = parse_body(
                raw_body, masked, redirected=redirected, max_body_bytes=self.max_body_bytes
            )
        entry = CapturedResponse(
            seq=seq,
            url=url,
            method=method.upper(),
            status=status,
            headers=masked,
            body=body,
            reason=reason,
            size=size,
            redirected=redirected,
        )
        with self._lock:
            self._inflight.pop(seq, None)
            bisect.insort(self._responses, entry, key=lambda item: item.seq)
            self._total_bytes += entry.size
            while self._responses and (
                len(self._responses) > self.max_responses or self._total_bytes > self.max_total_bytes
            ):
                dropped = self._responses.pop(0)
                self._total_bytes -= dropped.size
        return entry

    def find_match(
        self,
        url: str,
        method: Optional[str],
        status: Optional[int],
        *,
        allow_pending: bool = False,
    ) -> CapturedResponse | None:
        """Return the earliest matching response in start-sequence order without removing it."""
        with self._lock:
            found = self._first_matching_locked(url, method, status)
            if found is None:
                return None
            if not allow_pending and self._has_earlier_inflight_locked(found.seq, url, method):
                return None
            return found

    def _first_matching_locked(
        self, url: str, method: Optional[str], status: Optional[int]
    ) -> CapturedResponse | None:
        return next(
            (r for r in self._responses if r.seq > self._cutoff_seq and r.fits(url, method, status)),
            None,
        )

    def _has_earlier_inflight_locked(self, candidate_seq: int, url: str, method: Optional[str]) -> bool:
        wanted_method = method.upper() if method is not None else None
        for pending_seq, (pending_url, pending_method) in self._inflight.items():
            if not self._cutoff_seq < pending_seq < candidate_seq:
                continue
            if not pending_url:
                return True
            if url_matches(url, pending_url) and (wanted_method is None or pending_method == wanted_method):
                return True
        return False

    def acknowledge(self, entry: CapturedResponse) -> bool:
        """Remove a previously matched response once all keyword assertions pass."""
        with self._lock:
            index = next((i for i, item in enumerate(self._responses) if item is entry), None)
            if index is None:
                return False
            removed = self._responses.pop(index)
            self._total_bytes -= removed.size
            return True

    def claim(self, url: str, method: Optional[str], status: Optional[int]) -> CapturedResponse | None:
        """Claim and remove the earliest matching response started after the last action."""
        with self._lock:
            found = self._first_matching_locked(url, method, status)
            if found is not None:
                self._responses.remove(found)
                self._total_bytes -= found.size
            return found

    def not_found_error(
        self, url: str, method: Optional[str], status: Optional[int], timeout_s: float
    ) -> OpticsError:
        """Build a masked E0401 error naming what arrived (with query strings stripped)."""
        wanted = " ".join(filter(None, (method and method.upper(), status and str(status), "response")))
        with self._lock:
            seen = ", ".join(mask_secrets(r.summary()) for r in self._responses[-RESPONSES_LISTED:]) or "none"
        return OpticsError(
            Code.E0401,
            message=f"No {wanted} to '{mask_secrets(url)}' came within {timeout_s:g}s; other responses: {seen}. "
            "Only a request that started after the last action counts, and a streaming response (server-sent events) is never delivered.",
        )

    def clear(self) -> None:
        """Drop buffered responses and advance cutoff while keeping stream sequence monotonic."""
        with self._lock:
            self._responses.clear()
            self._inflight.clear()
            self._total_bytes = 0
            self._cutoff_seq = self._next_seq
