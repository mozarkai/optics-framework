"""What a keyword run did: the winning locator strategy, the time each strategy spent looking and an error it logged without raising."""
import json
import logging
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from optics_framework.common.events import LOOKUP_TIMES, TIMING_TIMES

_INTERNAL_LOGGER_NAME = "optics.internal"
_LABELS = {"TextElementStrategy": "Text", "TextDetectionStrategy": "OCR", "ImageDetectionStrategy": "Image"}
_NOT_LOOKUPS = frozenset({"ScreenshotStrategy", "PagesourceStrategy"})


@dataclass
class TimingRecord:
    # Boundaries: lookup = attempt wall minus act() (capture, fallback, covered check, routing and
    # self-heal included); click = act() only; cpu = process_time over capture(), whole process, so
    # concurrent sessions count too (subprocesses excluded); ocr_reused = recognition only, and
    # ocr_overlap = that interval ∩ polling.
    lookup: float | None = None
    click: float | None = None
    cpu: float | None = None
    ocr_reused: float | None = None
    ocr_overlap: float | None = None

    @staticmethod
    def _accumulate(current: float | None, seconds: float) -> float:
        return (current or 0.0) + max(seconds, 0.0)

    @property
    def click_total(self) -> float:
        return self.click or 0.0

    def add_lookup(self, seconds: float) -> None:
        self.lookup = self._accumulate(self.lookup, seconds)

    def add_lookup_attempt(self, elapsed: float, click_before: float) -> None:
        """Add an attempt's wall time as lookup, excluding the click recorded inside it."""
        self.add_lookup(elapsed - (self.click_total - click_before))

    def record_cpu(self, seconds: float) -> None:
        self.cpu = max(seconds, 0.0)

    def add_click(self, seconds: float) -> None:
        self.click = self._accumulate(self.click, seconds)

    def add_reused_ocr(self, read_s: float, overlap_s: float) -> None:
        if read_s > 0:
            self.ocr_reused = self._accumulate(self.ocr_reused, read_s)
            self.ocr_overlap = self._accumulate(self.ocr_overlap, min(max(overlap_s, 0.0), read_s))

    def as_dict(self) -> dict[str, float]:
        fields = ("lookup", "click", "cpu", "ocr_reused", "ocr_overlap")
        if self.lookup is None and self.click is None:
            fields = ("ocr_reused", "ocr_overlap")
        return {name: value for name in fields if (value := getattr(self, name)) is not None}


@dataclass
class Outcome:
    strategy: str | None = None
    acted: bool = False
    errors: list[str] = field(default_factory=list)
    lookup_s: dict[str, float] = field(default_factory=dict)
    timing: TimingRecord = field(default_factory=TimingRecord)

    @property
    def silent(self) -> str | None:
        return self.errors[0] if self.errors else None

    def add_lookup(self, label: str, seconds: float) -> None:
        self.lookup_s[label] = self.lookup_s.get(label, 0.0) + max(seconds, 0.0)

    def event_extra(self) -> dict[str, str]:
        """Timing rows for a locate-and-act keyword; without one, only reused-OCR rows, never a lone cpu."""
        return {k: json.dumps(v) for k, v in ((LOOKUP_TIMES, self.lookup_s), (TIMING_TIMES, self.timing.as_dict())) if v}


_outcome: ContextVar[Outcome | None] = ContextVar("_outcome", default=None)
_lookup_owner: ContextVar[Outcome | None] = ContextVar("_lookup_owner", default=None)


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
        o.add_lookup(_label(strategy), seconds)


def extra_for(outcome: Outcome | None) -> dict[str, str]:
    return outcome.event_extra() if outcome is not None else {}


def reused_ocr(read_s: float, overlap_s: float) -> None:
    o = _outcome.get()
    if o is not None:
        o.timing.add_reused_ocr(read_s, overlap_s)


@contextmanager
def click_phase() -> Iterator[None]:
    started = time.monotonic()
    try:
        yield
    finally:
        o = _outcome.get()
        if o is not None:
            o.timing.add_click(time.monotonic() - started)


@contextmanager
def lookup_attempt() -> Iterator[None]:
    """Time a locate-and-act attempt, with the click phase inside it counted only as click.

    A nested attempt for the same outcome (AI self-heal re-entering the ladder) is already
    inside the outer attempt's wall time, so only the outermost attempt records lookup.
    """
    o = _outcome.get()
    outermost = o is not None and _lookup_owner.get() is not o
    click_before = o.timing.click_total if outermost else 0.0
    started = time.monotonic()
    token = _lookup_owner.set(o) if outermost else None
    try:
        yield
    finally:
        if token is not None and o is not None:
            _lookup_owner.reset(token)
            o.timing.add_lookup_attempt(time.monotonic() - started, click_before)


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
    """Collect the outcome of the keyword run inside this block; ``asyncio.to_thread`` carries it along."""
    outcome = Outcome()
    cpu_started = time.process_time()
    token = _outcome.set(outcome)
    try:
        yield outcome
    finally:
        outcome.timing.record_cpu(time.process_time() - cpu_started)
        _outcome.reset(token)
