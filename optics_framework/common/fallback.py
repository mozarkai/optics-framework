"""Fallback level 1: run a keyword over the combinations of its parameters' alternative values."""
import inspect
import math
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from itertools import islice, product
from typing import Any

from optics_framework.common import keyword_outcome, poll_wait, test_context, utils
from optics_framework.common.error import Code, ElementNotFound, OpticsError, is_element_not_found
from optics_framework.common.logging_config import internal_logger

MAX_ATTEMPTS = 20
KEPT_FAILURES = 5
# An invalid locator (E0205) or a source that cannot do this (E0202) is not a value that broke.
_MISSES = frozenset({Code.E0201.value, Code.E0204.value})
_NOT_MISSES = frozenset({Code.E0202.value, Code.E0205.value})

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


def one_look(element: Any) -> AbstractContextManager[None]:
    """Inside, the lookup of the running try's own ``element`` looks once when an earlier try of the step watched it
    through a whole wait and never saw it. Only the try's first such lookup does: a later one (after a popup was
    dismissed, or a dropdown's option with the same value) waits as before."""
    ladder = _active_ladder.get()
    if ladder is None:
        return nullcontext()
    attempt = ladder.attempt
    if attempt.whole or attempt.looked_once or not attempt.owns(element) or element not in ladder._unseen:
        return nullcontext()
    attempt.looked_once = True
    return poll_wait.looking_once()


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


@dataclass(frozen=True)
class _Miss:
    """A try that missed, kept until the ladder knows which value passed."""
    combo: Combo
    code: str
    seconds: float
    locators: tuple[str, ...] | None
    # Each value as the step looked for it, when ``step_arguments`` bound the try; else None.
    looked: tuple[Any, ...] | None


class _Ladder:
    """The combinations to try, in order and at most ``MAX_ATTEMPTS``, and the failure once they run out. When a try
    whose wait ended because a later value was on the screen failed, and every try after it did too, the ladder tries
    them all again with their whole waits, as it did before: a value that only appears late still gets its wait. A try
    whose act sent input is not tried again, so no input is repeated. A later value watched for a whole wait without
    showing gets one look on its own try."""

    def __init__(self, candidates: Sequence[Sequence[Any]], subject: str) -> None:
        if any(not values for values in candidates):
            raise OpticsError(Code.E0403, message=f"A parameter of {subject} has no value to try")
        self.subject = subject
        self.total = math.prod(len(values) for values in candidates)
        self.limit = min(self.total, MAX_ATTEMPTS)
        self.tried = 0
        self.stopped = False
        self.candidates = candidates
        self.attempt = poll_wait.Try()
        self._unseen: list[Any] = []
        self._again: list[Combo] = []
        self._left = 0
        self._failures: deque[tuple[Combo, OpticsError]] = deque(maxlen=KEPT_FAILURES)
        self._misses: list[_Miss] = []
        self._started = 0.0
        # Read now: a nested step (Run Loop, Condition) names its own elements while this one runs.
        self._names = test_context.element_names.get({})

    def __iter__(self) -> Iterator[Combo]:
        for combo in combinations(self.candidates):
            self.tried += 1
            self.attempt = poll_wait.Try()
            self._started = time.monotonic()
            yield combo
        again, self._again = self._again, []
        for place, combo in enumerate(again):
            self._left = len(again) - place - 1
            self.attempt = poll_wait.Try(whole=True)
            self._started = time.monotonic()
            yield combo

    def has_more(self) -> bool:
        """Whether a try follows the running one."""
        return self._left > 0 if self.attempt.whole else self.tried < self.limit or bool(self._again)

    def failed(self, combo: Combo, exc: Exception) -> None:
        """Record an element-not-found failure; re-raise any other, which no other value can fix."""
        if self.stopped or not advances(exc):
            raise exc
        self._note_miss(combo, exc)
        if not self.attempt.cut and not self.attempt.whole:
            self._unseen.extend(self.attempt.unseen)
        if (self.attempt.cut or self._again) and not self.attempt.sent:
            internal_logger.debug("Keyword fallback: %s failed after a wait was cut short; it is tried again at the end", combo)
            self._again.append(combo)
            return
        internal_logger.debug("Keyword fallback: tried %s, error: %s", combo, exc)
        self._failures.append((combo, exc))

    def _note_miss(self, combo: Combo, exc: OpticsError) -> None:
        """Keep the try's seconds when its value was not on the screen, for the report if a later value passes."""
        code = getattr(exc.code, "value", exc.code)
        # A plain ElementNotFound names the value that was missing, even when the try found another element (a drag's
        # target); any other miss counts only when the try found nothing, which an element found but covered was not.
        plain = isinstance(exc, ElementNotFound) and exc.specific is None
        # An ElementNotFound can carry its cause's E0202 or E0205 (``_not_located``), which is not a miss either.
        specific = getattr(exc, "specific", None)
        refused = specific is not None and getattr(specific.code, "value", specific.code) in _NOT_MISSES
        if code in _MISSES and not refused and (plain or not keyword_outcome.found()):
            looked = test_context.fallback_looked_for.get()
            self._misses.append(_Miss(
                combo, code, time.monotonic() - self._started, getattr(exc, "locators", None),
                tuple(looked) if looked and len(looked) == len(combo) else None,
            ))

    def passed(self, combo: Combo) -> None:
        """Record, for each element with more than one value, the value that passed and the values that missed before it.

        Only a value a lookup found counts as passed: Validate Screen, Detect And Press and an assertion with
        ``fail=false`` end without raising when their last value is missing too, in whole or, under ``rule=all``, in
        part (``keyword_outcome.clear_found``)."""
        if not keyword_outcome.found():
            return
        varying = [position for position, values in enumerate(self.candidates) if len(values) > 1]
        for position in varying:
            keyword_outcome.used(self._use(combo[position], position))

    def _use(self, value: Any, position: int) -> keyword_outcome.LocatorUse:
        """A miss counts for a value listed before ``value``, unless the error names only the step's other elements. A later
        one misses before it only when ``value`` passes on the ladder's second pass, with its whole wait."""
        values = list(self.candidates[position])
        place = values.index(value)
        seconds: dict[int, float] = {}
        codes: dict[int, str] = {}
        for miss in self._misses:
            other = values.index(miss.combo[position])
            if other < place and not self._elsewhere(miss, position):
                seconds[other] = seconds.get(other, 0.0) + miss.seconds
                codes[other] = miss.code
        locator = self._locator(value)
        return keyword_outcome.LocatorUse(
            element=self._names.get(locator),
            locator=locator,
            position=place + 1,
            of=len(values),
            missed=tuple(
                keyword_outcome.Missed(self._locator(values[other]), other + 1, codes[other], round(spent, 3))
                for other, spent in seconds.items()
            ),
        )

    def _elsewhere(self, miss: _Miss, position: int) -> bool:
        """Whether the error names only locators of the step's other params, such as a drag's target.

        Not "does not name this value": a value with an inline ``${var}`` is looked for, and named, filled in, so
        each value counts as the step looked for it (``_Miss.looked``), else as written, with an inline ``${var}``
        matching any text (``_owners``)."""
        if not miss.locators:
            return False
        looked = [self._locator(value) for value in miss.looked or miss.combo]
        shapes = [self._shape(value) for value in miss.combo]
        return all((owners := _owners(looked, shapes, locator)) and position not in owners for locator in miss.locators)

    def _shape(self, value: Any) -> tuple[str, ...]:
        """The text around each inline ``${var}`` of ``value``, which is filled in only when the step runs."""
        text = self._locator(value)
        parts, pos = [], 0
        for ref in utils.var_refs(text):
            if not ref.escaped:
                parts.append(text[pos:ref.start])
                pos = ref.end
        return (*parts, text[pos:])

    def _locator(self, value: Any) -> str:
        """The locator a value holds: ``key=${name}`` steps pass ``key=<locator>``."""
        text = str(value)
        key, _, rest = text.partition("=")
        return rest if text not in self._names and rest in self._names and key.isidentifier() else text

    def exhausted(self) -> FallbackExhausted:
        varying = [i for i, values in enumerate(self.candidates) if len(values) > 1]
        return FallbackExhausted(self.subject, list(self._failures), self.tried, self.total, varying)


def _owners(looked: list[str], shapes: list[tuple[str, ...]], locator: str) -> set[int]:
    """The params whose value can be ``locator``: each that looked for exactly it, else each whose ``${var}`` fits it."""
    exact = {position for position, value in enumerate(looked) if value == locator}
    return exact or {position for position, shape in enumerate(shapes) if _fits(shape, locator)}


def _fits(shape: tuple[str, ...], locator: str) -> bool:
    """Whether ``locator`` is ``shape``'s parts with any text between them: each part found after the last, so the time
    grows with the locator's length, however many ``${var}`` the value holds."""
    if len(shape) == 1:
        return locator == shape[0]
    first, last = shape[0], shape[-1]
    end = len(locator) - len(last)
    if end < len(first) or not locator.startswith(first) or not locator.endswith(last):
        return False
    pos = len(first)
    for part in shape[1:-1]:
        found = locator.find(part, pos, end)
        if found < 0:
            return False
        pos = found + len(part)
    return True


@contextmanager
def _step_context(ladder: _Ladder, element_pool: Sequence[Any] = ()) -> Iterator[None]:
    more_token = _more_to_try.set(ladder.has_more())
    retry_token = _retrying.set(_retrying.get() or ladder.tried > 1)
    ladder_token = _active_ladder.set(ladder)
    candidates_token = test_context.fallback_candidates.set(tuple(ladder.candidates))
    initial = {"element": tuple(element_pool)} if len(element_pool) > 1 else None
    bound_token = test_context.fallback_alternatives.set(initial)
    looked_token = test_context.fallback_looked_for.set([])
    try:
        # A popup module or a Run Loop step runs its own ladder inside this try and must not reset what it found.
        with poll_wait.trying(ladder.attempt), keyword_outcome.aside():
            keyword_outcome.trying()
            yield
    finally:
        test_context.fallback_looked_for.reset(looked_token)
        test_context.fallback_alternatives.reset(bound_token)
        test_context.fallback_candidates.reset(candidates_token)
        _active_ladder.reset(ladder_token)
        _retrying.reset(retry_token)
        _more_to_try.reset(more_token)


def run[R](
    candidates: Sequence[Sequence[Any]], call: Callable[[Combo], R], subject: str, *, element_pool: Sequence[Any] = (),
) -> R:
    """``call`` on each combination until one succeeds; a non-element error is raised as is."""
    ladder = _Ladder(candidates, subject)
    for combo in ladder:
        with _step_context(ladder, element_pool):
            try:
                result = call(combo)
            except Exception as exc:
                ladder.failed(combo, exc)
            else:
                ladder.passed(combo)
                return result
    raise ladder.exhausted()


async def run_async[R](
    candidates: Sequence[Sequence[Any]],
    call: Callable[[Combo], Awaitable[R]],
    subject: str,
    *,
    element_pool: Sequence[Any] = (),
) -> R:
    """``run`` for a coroutine ``call``."""
    ladder = _Ladder(candidates, subject)
    for combo in ladder:
        with _step_context(ladder, element_pool):
            try:
                result = await call(combo)
            except Exception as exc:
                ladder.failed(combo, exc)
            else:
                ladder.passed(combo)
                return result
    raise ladder.exhausted()
