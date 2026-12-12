"""The pause between a web lookup's polls, and between an assertion's rounds. A step can install a waiter that spends
the pause on something useful (reading the screen) and ends the lookup early once that found the element, and a check
that an assertion runs after each round that found nothing."""
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TypeVar

from optics_framework.common.logging_config import internal_logger

# Called with the seconds to pause and the seconds left before the deadline; returns True when the lookup should give
# up because the element was found elsewhere.
Waiter = Callable[[float, float], bool]
T = TypeVar("T")

_waiter: ContextVar[Waiter | None] = ContextVar("poll_waiter", default=None)
_round_check: ContextVar[Callable[[], None] | None] = ContextVar("assert_round_check", default=None)


@dataclass
class Fallbacks:
    """The locators after a step's element in its fallback list, which a web lookup for the element looks for in the
    same wait, in list order."""

    locators: tuple[str, ...]
    ran_out: bool = False  # the lookup waited out its whole timeout and found none of them
    answer: str | None = None  # the locator, the element's or a later one, whose match the last lookup returned


@dataclass(frozen=True)
class _Step:
    element: str  # the step's element as the sources get it
    fallbacks: Fallbacks | None
    once: bool


_step: ContextVar[_Step | None] = ContextVar("poll_step", default=None)
_check_budget: ContextVar[float | None] = ContextVar("act_check_budget", default=None)


@contextmanager
def for_step(element: str | None = None, fallbacks: Fallbacks | None = None, once: bool = False) -> Iterator[None]:
    """Inside, a web lookup for ``element`` also looks for ``fallbacks``; with ``once`` it looks once and does not
    wait, because an earlier try of the step already waited for it. A lookup for any other element (a popup's tap
    target) is a plain lookup."""
    token = _step.set(None if element is None else _Step(element, fallbacks, once))
    try:
        yield
    finally:
        _step.reset(token)


def _own(element: str) -> _Step | None:
    step = _step.get()
    return step if step is not None and step.element == element else None


def fallbacks(element: str) -> Fallbacks | None:
    """The later locators a web lookup for ``element`` looks for too, when ``element`` is the step's own."""
    step = _own(element)
    return step.fallbacks if step else None


def timeout(element: str, seconds: float) -> float:
    """The wait of a web lookup for ``element``: none once an earlier try of the step waited for it."""
    step = _own(element)
    return 0.0 if step and step.once else seconds


@contextmanager
def brief_checks(seconds: float | None) -> Iterator[None]:
    """Inside, the checks an act runs before it sends anything (a trial press) wait at most ``seconds``: the act is on
    a node a later fallback locator found, and a node that cannot take it must not hold up the element's own wait.
    ``None`` lifts the limit, for a step that such an act runs."""
    token = _check_budget.set(seconds)
    try:
        yield
    finally:
        _check_budget.reset(token)


def checks_kept_short() -> bool:
    """Whether an act now running keeps its checks short (``brief_checks``)."""
    return _check_budget.get() is not None


def check_ms(timeout_ms: float) -> float:
    """How long an act's checks before it sends anything may wait, given its own ``timeout_ms`` (0 for no limit,
    as Playwright reads it)."""
    budget = _check_budget.get()
    if budget is None:
        return timeout_ms
    return budget * 1000 if timeout_ms <= 0 else min(timeout_ms, budget * 1000)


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


def _give_up(interval: float, deadline: float) -> str | None:
    """After a poll that missed: ``"deadline"`` once ``deadline`` (``time.monotonic``) has passed, ``"found"`` when
    the waiter found the element (even if checking its find took it past the deadline); otherwise pause and return
    None. Without a waiter the pause is ``interval``, as before; a waiter's pause stops at the deadline."""
    left = deadline - time.monotonic()
    if left <= 0:
        return "deadline"
    waiter = _waiter.get()
    if waiter is None:
        time.sleep(interval)
        return None
    return "found" if waiter(min(interval, left), left) else None


class Looks:
    """The pauses of one web lookup. When a screen read ends the wait early, the page gets one more look, so a page
    element that appeared while OCR was reading still wins over the read. A lookup that also looks for ``fallbacks``
    marks them run out when it waits until its deadline. After a screen read ended the wait, the last look leaves
    them out: the read found the element itself, which a later locator must not beat."""

    def __init__(self, interval: float, deadline: float, fallbacks: Fallbacks | None = None):
        self._interval, self._deadline, self._last = interval, deadline, False
        self._fallbacks = fallbacks

    def over(self) -> bool:
        """After a look that missed: True when the lookup should return nothing."""
        if self._last:
            return True
        ended = _give_up(self._interval, self._deadline)
        if ended is None:
            return False
        if ended == "deadline":
            if self._fallbacks is not None:
                self._fallbacks.ran_out = True
            return True
        self._last = True
        return False

    def tried(self, own: T, every: T) -> T:
        """What the next look tries: ``every`` lookup, the element's and its later locators', or only the element's
        ``own`` once a screen read ended the wait."""
        return own if self._last and self._fallbacks is not None else every

    @property
    def deadline(self) -> float:
        return self._deadline


def found(element: str, locator: str, fallbacks: Fallbacks | None) -> None:
    """Note which locator answered a lookup for ``element``, and log it when a later locator of its step did."""
    if fallbacks is None:
        return
    fallbacks.answer = locator
    if locator != element:
        internal_logger.info("Found the fallback locator '%s' while waiting for '%s'.", locator, element)
