"""The pause between a web lookup's polls. A step can install a waiter that spends the pause on something useful
(reading the screen) and ends the lookup early once that found the element."""
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

# Called with the seconds to pause; returns True when the lookup should give up because the element was found elsewhere.
Waiter = Callable[[float], bool]

_waiter: ContextVar[Waiter | None] = ContextVar("poll_waiter", default=None)


@contextmanager
def during(waiter: Waiter) -> Iterator[None]:
    """Inside, the web lookups of this context pause through ``waiter``."""
    token = _waiter.set(waiter)
    try:
        yield
    finally:
        _waiter.reset(token)


def give_up(interval: float, deadline: float) -> bool:
    """After a poll that missed: True once ``deadline`` (``time.monotonic``) has passed or the waiter found the element;
    otherwise pause up to ``interval`` (never past the deadline) and return False."""
    left = deadline - time.monotonic()
    if left <= 0:
        return True
    pause = min(interval, left)
    waiter = _waiter.get()
    if waiter is None:
        time.sleep(pause)
        return False
    return waiter(pause)
