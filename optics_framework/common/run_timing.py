"""Where a keyword's time goes: one clock per keyword, split into buckets.

The runner opens a clock around each keyword (``keyword_clock``). Code that spends time on
something other than Optics' own work wraps it in ``timed(bucket)``: the drivers time every
command they send, the OCR, image and LLM engines time their calls, and deliberate waits time
their sleeps. Only the outermost ``timed`` block counts, so a page source read inside an
engine call is not counted twice. What no bucket holds is Optics' own work (``optics``).

Without an open clock, ``timed`` costs one context variable read. A lookup that runs on
another thread in a copied context adds to the same clock, under a lock.

This module imports nothing from the package, so every layer can use it.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

PAGE_SOURCE = "page_source"
SCREENSHOT = "screenshot"
DRIVER = "driver"
OCR = "ocr"
IMAGE = "image"
LLM = "llm"
WAIT = "wait"
OPTICS = "optics"
# The order a report lists the buckets in; ``optics`` is the rest and comes last.
BUCKETS = (PAGE_SOURCE, DRIVER, SCREENSHOT, OCR, IMAGE, LLM, WAIT, OPTICS)

_WEBDRIVER_BUCKETS = {
    "getPageSource": PAGE_SOURCE,
    "screenshot": SCREENSHOT,
    "elementScreenshot": SCREENSHOT,
}
_PLAYWRIGHT_BUCKETS = {"content": PAGE_SOURCE, "screenshot": SCREENSHOT}


class KeywordClock:
    """The time one keyword spent in each bucket, and in each driver command."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._start = time.perf_counter()
        self._seconds: dict[str, float] = {}
        self._calls: dict[str, int] = {}
        self._commands: dict[str, list[float]] = {}

    def add(self, bucket: str, seconds: float, command: str | None = None) -> None:
        with self._lock:
            self._seconds[bucket] = self._seconds.get(bucket, 0.0) + seconds
            self._calls[bucket] = self._calls.get(bucket, 0) + 1
            if command:
                spent = self._commands.setdefault(command, [0.0, 0])
                spent[0] += seconds
                spent[1] += 1

    def summary(self) -> dict[str, Any]:
        """The keyword's time so far: ``total_s``, ``buckets`` and ``driver_commands``.

        ``optics`` is the total less every other bucket. Lookups that overlap on threads can
        add up to more than the total; ``optics`` is then 0.
        """
        total = time.perf_counter() - self._start
        with self._lock:
            seconds, calls = dict(self._seconds), dict(self._calls)
            commands = {
                name: (spent[0], int(spent[1]))
                for name, spent in self._commands.items()
            }
        buckets = {
            bucket: {"s": round(seconds[bucket], 4), "calls": calls[bucket]}
            for bucket in BUCKETS
            if bucket in seconds
        }
        buckets[OPTICS] = {"s": round(max(0.0, total - sum(seconds.values())), 4)}
        return {
            "total_s": round(total, 4),
            "buckets": buckets,
            "driver_commands": {
                name: {"s": round(s, 4), "calls": n}
                for name, (s, n) in sorted(
                    commands.items(), key=lambda item: -item[1][0]
                )
            },
        }


_clock: ContextVar[KeywordClock | None] = ContextVar("keyword_clock", default=None)
_inside: ContextVar[bool] = ContextVar("keyword_clock_inside", default=False)


def current() -> KeywordClock | None:
    """The clock of the keyword that runs now, or ``None`` outside a keyword."""
    return _clock.get()


@contextmanager
def keyword_clock() -> Iterator[KeywordClock]:
    """Open a new clock for one keyword; the clock open before it comes back at the end."""
    clock = KeywordClock()
    token = _clock.set(clock)
    try:
        yield clock
    finally:
        _clock.reset(token)


@contextmanager
def timed(bucket: str, command: str | None = None) -> Iterator[None]:
    """Add the time spent inside the block to ``bucket``, unless an outer block already counts it."""
    clock = _clock.get()
    token = _inside.set(True) if clock is not None and not _inside.get() else None
    start = time.perf_counter()
    try:
        yield
    finally:
        if token is not None:
            seconds = time.perf_counter() - start
            _inside.reset(token)
            clock.add(bucket, seconds, command)


def timed_method(bucket: str, method: Callable[..., Any]) -> Callable[..., Any]:
    """``method``, with each call timed in ``bucket``."""

    def call(*args: Any, **kwargs: Any) -> Any:
        with timed(bucket):
            return method(*args, **kwargs)

    call.__wrapped__ = method  # type: ignore[attr-defined]
    for name in ("__name__", "__qualname__", "__doc__", "__module__"):
        setattr(call, name, getattr(method, name, None))
    return call


def webdriver_bucket(command: str) -> str:
    """The bucket of a WebDriver command, such as ``getPageSource`` or ``findElement``."""
    return _WEBDRIVER_BUCKETS.get(command, DRIVER)


def time_webdriver_commands(webdriver: Any) -> None:
    """Time every command that ``webdriver`` sends to its server (Appium or Selenium)."""
    executor = getattr(webdriver, "command_executor", None)
    execute = getattr(executor, "execute", None)
    if execute is None or getattr(execute, "_optics_timed", False):
        return

    def timed_execute(command: str, params: Any = None) -> Any:
        with timed(webdriver_bucket(command), command):
            return execute(command, params)

    timed_execute._optics_timed = True  # type: ignore[attr-defined]
    executor.execute = timed_execute


def playwright_call(coro: Any) -> tuple[str, str]:
    """The bucket and the name of a Playwright coroutine, such as ``Page.content``."""
    name = getattr(coro, "__qualname__", "") or type(coro).__name__
    return _PLAYWRIGHT_BUCKETS.get(name.rpartition(".")[2], DRIVER), name
