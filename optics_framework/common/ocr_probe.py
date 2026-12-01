"""OCR during a web lookup's idle polls.

A text that only OCR can see makes the web lookup wait out its element timeout before OCR even starts. The probe spends
that wait on reading the screen: after a head start it captures a frame (on the caller's thread, like every driver
call), recognises it on one worker thread, and keeps a hit only when a fresh frame still shows the same pixels in the
hit's box. Movement elsewhere on the page (a spinner, a caret) does not matter.
"""
import time
from concurrent import futures
from contextvars import copy_context
from typing import Any, Callable, NamedTuple, Optional

import numpy as np

from optics_framework.common.logging_config import internal_logger

# A web lookup that answers within this long costs no OCR at all.
HEAD_START_S = 1.0
# Speculative reads per lookup, at least READ_GAP_S apart, so a text that never shows costs a bounded amount of CPU.
MAX_READS = 3
READ_GAP_S = 1.0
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

    def __init__(self, capture: Callable[[], Any], recognise: Callable[[Any], Optional[ScreenHit]]):
        self._capture, self._recognise = capture, recognise
        self._next_read_at = time.monotonic() + HEAD_START_S
        self._reads = 0
        self._pending: Optional[futures.Future] = None
        self.hit: Optional[ScreenHit] = None

    def wait(self, pause: float) -> bool:
        if self.hit is not None:
            return True
        if self._pending is None and self._reads < MAX_READS and time.monotonic() >= self._next_read_at:
            self._start_read()
        if self._pending is None:
            time.sleep(pause)
            return False
        done, _ = futures.wait([self._pending], timeout=pause)
        if not done:
            return False
        found, self._pending = self._outcome(self._pending), None
        if found is not None and region_unchanged(found.frame, self._capture(), found.box):
            self.hit = found
            return True
        return False

    def close(self) -> None:
        """The lookup is over: a read not started yet is cancelled; one already running finishes and is dropped."""
        if self._pending is not None:
            self._pending.cancel()
            self._pending = None

    def _start_read(self) -> None:
        self._reads += 1
        self._next_read_at = time.monotonic() + READ_GAP_S
        frame = self._capture()
        if frame is not None:
            self._pending = _worker.submit(copy_context().run, self._recognise, frame)

    @staticmethod
    def _outcome(future: futures.Future) -> Optional[ScreenHit]:
        try:
            return future.result()
        except Exception as e:  # noqa: BLE001 - a read that fails is a miss; the ladder's own OCR still runs
            internal_logger.debug(f"Speculative OCR read failed: {e}")
            return None
