"""What a keyword run did: the winning locator strategy, the time each strategy spent looking, the values of its elements
that passed or missed, and an error it logged without raising."""
import logging
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

_INTERNAL_LOGGER_NAME = "optics.internal"
_LABELS = {"TextElementStrategy": "Text", "TextDetectionStrategy": "OCR", "ImageDetectionStrategy": "Image"}
_NOT_LOOKUPS = frozenset({"ScreenshotStrategy", "PagesourceStrategy"})


@dataclass(frozen=True)
class Missed:
    """A value of an element that was not on the screen before a later value of it passed."""
    locator: str
    position: int
    code: str
    seconds: float


@dataclass(frozen=True)
class LocatorUse:
    """An element with more than one value, in a keyword that passed."""
    element: str | None
    locator: str
    position: int
    of: int
    missed: tuple[Missed, ...] = ()


@dataclass(frozen=True)
class Call:
    """one keyword with the values it was called with."""

    method: Callable[..., Any]
    args: list[Any]
    kwargs: dict[str, Any]
    nested: bool = False  # ran inside a loop, a condition or a module


@dataclass
class Outcome:
    strategy: str | None = None
    acted: bool = False
    errors: list[str] = field(default_factory=list)
    lookup_s: dict[str, float] = field(default_factory=dict)
    found: bool = False
    healed: bool = False
    locators: list[LocatorUse] = field(default_factory=list)
    calls: list[Call] = field(default_factory=list)
    refused: list[Any] = field(default_factory=list)  # the values of a step inside a loop or a module that never ran

    @property
    def silent(self) -> str | None:
        return self.errors[0] if self.errors else None


_outcome: ContextVar[Outcome | None] = ContextVar("_outcome", default=None)


class _ErrorSink(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        o = _outcome.get()
        if o is None or not record.name.startswith(_INTERNAL_LOGGER_NAME):
            return
        try:
            o.errors.append(record.getMessage())
        except Exception:  # noqa: BLE001 - a handler must never raise into the keyword
            self.handleError(record)


logging.getLogger(_INTERNAL_LOGGER_NAME).addHandler(_ErrorSink(logging.ERROR))


def _label(strategy: object) -> str:
    name = type(strategy).__name__
    return _LABELS.get(name, name.replace("Strategy", ""))


def looked(strategy: object, ok: bool) -> None:
    """Until the act has run, errors before a lookup do not count and the first strategy that found the element wins."""
    o = _outcome.get()
    if o is None or type(strategy).__name__ in _NOT_LOOKUPS:
        return
    o.found = o.found or ok
    if o.acted:
        return
    o.errors.clear()
    if ok and o.strategy is None:
        o.strategy = _label(strategy)


def timed(strategy: object, seconds: float) -> None:
    """Add ``seconds`` to the time the keyword spent looking with ``strategy``, whether it found the element or not."""
    o = _outcome.get()
    if o is not None:
        label = _label(strategy)
        o.lookup_s[label] = o.lookup_s.get(label, 0.0) + seconds


def called(method: Callable[..., Any], args: list[Any], kwargs: dict[str, Any], *, nested: bool = False) -> None:
    """note a keyword that is about to run, one inside a loop or a module too."""
    o = _outcome.get()
    if o is not None:
        o.calls.append(Call(method, args, kwargs, nested))


@contextmanager
def refusing(values: Iterable[Any]) -> Iterator[None]:
    """an error in here ends a nested step before its keyword runs, so ``values`` are noted: the error can name them."""
    try:
        yield
    except Exception:
        o = _outcome.get()
        if o is not None:
            o.refused.extend(values)
        raise


def act_failed() -> None:
    o = _outcome.get()
    if o is not None:
        o.errors.clear()


def acted(strategy: object) -> None:
    o = _outcome.get()
    if o is not None:
        o.acted = True
        o.strategy = _label(strategy)


def trying() -> None:
    """A new try of the keyword starts, so whether a lookup found its element counts from here."""
    o = _outcome.get()
    if o is not None:
        o.found = False
        o.healed = False


def found() -> bool:
    """Whether a lookup found its element since ``trying``, without AI self-heal stepping in."""
    o = _outcome.get()
    return o is not None and o.found and not o.healed


def clear_found(*, healed: bool = False) -> None:
    """The current try did not pass on its own locator; ``healed=True`` also ignores later lookups in the try."""
    o = _outcome.get()
    if o is not None:
        o.found = False
        o.healed = o.healed or healed


def used(use: LocatorUse) -> None:
    """Record an element of the passing keyword, for the report."""
    o = _outcome.get()
    if o is not None:
        o.locators.append(use)


@contextmanager
def aside() -> Iterator[None]:
    """Inside, lookups do not change whether the current try found its element: for a nested ladder or absence wait."""
    o = _outcome.get()
    kept = (o.found, o.healed) if o is not None else (False, False)
    try:
        yield
    finally:
        if o is not None:
            o.found, o.healed = kept


def current() -> Outcome | None:
    """The outcome an enclosing ``capture`` collects, or None outside one."""
    return _outcome.get()


@contextmanager
def apart() -> Iterator[None]:
    """Inside, logged errors and lookups count for no keyword: for background work, popup handling or AI self-heal."""
    token = _outcome.set(None)
    try:
        yield
    finally:
        _outcome.reset(token)


@contextmanager
def capture() -> Iterator[Outcome]:
    """Collect the outcome of the keyword run inside this block; ``asyncio.to_thread`` carries it along."""
    outcome = Outcome()
    token = _outcome.set(outcome)
    try:
        yield outcome
    finally:
        _outcome.reset(token)
