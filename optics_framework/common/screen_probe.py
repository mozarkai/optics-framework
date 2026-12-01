"""Overlap recognition on one captured frame with the caller's web locator polls."""
import time
from collections.abc import Callable
from concurrent.futures import Future, wait
from contextvars import copy_context
from threading import BoundedSemaphore, Thread
from optics_framework.common.text_interface import recognition_lock

from optics_framework.common import keyword_outcome
from optics_framework.common.session_liveness import raise_if_session_dead

HEAD_START_S = 1.0


_slot = BoundedSemaphore(1)


def _submit(read: Callable) -> Future | None:
    # No queue and at most one speculative recognition across all sessions.
    if not _slot.acquire(blocking=False):
        return None
    future = Future()
    context = copy_context()

    def run():
        try:
            with recognition_lock, keyword_outcome.capture():
                future.set_result(read())
        except BaseException as exc:
            future.set_exception(exc)
        finally:
            _slot.release()

    try:
        Thread(target=context.run, args=(run,), name="optics-ocr", daemon=True).start()
    except BaseException:
        _slot.release()
        raise
    return future


class ScreenProbe:
    def __init__(self, prepare: Callable):
        self.prepare = prepare
        self.start_after = time.monotonic() + HEAD_START_S
        self.future: Future | None = None
        self.finish: Callable | None = None
        self.result = None
        self.consumed = False
        self.deadline = self.start_after

    def wait(self, interval: float, deadline: float) -> bool:
        """Called by the web locator only after a miss, before its next driver command."""
        self.deadline = deadline
        if self.consumed or time.monotonic() < self.start_after:
            time.sleep(interval)
            return False
        try:
            if self.future is None:
                read, self.finish = self.prepare()
                self.future = _submit(read)
            if self.future is None:
                time.sleep(interval)
                return False
            if not wait([self.future], timeout=interval).done:
                return False
            self.result = self.finish(self.future.result())
        except Exception as exc:
            raise_if_session_dead(exc)
            # Let the regular OCR fallback report a capture or recognition failure.
        self.consumed = True
        return self.result is not None

    def remaining_wait(self, interval: float, _deadline: float) -> bool:
        """A rejected OCR action can resume the interrupted lookup within its original budget."""
        time.sleep(min(interval, max(0.0, self.deadline - time.monotonic())))
        return time.monotonic() >= self.deadline
