"""Bounded, owner-scoped evidence for completed hosted keywords."""

import hmac
import math
import os
from collections import OrderedDict, deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from secrets import token_bytes
from threading import Lock, Timer
from time import monotonic
from typing import Any
from uuid import uuid4

from optics_framework.common import keyword_outcome
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.logging_config import internal_logger

MAX_RECORDS = 128
HISTORY = 12
MAX_ATTEMPTS = 20
TTL_S = 900
NOT_FOUND = "Failure evidence not found"
_STRATEGIES = ("XPath", "Text", "OCR", "Image")
Owner = tuple[str, ...]
_OWNER_KEY = token_bytes(32)


def _owner_digest(owner: Owner) -> bytes:
    """Retain a comparison key instead of a name or transport header."""
    return hmac.digest(_OWNER_KEY, repr(owner).encode(), "sha256")


def enabled() -> bool:
    return os.getenv("OPTICS_FAILURE_EVIDENCE") == "1"


def _code(error: BaseException) -> str:
    return error.code.value if isinstance(error, OpticsError) and isinstance(error.code, Code) else Code.E0401.value


@dataclass(frozen=True)
class Keyword:
    keyword: str
    status: str
    error_code: str | None
    attempts: tuple[str, ...]
    lookup_ms: tuple[tuple[str, float], ...]
    strategy: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "keyword": self.keyword,
            "status": self.status,
            "error_code": self.error_code,
            "attempts": [
                {"status": "success", "error_code": None} if code == "success"
                else {"status": "failed", "error_code": code}
                for code in self.attempts
            ],
            "lookup_ms": dict(self.lookup_ms),
            "strategy": self.strategy,
        }


class Store:
    """First failures by reference, evicting by publication order. Reads never extend the lifetime."""

    def __init__(self, limit: int = MAX_RECORDS, ttl: float = TTL_S, clock: Callable[[], float] = monotonic) -> None:
        self._lock = Lock()
        self._records: OrderedDict[str, tuple[float, bytes, tuple[Keyword, ...], int]] = OrderedDict()
        self._limit, self._ttl, self._clock = limit, ttl, clock
        self._timer: Timer | None = None

    def _expire(self, now: float) -> None:
        while self._records and next(iter(self._records.values()))[0] <= now:
            self._records.popitem(last=False)

    def _schedule_expiry(self, now: float) -> None:
        if self._timer is None and self._records and self._clock is monotonic:
            when = next(iter(self._records.values()))[0]
            self._timer = Timer(max(0, when - now), self._on_expiry)
            self._timer.daemon = True
            self._timer.start()

    def _on_expiry(self) -> None:
        with self._lock:
            self._timer = None
            now = self._clock()
            self._expire(now)
            self._schedule_expiry(now)

    def put(self, ref: str, owner: bytes, steps: tuple[Keyword, ...], omitted: int) -> None:
        with self._lock:
            now = self._clock()
            self._expire(now)
            self._records[ref] = (now + self._ttl, owner, steps, omitted)
            if len(self._records) > self._limit:
                self._records.popitem(last=False)
            self._schedule_expiry(now)

    def get(self, ref: str, owner: Owner | None) -> dict[str, Any] | None:
        if owner is None or len(ref) != 32:
            return None
        with self._lock:
            self._expire(self._clock())
            record = self._records.get(ref)
            if record is None or not hmac.compare_digest(record[1], _owner_digest(owner)):
                return None
            _, _, steps, omitted = record
        return {"version": 1, "omitted_steps": omitted, "steps": [step.as_dict() for step in steps]}


store = Store()
_attempts: ContextVar[list[str] | None] = ContextVar("evidence_attempts", default=None)


@contextmanager
def attempt() -> Iterator[None]:
    """Collect one completed parameter combination, with its own code if fallback has to advance."""
    attempts = _attempts.get()
    try:
        yield
    except Exception as exc:
        if attempts is not None and len(attempts) < MAX_ATTEMPTS:
            attempts.append(_code(exc))
        raise
    else:
        if attempts is not None and len(attempts) < MAX_ATTEMPTS:
            attempts.append("success")


class Capture:
    """One rolling history per live device. A terminal failure publishes it and releases live state."""

    def __init__(self, owner: Owner) -> None:
        self.ref = uuid4().hex
        self._owner = _owner_digest(owner)
        self._lock = Lock()
        self._steps: deque[Keyword] = deque(maxlen=HISTORY)
        self._omitted = 0
        self._closed = False

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._steps.clear()

    def _complete(self, keyword: str, code: str | None, attempts: list[str], outcome: keyword_outcome.Outcome) -> None:
        # Keyword is a registered identity. Strategy names and codes come from closed sets.
        timings = tuple(
            (name, round(seconds * 1000, 3))
            for name in _STRATEGIES
            if (seconds := outcome.lookup_s.get(name)) is not None and math.isfinite(seconds * 1000) and seconds >= 0
        )
        strategy = outcome.strategy if outcome.strategy in _STRATEGIES else None
        step = Keyword(keyword, "failed" if code else "success", code, tuple(attempts), timings, strategy)
        with self._lock:
            if self._closed:
                return
            if len(self._steps) == HISTORY:
                self._omitted = min(self._omitted + 1, 2**31 - 1)
            self._steps.append(step)
            if code:
                try:
                    store.put(self.ref, self._owner, tuple(self._steps), self._omitted)
                finally:
                    self._closed = True
                    self._steps.clear()

    def _safe_complete(
        self, keyword: str, code: str | None, attempts: list[str], outcome: keyword_outcome.Outcome,
    ) -> None:
        try:
            self._complete(keyword, code, attempts, outcome)
        except Exception:  # noqa: BLE001 - diagnostic failure must never affect the keyword
            internal_logger.warning("Could not retain hosted failure evidence")

    def keyword(self, name: str):
        return nullcontext() if self._closed else self._collect(name)

    @contextmanager
    def _collect(self, name: str) -> Iterator[None]:
        attempts: list[str] = []
        token = _attempts.set(attempts)
        outer = keyword_outcome.current()
        try:
            with nullcontext(outer) if outer is not None else keyword_outcome.capture(messages=False) as outcome:
                try:
                    yield
                except Exception as exc:
                    self._safe_complete(name, _code(exc), attempts, outcome)
                    raise
                else:
                    code = Code.E0401.value if outcome.silent_fails and outcome.silent else None
                    self._safe_complete(name, code, attempts, outcome)
        finally:
            _attempts.reset(token)
