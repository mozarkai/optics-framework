import hashlib
import threading
import time
from abc import ABC, abstractmethod
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import Any, Optional, Tuple, List

import numpy as np

from optics_framework.common.text_match import find_text

FRAMES_REMEMBERED = 4
_reads_lock = threading.Lock()
_read_deadline: ContextVar[Optional[float]] = ContextVar("read_deadline", default=None)


def _frame_key(frame: Any) -> bytes | None:
    if not isinstance(frame, np.ndarray):
        return None
    digest = hashlib.blake2b(np.ascontiguousarray(frame).data, digest_size=16)
    digest.update(f"{frame.shape}{frame.dtype.str}".encode())
    return digest.digest()


def _engine_lock(engine: Any) -> Any:
    """The lock of one engine instance: engines are shared across steps and sessions, and their models (RapidOCR,
    EasyOCR) are not safe to call from two threads at once. Other engines and cache hits are not held up."""
    with _reads_lock:
        return engine.__dict__.setdefault("_read_lock", threading.RLock())


def read_time_left(budget_s: float) -> float:
    """Seconds left of ``budget_s`` for the read in progress, after the time it waited for the engine's read slot."""
    deadline = _read_deadline.get()
    return budget_s if deadline is None else deadline - time.monotonic()


@contextmanager
def _read_slot(engine: Any):
    """Hold ``engine``'s read lock; an engine with a read budget waits for it only within that budget."""
    lock = _engine_lock(engine)
    budget_s = engine._read_wait_s()
    if budget_s is None:
        with lock:
            yield
        return
    deadline = time.monotonic() + budget_s
    if not lock.acquire(timeout=budget_s):
        raise engine._busy_read_error()
    token = _read_deadline.set(deadline)
    try:
        yield
    finally:
        _read_deadline.reset(token)
        lock.release()


def _once_per_frame(detect_text):
    @wraps(detect_text)
    def read(self, input_data, *args, **kwargs):
        key = None if args or kwargs else _frame_key(input_data)
        if key is None:
            with _read_slot(self):
                return detect_text(self, input_data, *args, **kwargs)
        with _reads_lock:
            reads = self.__dict__.setdefault("_frame_reads", OrderedDict())
            if key in reads:
                reads.move_to_end(key)
                return reads[key]
        with _read_slot(self):
            with _reads_lock:  # another thread may have read this frame while this one waited for the engine
                if key in reads:
                    reads.move_to_end(key)
                    return reads[key]
            result = detect_text(self, input_data)
            with _reads_lock:  # stored before the engine is free, so a thread waiting for it finds this read
                reads[key] = result
                while len(reads) > FRAMES_REMEMBERED:
                    reads.popitem(last=False)
        return result
    return read


class TextInterface(ABC):
    """
    Abstract base class for text processing engines.

    This interface defines methods for detecting and locating text (e.g., via OCR)
    within input data, such as images or video frames, implementing the
    :class:`TextInterface`.

    Implementers should handle specific input types (e.g., image bytes, file paths)
    and reference data as needed.

    A subclass's ``detect_text`` reads a frame once: a repeated call with the same
    pixels returns the earlier result.
    """

    # False for an engine that sends each frame to a remote service, so Optics never reads with it speculatively.
    runs_locally = True

    def _read_wait_s(self) -> Optional[float]:
        """One read's budget in seconds, the wait for the engine included (see ``read_time_left``); None waits for as long as it takes."""
        return None

    def _busy_read_error(self) -> Exception:
        """What a read raises when its budget runs out before the engine is free."""
        return TimeoutError(f"{type(self).__name__}: the previous text read is still running.")

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        if "detect_text" in cls.__dict__:
            cls.detect_text = _once_per_frame(cls.__dict__["detect_text"])

    def forget_reads(self) -> None:
        """Drop the frames this engine remembers, so the next ``detect_text`` reads its frame again."""
        with _reads_lock:
            self.__dict__.get("_frame_reads", {}).clear()

    def find_element(
        self, input_data, text, index=None, strict=False
    ) -> Optional[Tuple[bool, Tuple[int, int], Tuple[Tuple[int, int], Tuple[int, int]]]]:
        """Return ``(True, center, (top_left, bottom_right))`` for the ``index``-th match of ``text``, else None."""
        detected = self.detect_text(input_data)
        matches = find_text(detected[1] if detected else [], text, strict)
        position = int(index or 0)
        if not 0 <= position < len(matches):
            return None
        center, box = matches[position]
        return True, center, box

    @abstractmethod
    def detect_text(
        self, input_data
    ) -> Optional[Tuple[str, List[Tuple[List[Tuple[int, int]], str, float]]]]:
        """Detect text in the input data and return a tuple of (detected_text_str, results).

        Each result is a tuple: (bbox, text, confidence) where bbox is a list of (x,y) tuples.
        """
        pass
