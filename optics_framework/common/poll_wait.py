"""The pause between a web lookup's polls, and between an assertion's rounds. A step can install a waiter that spends
the pause on something useful (reading the screen) and ends the lookup early once that found the element, a check that
ends it early once another of the step's values is on the screen, and a check that an assertion runs after each round
that found nothing."""
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar

# Called with the seconds to pause and the seconds left before the deadline; returns True when the lookup should give
# up because the element was found elsewhere.
Waiter = Callable[[float, float], bool]

_waiter: ContextVar[Waiter | None] = ContextVar("poll_waiter", default=None)
_round_check: ContextVar[Callable[[], None] | None] = ContextVar("assert_round_check", default=None)
_elsewhere: ContextVar[Callable[[], bool] | None] = ContextVar("poll_elsewhere", default=None)
_try: ContextVar["Try | None"] = ContextVar("poll_try", default=None)
_once: ContextVar[bool] = ContextVar("poll_once", default=False)


class Try:
    """One try of a step: its own element, whether a wait may end on another value, whether one did, whether an
    act that failed sent input, the later values it watched through a whole wait and never saw, and whether a lookup of
    its own element already looked once for that."""

    def __init__(self, whole: bool = False):
        self.whole, self.cut, self.sent, self.looked_once = whole, False, False, False
        self.unseen: tuple[object, ...] = ()
        self._watching: tuple[object, ...] = ()
        self._checked = self._blind = self._misread = False
        self._element: object = None

    def owns(self, element: object) -> bool:
        """Whether ``element`` is the try's own: the first one asked about. A keyword that looks up another value too
        (a dropdown's option) asks about it after its element."""
        if self._element is None:
            self._element = element
        return self._element == element


@contextmanager
def _holding[T](var: ContextVar[T], value: T) -> Iterator[None]:
    token = var.set(value)
    try:
        yield
    finally:
        var.reset(token)


def during(waiter: Waiter) -> AbstractContextManager[None]:
    """Inside, the web lookups of this context pause through ``waiter``."""
    return _holding(_waiter, waiter)


def trying(attempt: Try) -> AbstractContextManager[None]:
    """Inside, the lookups of one try of a step, which ``attempt`` records."""
    return _holding(_try, attempt)


def ending_when(seen_elsewhere: Callable[[], bool], values: tuple[object, ...] = ()) -> AbstractContextManager[None]:
    """Inside, a web lookup stops waiting once ``seen_elsewhere`` holds after a look that missed: a value the step tries
    later is on the screen, so this one is likely stale. A try that waits its whole timeout ignores it. ``values`` are
    the later values the check covers; a wait that runs out with every check clean notes them as unseen."""
    attempt = _try.get()
    if attempt is not None and attempt.whole:
        return _holding(_elsewhere, None)
    if attempt is not None:
        attempt._watching, attempt._checked = values, False
    return _holding(_elsewhere, seen_elsewhere)


def read_failed() -> None:
    """A read of the screen in the running try failed (a check of the later values that raised, an element gone stale),
    so no wait of the try says what was there: it notes nothing, and a lookup of it that was to look once waits."""
    attempt = _try.get()
    if attempt is not None:
        attempt._blind = attempt._misread = True
        attempt.unseen = ()


def _read_failed() -> bool:
    attempt = _try.get()
    return attempt is not None and attempt._misread


def looking_once() -> AbstractContextManager[None]:
    """Inside, a web lookup gives up after its first look that missed."""
    return _holding(_once, True)


def _seen_elsewhere(cuts: bool = True) -> bool:
    check = _elsewhere.get()
    if check is None:
        return False
    with _holding(_elsewhere, None):
        seen = check()
    attempt = _try.get()
    if attempt is not None:
        attempt.cut = attempt.cut or (seen and cuts)
        attempt._checked = True
    return seen


def checking_rounds(check: Callable[[], None]) -> AbstractContextManager[None]:
    """Inside, each assertion round that finds nothing and has time left calls ``check``, which may raise to end the wait."""
    return _holding(_round_check, check)


def round_missed() -> None:
    check = _round_check.get()
    if check is not None:
        check()


def _give_up(interval: float, deadline: float) -> bool:
    """After a poll that missed: True once ``deadline`` (``time.monotonic``) has passed, another value of the step is
    on the screen, or the waiter found the element; otherwise pause and return False. Without a waiter the pause is
    ``interval``, as before; a waiter's pause stops at the deadline."""
    left = deadline - time.monotonic()
    if left <= 0:
        attempt = _try.get()
        if attempt is not None and attempt._watching and _elsewhere.get() is not None:
            # One last check, so the later values were checked after every look of the whole wait; it does not cut the
            # wait. A wait that ends without that evidence (no check ran, or one failed) drops the notes.
            if attempt._checked and not attempt._blind and not _seen_elsewhere(cuts=False) and not attempt._blind:
                attempt.unseen += attempt._watching
            else:
                attempt._blind, attempt.unseen = True, ()
        return True
    if _seen_elsewhere():
        return True
    waiter = _waiter.get()
    if waiter is None:
        time.sleep(interval)
        return False
    return waiter(min(interval, left), left)


class Looks:
    """The pauses of one web lookup. When a screen read or another value ends the wait early, the page gets one more
    look, so this element still wins when it appeared meanwhile."""

    def __init__(self, interval: float, deadline: float):
        self._interval, self._deadline, self._last, self._once = interval, deadline, False, _once.get()

    def over(self) -> bool:
        """After a look that missed: True when the lookup should return nothing."""
        if self._last or (self._once and not _read_failed()):
            return True
        if not _give_up(self._interval, self._deadline):
            return False
        if time.monotonic() >= self._deadline:
            return True
        self._last = True
        return False
