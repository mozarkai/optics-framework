"""OCR during a web lookup's idle polls.

A text that only OCR can see makes the web lookup wait out its element timeout before OCR even starts. The probe spends
that wait on reading the screen: from the lookup's first missed poll it captures a frame (on the caller's thread, like
every driver call) and recognises it on one worker thread. A hit ends the lookup only once the head start is over, and
only when a fresh frame then still shows the same pixels in the hit's box. Movement elsewhere on the page (a spinner, a
caret) does not matter.
"""
import time
from concurrent import futures
from contextvars import copy_context
from collections.abc import Callable
from typing import Any, NamedTuple

import numpy as np

from optics_framework.common import keyword_outcome
from optics_framework.common.logging_config import internal_logger

# How long the page's own element has before an OCR hit may end its lookup: a page element that appears within it still
# wins over text that OCR already read (a decorative label with the same words).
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


class ScreenHit(NamedTuple):
    """Where OCR found the text, in the pixels of ``frame``."""
    frame: Any
    point: tuple[int, int]
    box: Box
    drawn: bool = True  # False when the engine gave no box and ``box`` is a square around ``point``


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
        self._next_read_at = time.monotonic()
        self._act_at = self._next_read_at + HEAD_START_S
        self._reads = 0
        self._pending: futures.Future | None = None
        self._started_at = 0.0
        self._last_read_s = 0.0
        self._held: ScreenHit | None = None
        self.hit: ScreenHit | None = None

    def wait(self, pause: float, left: float) -> bool:
        if self.hit is not None:
            return True
        if self._held is not None:  # read before the head start was over: the page keeps polling until it is
            time.sleep(min(pause, max(0.0, self._act_at - time.monotonic())))
            return self._take_held()
        if (self._pending is None and self._reads < MAX_READS and time.monotonic() >= self._next_read_at
                and left > self._last_read_s):  # a read that cannot finish before the deadline is not started
            self._start_read()
        if self._pending is None:
            time.sleep(pause)
            return False
        done, _ = futures.wait([self._pending], timeout=pause)
        return bool(done) and self._take_result()

    def finish(self) -> None:
        """The lookup ended without its element: a read still running is waited for (up to FINISH_WAIT_S) and kept if
        its box still holds, so the ladder's OCR does not read the same screen again beside it. The page had its whole
        timeout, so a hit is kept even when the head start is longer."""
        if self.hit is None and self._pending is not None:
            done, _ = futures.wait([self._pending], timeout=FINISH_WAIT_S)
            if done:
                self._take_result()
        if self.hit is None and self._held is not None:
            self._act_at = time.monotonic()
            self._take_held()
        self.close()

    def close(self) -> None:
        """A read not started yet is cancelled; one already running finishes on its own and is dropped."""
        if self._pending is not None:
            self._pending.cancel()
            self._pending = None

    def _take_result(self) -> bool:
        self._held, self._pending = self._outcome(self._pending), None
        self._last_read_s = time.monotonic() - self._started_at
        return self._take_held()

    def _take_held(self) -> bool:
        """The held hit becomes the probe's once the head start is over and a fresh frame still shows its box."""
        if self._held is None or time.monotonic() < self._act_at:
            return False
        held, self._held = self._held, None
        if region_unchanged(held.frame, self._frame(), held.box):
            self.hit = held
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
        return recognise(frame)
