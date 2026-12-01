"""Let a web locator use its polling interval to wait for an optional screen match."""
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_wait: ContextVar[Callable[[float, float], bool] | None] = ContextVar("web_poll_wait", default=None)


@contextmanager
def during_polls(wait: Callable[[float, float], bool]) -> Iterator[None]:
    token = _wait.set(wait)
    try:
        yield
    finally:
        _wait.reset(token)


def another_match(interval: float, deadline: float) -> bool:
    interval = min(interval, max(0.0, deadline - time.monotonic()))
    wait = _wait.get()
    if wait is not None:
        return wait(interval, deadline)
    time.sleep(interval)
    return False


def finished(interval: float, deadline: float) -> bool:
    """Stop at the deadline or when a competing screen match is ready."""
    return time.monotonic() >= deadline or another_match(interval, deadline)
