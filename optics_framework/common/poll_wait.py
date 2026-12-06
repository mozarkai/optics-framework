"""The pause between a web lookup's polls, and between an assertion's rounds. A step can install a waiter that spends
the pause on something useful (reading the screen) and ends the lookup early once that found the element, and a check
that an assertion runs after each round that found nothing."""
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

# Called with the seconds to pause and the seconds left before the deadline; returns True when the lookup should give
# up because the element was found elsewhere.
Waiter = Callable[[float, float], bool]

_waiter: ContextVar[Waiter | None] = ContextVar("poll_waiter", default=None)
_round_check: ContextVar[Callable[[], None] | None] = ContextVar("assert_round_check", default=None)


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
    element that appeared while OCR was reading still wins over the read."""

    def __init__(self, interval: float, deadline: float):
        self._interval, self._deadline, self._last = interval, deadline, False

    def over(self) -> bool:
        """After a look that missed: True when the lookup should return nothing."""
        if self._last:
            return True
        if not _give_up(self._interval, self._deadline):
            return False
        if time.monotonic() >= self._deadline:
            return True
        self._last = True
        return False
