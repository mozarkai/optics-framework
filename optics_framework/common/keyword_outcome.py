"""What a keyword run did: the winning locator strategy, the time each strategy spent looking and an error it logged without raising."""
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

_INTERNAL_LOGGER_NAME = "optics.internal"
_LABELS = {"TextElementStrategy": "Text", "TextDetectionStrategy": "OCR", "ImageDetectionStrategy": "Image"}
_NOT_LOOKUPS = frozenset({"ScreenshotStrategy", "PagesourceStrategy"})


@dataclass
class Outcome:
    strategy: str | None = None
    acted: bool = False
    errors: list[str] = field(default_factory=list)
    lookup_s: dict[str, float] = field(default_factory=dict)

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
    if o is None or o.acted or type(strategy).__name__ in _NOT_LOOKUPS:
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


def lookup_text(lookup_s: dict[str, float]) -> str:
    """``Text 0.412s, OCR 1.020s``: each strategy and its seconds, as many decimals as the junit rows."""
    return ", ".join(f"{strategy} {seconds:.3f}s" for strategy, seconds in lookup_s.items())


def act_failed() -> None:
    o = _outcome.get()
    if o is not None:
        o.errors.clear()


def acted(strategy: object) -> None:
    o = _outcome.get()
    if o is not None:
        o.acted = True
        o.strategy = _label(strategy)


def current() -> Outcome | None:
    """The outcome an enclosing ``capture`` collects, or None outside one."""
    return _outcome.get()


@contextmanager
def apart() -> Iterator[None]:
    """Inside, logged errors and lookups count for no keyword: for work on another thread that can outlive its step."""
    token = _outcome.set(None)
    try:
        yield
    finally:
        _outcome.reset(token)


@contextmanager
def capture() -> Iterator[Outcome]:
    """Collect the outcome of the keyword run inside this block; ``asyncio.to_thread`` carries it along.

    Inside another ``capture`` this one starts empty, and what it ends with is added to the outer outcome: the
    errors it still holds, its strategy if the outer has none, and the lookup seconds. A lookup inside clears only
    the inner errors, so the outer's earlier ones stay.
    """
    outer = _outcome.get()
    outcome = Outcome()
    token = _outcome.set(outcome)
    try:
        yield outcome
    finally:
        _outcome.reset(token)
        if outer is not None:
            outer.errors += outcome.errors
            outer.acted = outer.acted or outcome.acted
            outer.strategy = outer.strategy or outcome.strategy
            for strategy, seconds in outcome.lookup_s.items():
                outer.lookup_s[strategy] = outer.lookup_s.get(strategy, 0.0) + seconds
