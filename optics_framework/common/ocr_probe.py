"""OCR during a web lookup's idle polls.

A text that only OCR can see makes the web lookup wait out its element timeout before OCR even starts. The probe spends
that wait on reading the screen: after a head start it captures a frame (on the caller's thread, like every driver
call), recognises it on one worker thread, and keeps a hit only when a fresh frame still shows the same pixels in the
hit's box. Movement elsewhere on the page (a spinner, a caret) does not matter.
"""
import time
from concurrent import futures
from contextvars import copy_context
from collections.abc import Callable
from typing import Any, NamedTuple

import numpy as np

from optics_framework.common import keyword_outcome
from optics_framework.common.logging_config import internal_logger

# A web lookup that answers within this long costs no OCR at all.
HEAD_START_S = 1.0
# Speculative reads per lookup, at least READ_GAP_S apart, so a text that never shows costs a bounded amount of CPU.
MAX_READS = 3
READ_GAP_S = 1.0
# When the lookup ends with a read still running, how long to wait for it before the ladder's own OCR reads again.
FINISH_WAIT_S = 5.0
# How far the hit's box may change (mean absolute difference, 0-255) and still be the same text.
BOX_MARGIN_PX = 4
BOX_TOLERANCE = 12.0

Box = tuple[tuple[int, int], tuple[int, int]]

# One worker for every probe of the process: an OCR engine keeps state per thread (memory, sessions), so a thread per
# step would pile that up, and speculative reads of several sessions take turns instead of competing for the CPU.
_worker = futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="optics-ocr")


class RecognitionInterval(NamedTuple):
    """When ``recognise`` ran: capture, worker queue and region check excluded."""
    started_at: float
    finished_at: float

    @property
    def duration(self) -> float:
        return max(self.finished_at - self.started_at, 0.0)

    def overlap_between(self, started_at: float, finished_at: float) -> float:
        """Seconds of the interval that fell inside ``[started_at, finished_at]``."""
        return max(min(self.finished_at, finished_at) - max(self.started_at, started_at), 0.0)


class ScreenHit(NamedTuple):
    """Where OCR found the text, in the pixels of ``frame``."""
    frame: Any
    point: tuple[int, int]
    box: Box
    drawn: bool = True  # False when the engine gave no box and ``box`` is a square around ``point``
    recognition: RecognitionInterval | None = None
    overlap_s: float = 0.0

    @property
    def recognition_s(self) -> float:
        return self.recognition.duration if self.recognition else 0.0

    def with_recognition(self, started_at: float, finished_at: float) -> "ScreenHit":
        return self._replace(recognition=RecognitionInterval(started_at, finished_at))

    def with_overlap(self, started_at: float, finished_at: float) -> "ScreenHit":
        overlap = self.recognition.overlap_between(started_at, finished_at) if self.recognition else 0.0
        return self._replace(overlap_s=overlap)

    def record_reused_timing(self, strategy: object) -> None:
        """Count this hit's recognition as the strategy's lookup time and as the reused-OCR phase."""
        keyword_outcome.timed(strategy, self.recognition_s)
        keyword_outcome.reused_ocr(self.recognition_s, self.overlap_s)


def region_unchanged(old: Any, new: Any, box: Box) -> bool:
    """Whether ``box`` (plus a margin, clamped to the frame) shows the same in ``old`` and ``new``."""
    if new is None or old.shape != new.shape:
        return False
    height, width = old.shape[:2]
    (left, top), (right, bottom) = box
    left, top = max(int(left) - BOX_MARGIN_PX, 0), max(int(top) - BOX_MARGIN_PX, 0)
    right, bottom = min(int(right) + BOX_MARGIN_PX, width), min(int(bottom) + BOX_MARGIN_PX, height)
    if right <= left or bottom <= top:
        return False
    before = old[top:bottom, left:right].astype(np.int16)
    after = new[top:bottom, left:right].astype(np.int16)
    return float(np.abs(before - after).mean()) <= BOX_TOLERANCE


class OcrProbe:
    """A ``poll_wait`` waiter: reads the screen in the background and ends the lookup once a checked hit is in."""

    def __init__(self, capture: Callable[[], Any], recognise: Callable[[Any], ScreenHit | None]):
        self._capture, self._recognise = capture, recognise
        self._next_read_at = time.monotonic() + HEAD_START_S
        self._reads = 0
        self._pending: futures.Future | None = None
        self._started_at = 0.0
        self._last_read_s = 0.0
        self.hit: ScreenHit | None = None

    def wait(self, pause: float, left: float) -> bool:
        if self.hit is not None:
            return True
        if (self._pending is None and self._reads < MAX_READS and time.monotonic() >= self._next_read_at
                and left > self._last_read_s):  # a read that cannot finish before the deadline is not started
            self._start_read()
        if self._pending is None:
            time.sleep(pause)
            return False
        done, _ = futures.wait([self._pending], timeout=pause)
        return bool(done) and self._take_result()

    def record_poll_overlap(self, poll_started_at: float, poll_finished_at: float) -> None:
        """Annotate a reused hit with recognition time that overlapped polling, avoiding double-counting."""
        if self.hit is not None:
            self.hit = self.hit.with_overlap(poll_started_at, poll_finished_at)

    def finish(self) -> None:
        """The lookup ended without its element: a read still running is waited for (up to FINISH_WAIT_S) and kept if
        its box still holds, so the ladder's OCR does not read the same screen again beside it."""
        if self.hit is None and self._pending is not None:
            done, _ = futures.wait([self._pending], timeout=FINISH_WAIT_S)
            if done:
                self._take_result()
        self.close()

    def close(self) -> None:
        """A read not started yet is cancelled; one already running finishes on its own and is dropped."""
        if self._pending is not None:
            self._pending.cancel()
            self._pending = None

    def _take_result(self) -> bool:
        found, self._pending = self._outcome(self._pending), None
        self._last_read_s = time.monotonic() - self._started_at
        if found is not None and region_unchanged(found.frame, self._frame(), found.box):
            self.hit = found
            return True
        return False

    def _start_read(self) -> None:
        self._reads += 1
        self._started_at = time.monotonic()
        self._next_read_at = self._started_at + READ_GAP_S
        frame = self._frame()
        if frame is not None:
            self._pending = _worker.submit(copy_context().run, _read_apart, self._recognise, frame)

    def _frame(self) -> Any:
        """A new capture, or None when it failed. A failed screenshot must not end the web lookup it rides along, not
        even one that looks like a dead session (Playwright says so of a popup tab that closed mid-screenshot, which
        the lookup itself follows): a session that really ended fails the lookup's own next poll."""
        try:
            return self._capture()
        except Exception as e:  # noqa: BLE001
            internal_logger.debug(f"Capture for a speculative OCR read failed: {e}")
            return None

    @staticmethod
    def _outcome(future: futures.Future) -> ScreenHit | None:
        try:
            return future.result()
        except Exception as e:  # noqa: BLE001 - a read that fails is a miss; the ladder's own OCR still runs
            internal_logger.debug(f"Speculative OCR read failed: {e}")
            return None


def _read_apart(recognise: Callable[[Any], ScreenHit | None], frame: Any) -> ScreenHit | None:
    """The read on the worker. It can outlive its step, so what it logs belongs to no keyword's outcome."""
    with keyword_outcome.apart():
        started_at = time.monotonic()
        found = recognise(frame)
        if found is None:
            return None
        return found.with_recognition(started_at, time.monotonic())
