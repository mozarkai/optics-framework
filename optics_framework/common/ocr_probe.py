"""OCR during a web lookup's idle polls.

A text that only OCR can see makes the web lookup wait out its element timeout before OCR even starts. The probe spends
that wait on reading the screen: after a head start it captures a frame (on the caller's thread, like every driver
call), recognises it on one worker thread, and compares the hit's box with a fresh frame relative to its own contrast.
Movement elsewhere on the page does not matter.
"""
import time
from concurrent import futures
from contextvars import copy_context
from collections.abc import Callable
from typing import Any, NamedTuple

import cv2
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
BOX_MARGIN_PX = 4
MIN_BOX_CONTRAST = 4.0  # 8-bit levels; a nearly uniform box cannot corroborate a hit
PIXEL_TOLERANCE = 0.15  # fraction of old contrast absorbed by fading and small antialiasing differences
BOX_TOLERANCE = 0.04  # fraction of old contrast, after pixel tolerance, in the most changed window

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
    """Whether a fresh screenshot corroborates the text in a speculative OCR hit."""
    if not isinstance(old, np.ndarray) or not isinstance(new, np.ndarray):
        return False
    if old.shape != new.shape or old.dtype != np.uint8 or new.dtype != old.dtype:
        return False
    if old.ndim != 2 and (old.ndim != 3 or old.shape[2] not in (1, 3, 4)):
        return False

    bounds = _clipped_box(box, *old.shape[:2])
    if bounds is None:
        return False
    left, top, right, bottom = bounds
    core = np.s_[top:bottom, left:right]
    contrast = _contrast(old[core])
    if contrast < MIN_BOX_CONTRAST:
        return False

    height, width = old.shape[:2]
    roi = np.s_[max(top - BOX_MARGIN_PX, 0):min(bottom + BOX_MARGIN_PX, height),
                max(left - BOX_MARGIN_PX, 0):min(right + BOX_MARGIN_PX, width)]
    delta = cv2.absdiff(old[roi], new[roi])
    if cv2.norm(delta, cv2.NORM_INF) == 0:
        return True
    if _contrast(new[core]) < MIN_BOX_CONTRAST:
        return False
    return _small_change(delta, contrast, bottom - top)


def _clipped_box(box: Box, height: int, width: int) -> tuple[int, int, int, int] | None:
    try:
        (left, top), (right, bottom) = box
        left, top = max(int(left), 0), max(int(top), 0)
        right, bottom = min(int(right), width), min(int(bottom), height)
    except (TypeError, ValueError, OverflowError):
        return None
    return (left, top, right, bottom) if left < right and top < bottom else None


def _contrast(crop: np.ndarray) -> float:
    limits = [cv2.minMaxLoc(channel) for channel in cv2.split(crop)]
    return sum(high - low for low, high, _, _ in limits) / len(limits)


def _small_change(delta: np.ndarray, contrast: float, box_height: int) -> bool:
    height, width = delta.shape[:2]
    delta = delta.astype(np.float32)
    if delta.ndim == 3:
        channels = delta.shape[2]
        delta = cv2.transform(delta, np.full((1, channels), 1 / channels, dtype=np.float32))
    delta -= contrast * PIXEL_TOLERANCE
    np.maximum(delta, 0, out=delta)
    # A whole-box average dilutes an edited letter in a long label.
    side = max(3, box_height // 2)
    w, h = min(width, side), min(height, side)
    # Only score full windows. Replicating border pixels could amplify a clipped stroke.
    pooled = cv2.blur(delta, (w, h), borderType=cv2.BORDER_CONSTANT)
    full_windows = pooled[h // 2:height - (h - 1) // 2, w // 2:width - (w - 1) // 2]
    if cv2.minMaxLoc(full_windows)[1] <= contrast * BOX_TOLERANCE:
        return True
    # A caret can produce a strong change, but its difference is an isolated, solid vertical strip.
    mask = cv2.compare(delta, 0, cv2.CMP_GT)
    _, _, changed_width, changed_height = cv2.boundingRect(mask)
    return (1 <= changed_width <= 2 and changed_height >= max(3, box_height // 2)
            and cv2.countNonZero(mask) == changed_width * changed_height)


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
        return recognise(frame)
