"""The pause between a web lookup's polls, and between an assertion's rounds. A step can install a waiter that spends
the pause on something useful (reading the screen) and ends the lookup early once that found the element, and a check
that an assertion runs after each round that found nothing."""
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from optics_framework.common.logging_config import internal_logger

# Called with the seconds to pause and the seconds left before the deadline; returns True when the lookup should give
# up because the element was found elsewhere.
Waiter = Callable[[float, float], bool]

_waiter: ContextVar[Waiter | None] = ContextVar("poll_waiter", default=None)
_round_check: ContextVar[Callable[[], None] | None] = ContextVar("assert_round_check", default=None)


@dataclass
class Fallbacks:
    """The locators after a step's element in its fallback list, which a web lookup for the element looks for in the
    same wait, in list order."""

    locators: tuple[str, ...]
    ran_out: bool = False  # the lookup waited out its whole timeout and found none of them


_fallbacks: ContextVar[Fallbacks | None] = ContextVar("poll_fallbacks", default=None)
_once: ContextVar[bool] = ContextVar("poll_once", default=False)


@contextmanager
def for_step(fallbacks: Fallbacks | None = None, once: bool = False) -> Iterator[None]:
    """Inside, a web lookup for the step's element also looks for ``fallbacks``; with ``once`` it looks once and does
    not wait, because an earlier try of the step already waited for that element."""
    fallbacks_token, once_token = _fallbacks.set(fallbacks), _once.set(once)
    try:
        yield
    finally:
        _once.reset(once_token)
        _fallbacks.reset(fallbacks_token)


def fallbacks() -> Fallbacks | None:
    """The later locators the step's web lookup looks for too, or None."""
    return _fallbacks.get()


def timeout(seconds: float) -> float:
    """The wait of a step's web lookup: none once an earlier try of the step waited for its element."""
    return 0.0 if _once.get() else seconds


def in_order(element: str, fallbacks: Fallbacks | None) -> tuple[str, ...]:
    """What one look of a lookup for ``element`` tries, in order."""
    return (element, *fallbacks.locators) if fallbacks else (element,)


@contextmanager
def during(waiter: Waiter) -> Iterator[None]:
    """Inside, the web lookups of this context pause through ``waiter``."""
    token = _waiter.set(waiter)
    try:
        yield
    finally:
        _waiter.reset(token)


@contextmanager
def checking_rounds(check: Callable[[], None]) -> Iterator[None]:
    """Inside, each assertion round that finds nothing and has time left calls ``check``, which may raise to end the wait."""
    token = _round_check.set(check)
    try:
        yield
    finally:
        _round_check.reset(token)


def round_missed() -> None:
    check = _round_check.get()
    if check is not None:
        check()


def _give_up(interval: float, deadline: float) -> bool:
    """After a poll that missed: True once ``deadline`` (``time.monotonic``) has passed or the waiter found the element;
    otherwise pause and return False. Without a waiter the pause is ``interval``, as before; a waiter's pause stops at
    the deadline."""
    left = deadline - time.monotonic()
    if left <= 0:
        return True
    waiter = _waiter.get()
    if waiter is None:
        time.sleep(interval)
        return False
    return waiter(min(interval, left), left)


class Looks:
    """The pauses of one web lookup. When a screen read ends the wait early, the page gets one more look, so a page
    element that appeared while OCR was reading still wins over the read. A lookup that also looks for ``fallbacks``
    marks them run out when it waits until its deadline."""

    def __init__(self, interval: float, deadline: float, fallbacks: Fallbacks | None = None):
        self._interval, self._deadline, self._last = interval, deadline, False
        self._fallbacks = fallbacks

    def over(self) -> bool:
        """After a look that missed: True when the lookup should return nothing."""
        if self._last:
            return True
        if not _give_up(self._interval, self._deadline):
            return False
        if time.monotonic() >= self._deadline:
            if self._fallbacks is not None:
                self._fallbacks.ran_out = True
            return True
        self._last = True
        return False


def found(element: str, locator: str) -> None:
    """Log a lookup for ``element`` that a later locator of its step answered."""
    if locator != element:
        internal_logger.info("Found the fallback locator '%s' while waiting for '%s'.", locator, element)
