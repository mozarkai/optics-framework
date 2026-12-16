"""Fallback level 1: run a keyword over the combinations of its parameters' alternative values."""
import inspect
import math
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from itertools import islice, product
from typing import Any

from optics_framework.common import poll_wait, test_context
from optics_framework.common.error import Code, ElementNotFound, OpticsError, is_element_not_found
from optics_framework.common.logging_config import internal_logger

MAX_ATTEMPTS = 20
KEPT_FAILURES = 5

Combo = tuple[Any, ...]

_more_to_try: ContextVar[bool] = ContextVar("fallback_more_to_try", default=False)
_active_ladder: ContextVar["_Ladder | None"] = ContextVar("fallback_active_ladder", default=None)
_retrying: ContextVar[bool] = ContextVar("fallback_retrying", default=False)


def combinations(candidates: Sequence[Sequence[Any]]) -> Iterator[Combo]:
    """The combinations a run tries, in order and at most ``MAX_ATTEMPTS``."""
    return islice(product(*candidates), MAX_ATTEMPTS)


def more_to_try() -> bool:
    """True while the running combination is not the ladder's last, so a keyword that would report a miss as a value raises it instead."""
    return _more_to_try.get()


def retrying() -> bool:
    """True while a step runs again on another value, in this ladder or in one around it."""
    return _retrying.get()


def alternatives(value: Any, param_name: str = "element") -> tuple[Any, ...]:
    """Candidate values bound to ``param_name`` for the active step, or ``(value,)`` when unbound."""
    bound = test_context.fallback_alternatives.get()
    if not bound or param_name not in bound:
        return (value,)
    entry = bound[param_name]
    if callable(entry):
        resolved = tuple(entry())
        test_context.fallback_alternatives.set({**bound, param_name: resolved})
        return resolved
    return entry


def later_values(element: Any) -> tuple[Any, ...]:
    """The values the running try's own ``element`` is followed by in its fallback list, for a lookup that may stop
    waiting once one of them is on the screen; none for a try that waits its whole timeout or for another value."""
    ladder = _active_ladder.get()
    if ladder is None or ladder.attempt.whole or not ladder.attempt.owns(element):
        return ()
    try:
        values = alternatives(element)
    except OpticsError:  # an undefined ${name} in a later value fails on that value's own try
        return ()
    return tuple(values[values.index(element) + 1:]) if element in values else ()


def input_sent() -> None:
    """Note that an act of the running try failed after it sent input, so the ladder never runs that try again."""
    ladder = _active_ladder.get()
    if ladder is not None:
        ladder.attempt.sent = True


def stop_advancing() -> None:
    """Prevent the active ladder from advancing after this attempt fails (used once all alternatives were inspected)."""
    ladder = _active_ladder.get()
    if ladder is not None:
        ladder.stopped = True


def advances(exc: BaseException) -> bool:
    """True when another value may succeed: the element was not found (E02xx / X0201), and no popup stopped the step."""
    return isinstance(exc, OpticsError) and is_element_not_found(exc.code)


def normalize_values(name: str, val: Any) -> list[str]:
    """Validate a ``str | list[str]`` fallback value and return its ordered candidate strings."""
    if val is None:
        return []
    if isinstance(val, list):
        if not val:
            raise ValueError(f"Empty list not allowed for parameter '{name}'")
        if not all(isinstance(x, str) for x in val):
            raise TypeError(f"Parameter '{name}' must be List[str], got mixed types")
        return val
    if isinstance(val, str):
        return [val]
    raise TypeError(f"Parameter '{name}' must be str or List[str], got {type(val)}")


def check_arity(method: Callable[..., Any], count: int, keyword: str) -> None:
    """Refuse ``count`` positional values ``method`` cannot take, before any of them is tried."""
    signature = inspect.signature(method)
    params = [p for p in signature.parameters.values() if p.name != "self"]
    try:
        signature.replace(parameters=params).bind(*range(count))
    except TypeError as exc:
        raise OpticsError(Code.E0403, message=f"'{keyword}' cannot take {count} positional params: {exc}") from exc


class FallbackExhausted(OpticsError):
    """Every tried combination failed to find its element; carries the last failure's code."""

    show_cause = False

    def __init__(
        self, subject: str, failures: Sequence[tuple[Combo, OpticsError]], tried: int, total: int, varying: Sequence[int] = ()
    ) -> None:
        self.last = failures[-1][1]
        self.tried, self.total = tried, total
        self.varying = tuple(varying)
        super().__init__(self.last.code, message=self._describe(subject, failures), cause=self.last)

    @property
    def limit_note(self) -> str:
        return f" (tried {self.tried} of {self.total} combinations)" if self.total > self.tried else ""

    def _describe(self, subject: str, failures: Sequence[tuple[Combo, OpticsError]]) -> str:
        if self.tried == 1:
            return self.last.summary
        errors = [error for _, error in failures]
        merged = ElementNotFound.merge(errors) if self.tried == len(failures) else None
        if merged:
            return merged + self.limit_note
        omitted = self.tried - len(failures)
        lines = [f"{_values(combo, self.varying)}: {error.summary}" for combo, error in failures]
        if omitted:
            lines.insert(0, f"({omitted} earlier tries not shown)")
        return f"All {self.tried} tries of {subject} failed{self.limit_note}:\n" + "\n".join(lines)


def _values(combo: Combo, varying: Sequence[int]) -> str:
    shown = [combo[i] for i in varying] or list(combo)
    return ", ".join(f"'{value}'" for value in shown)


class _Ladder:
    """The combinations to try, in order and at most ``MAX_ATTEMPTS``, and the failure once they run out. When a try
    whose wait ended because a later value was on the screen failed, and every try after it did too, the ladder tries
    them all again with their whole waits, as it did before: a value that only appears late still gets its wait. A try
    whose act sent input is not tried again, so no input is repeated."""

    def __init__(self, candidates: Sequence[Sequence[Any]], subject: str, deadline: float | None = None) -> None:
        if any(not values for values in candidates):
            raise OpticsError(Code.E0403, message=f"A parameter of {subject} has no value to try")
        self.subject = subject
        self.deadline = deadline
        self.total = math.prod(len(values) for values in candidates)
        self.limit = min(self.total, MAX_ATTEMPTS)
        self.tried = 0
        self.stopped = False
        self.candidates = candidates
        self.attempt = poll_wait.Try()
        self._again: list[Combo] = []
        self._left = 0
        self._failures: deque[tuple[Combo, OpticsError]] = deque(maxlen=KEPT_FAILURES)

    def __iter__(self) -> Iterator[Combo]:
        yielded = False
        for combo in combinations(self.candidates):
            if yielded and self._past_deadline():
                return
            yielded = True
            self.tried += 1
            self.attempt = poll_wait.Try()
            yield combo
        again, self._again = self._again, []
        for place, combo in enumerate(again):
            if self._past_deadline():
                return
            self._left = len(again) - place - 1
            self.attempt = poll_wait.Try(whole=True)
            yield combo

    def _past_deadline(self) -> bool:
        """Whether the shared step budget is spent; the first combination always runs."""
        return self.deadline is not None and time.monotonic() >= self.deadline

    def has_more(self) -> bool:
        """Whether a try follows the running one."""
        return self._left > 0 if self.attempt.whole else self.tried < self.limit or bool(self._again)

    def failed(self, combo: Combo, exc: Exception) -> None:
        """Record an element-not-found failure; re-raise any other, which no other value can fix."""
        if self.stopped or not advances(exc):
            raise exc
        internal_logger.debug("Keyword fallback: tried %s, error: %s", combo, exc)
        # Recorded even when deferred: if the deadline then cancels the whole re-try, exhaustion
        # still reports this failure instead of an empty list.
        self._failures.append((combo, exc))
        if (self.attempt.cut or self._again) and not self.attempt.sent:
            internal_logger.debug("Keyword fallback: %s failed after a wait was cut short; it is tried again at the end", combo)
            self._again.append(combo)

    def exhausted(self) -> FallbackExhausted:
        varying = [i for i, values in enumerate(self.candidates) if len(values) > 1]
        return FallbackExhausted(self.subject, list(self._failures), self.tried, self.total, varying)


@contextmanager
def _step_context(ladder: _Ladder, element_pool: Sequence[Any] = ()) -> Iterator[None]:
    more_token = _more_to_try.set(ladder.has_more())
    retry_token = _retrying.set(_retrying.get() or ladder.tried > 1)
    ladder_token = _active_ladder.set(ladder)
    candidates_token = test_context.fallback_candidates.set(tuple(ladder.candidates))
    initial = {"element": tuple(element_pool)} if len(element_pool) > 1 else None
    bound_token = test_context.fallback_alternatives.set(initial)
    try:
        with poll_wait.trying(ladder.attempt), poll_wait.within_deadline(ladder.deadline):
            yield
    finally:
        test_context.fallback_alternatives.reset(bound_token)
        test_context.fallback_candidates.reset(candidates_token)
        _active_ladder.reset(ladder_token)
        _retrying.reset(retry_token)
        _more_to_try.reset(more_token)


def run[R](
    candidates: Sequence[Sequence[Any]], call: Callable[[Combo], R], subject: str, *, element_pool: Sequence[Any] = (),
    budget_s: float | None = None,
) -> R:
    """``call`` on each combination until one succeeds; a non-element error is raised as is.

    ``budget_s`` bounds the whole step: combinations stop starting once it is spent (the first
    always runs), and polls inside a combination stop at the same deadline.
    """
    ladder = _Ladder(candidates, subject, deadline=time.monotonic() + budget_s if budget_s else None)
    for combo in ladder:
        with _step_context(ladder, element_pool):
            try:
                return call(combo)
            except Exception as exc:
                ladder.failed(combo, exc)
    raise ladder.exhausted()


async def run_async[R](
    candidates: Sequence[Sequence[Any]],
    call: Callable[[Combo], Awaitable[R]],
    subject: str,
    *,
    element_pool: Sequence[Any] = (),
    budget_s: float | None = None,
) -> R:
    """``run`` for a coroutine ``call``."""
    ladder = _Ladder(candidates, subject, deadline=time.monotonic() + budget_s if budget_s else None)
    for combo in ladder:
        with _step_context(ladder, element_pool):
            try:
                return await call(combo)
            except Exception as exc:
                ladder.failed(combo, exc)
    raise ladder.exhausted()
