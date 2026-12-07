"""Fallback level 1: run a keyword over the combinations of its parameters' alternative values."""
import inspect
import math
from collections import deque
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from itertools import islice, product
from time import perf_counter
from typing import Any

from optics_framework.common import keyword_outcome, test_context
from optics_framework.common.error import Code, ElementNotFound, OpticsError, is_element_not_found
from optics_framework.common.logging_config import internal_logger

MAX_ATTEMPTS = 20
KEPT_FAILURES = 5

Combo = tuple[Any, ...]

_more_to_try: ContextVar[bool] = ContextVar("fallback_more_to_try", default=False)
_active_ladder: ContextVar["_Ladder | None"] = ContextVar("fallback_active_ladder", default=None)


def more_to_try() -> bool:
    """True while the running combination is not the ladder's last, so a keyword that would report a miss as a value raises it instead."""
    return _more_to_try.get()


def bind_alternatives(param_name: str, values: Sequence[Any] | Callable[[], Sequence[Any]]) -> None:
    """Record the resolved candidate values (or a lazy resolver) for ``param_name`` during the active attempt."""
    if _active_ladder.get() is None:
        return
    bound = dict(test_context.fallback_alternatives.get() or ())
    bound[param_name] = values if callable(values) else tuple(values)
    test_context.fallback_alternatives.set(bound)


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


def stop_advancing() -> None:
    """Prevent the active ladder from advancing after this attempt fails (used once all alternatives were inspected)."""
    ladder = _active_ladder.get()
    if ladder is not None:
        ladder.stopped = True


def advances(exc: BaseException) -> bool:
    """True when another value may succeed: the element was not found (E02xx / X0201), and no popup stopped the step."""
    return isinstance(exc, OpticsError) and is_element_not_found(exc.code)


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
    """The combinations to try, in order and at most ``MAX_ATTEMPTS``, and the failure once they run out."""

    def __init__(self, candidates: Sequence[Sequence[Any]], subject: str) -> None:
        if any(not values for values in candidates):
            raise OpticsError(Code.E0403, message=f"A parameter of {subject} has no value to try")
        self.subject = subject
        self.total = math.prod(len(values) for values in candidates)
        self.limit = min(self.total, MAX_ATTEMPTS)
        self.tried = 0
        self.stopped = False
        self.candidates = candidates
        self.outcome = keyword_outcome.current() if _active_ladder.get() is None else None
        self.element: tuple[str, str, int, int] | None = None
        self.missed: list[keyword_outcome.LocatorMiss] = []
        self.started = 0.0
        self.previous_lookups = 0
        self._failures: deque[tuple[Combo, OpticsError]] = deque(maxlen=KEPT_FAILURES)

    def track_element(self, slot: int, locator: str) -> None:
        """Only the argument bound to element can identify a missed locator."""
        if not isinstance(locator, str):
            return
        name = test_context.element_names.get({}).get(locator)
        pool = self.candidates[slot]
        if name and len(pool) > 1:
            # itertools.product advances the rightmost pool first.
            stride = math.prod(len(values) for values in self.candidates[slot + 1:])
            position = (self.tried - 1) // stride % len(pool) + 1
            self.element = (name, locator, position, len(pool))
            self.started = perf_counter()
            self.previous_lookups = self.outcome.successful_lookups

    def __iter__(self) -> Iterator[Combo]:
        for combo in islice(product(*self.candidates), MAX_ATTEMPTS):
            self.element = None
            self.tried += 1
            yield combo

    def failed(self, combo: Combo, exc: Exception) -> None:
        """Record an element-not-found failure; re-raise any other, which no other value can fix."""
        if self.stopped or not advances(exc):
            raise exc
        internal_logger.debug("Keyword fallback: tried %s, error: %s", combo, exc)
        self._failures.append((combo, exc))
        if self.element and exc.code in (Code.E0201, Code.E0204, Code.X0201):
            _, locator, position, count = self.element
            # When several arguments vary, only a failure identifying this locator is evidence against it.
            if count == self.total or (isinstance(exc, ElementNotFound) and locator in exc.locators):
                self.missed.append(keyword_outcome.LocatorMiss(locator, position, exc.code.value, perf_counter() - self.started))

    def passed(self) -> None:
        # Optional actions can return normally after the last locator also misses.
        if self.outcome and self.element and self.missed and self.outcome.successful_lookups > self.previous_lookups:
            name, locator, position, count = self.element
            earlier = [miss for miss in self.missed if miss.position < position]
            if earlier:
                self.outcome.fallback = keyword_outcome.LocatorFallback(name, locator, position, count, earlier)

    def exhausted(self) -> FallbackExhausted:
        varying = [i for i, values in enumerate(self.candidates) if len(values) > 1]
        return FallbackExhausted(self.subject, list(self._failures), self.tried, self.total, varying)


@contextmanager
def _step_context(ladder: _Ladder) -> Iterator[None]:
    more_token = _more_to_try.set(ladder.tried < ladder.limit)
    ladder_token = _active_ladder.set(ladder)
    candidates_token = test_context.fallback_candidates.set(tuple(ladder.candidates))
    bound_token = test_context.fallback_alternatives.set(None)
    observer = test_context.locator_observer.set(ladder.track_element if ladder.outcome else None)
    try:
        yield
    finally:
        test_context.locator_observer.reset(observer)
        test_context.fallback_alternatives.reset(bound_token)
        test_context.fallback_candidates.reset(candidates_token)
        _active_ladder.reset(ladder_token)
        _more_to_try.reset(more_token)


def run[R](candidates: Sequence[Sequence[Any]], call: Callable[[Combo], R], subject: str) -> R:
    """``call`` on each combination until one succeeds; a non-element error is raised as is."""
    ladder = _Ladder(candidates, subject)
    for combo in ladder:
        with _step_context(ladder):
            try:
                result = call(combo)
            except Exception as exc:
                ladder.failed(combo, exc)
            else:
                ladder.passed()
                return result
    raise ladder.exhausted()


async def run_async[R](candidates: Sequence[Sequence[Any]], call: Callable[[Combo], Awaitable[R]], subject: str) -> R:
    """``run`` for a coroutine ``call``."""
    ladder = _Ladder(candidates, subject)
    for combo in ladder:
        with _step_context(ladder):
            try:
                result = await call(combo)
            except Exception as exc:
                ladder.failed(combo, exc)
            else:
                ladder.passed()
                return result
    raise ladder.exhausted()
