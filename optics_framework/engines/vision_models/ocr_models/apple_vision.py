import math
import threading

import cv2
import numpy as np
import objc
import Foundation
import Vision
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.text_interface import TextInterface, read_time_left

RECOGNITION_LEVELS = {
    "accurate": Vision.VNRequestTextRecognitionLevelAccurate,
    "fast": Vision.VNRequestTextRecognitionLevelFast,
}


def _box(observation, width: int, height: int) -> list[tuple[int, int]]:
    # Vision measures from the bottom-left corner, in fractions of the frame.
    (x, y), (w, h) = observation.boundingBox()
    left, right = int(x * width), int((x + w) * width)
    top, bottom = int((1 - y - h) * height), int((1 - y) * height)
    return [(left, top), (right, top), (right, bottom), (left, bottom)]


def _seconds(value) -> float:
    """``value`` as seconds; NaN for a value that is not a number, so the range check refuses it."""
    if isinstance(value, bool):
        return math.nan
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return math.nan


class AppleVisionHelper(TextInterface):
    """OCR with the macOS Vision framework."""

    def _busy_read_error(self) -> OpticsError:
        return OpticsError(Code.E0401, message="apple_vision: the previous OCR request is still running.")

    def _read_wait_s(self) -> float:
        return self._timeout_s

    def __init__(self, config=None):
        """``capabilities.recognition_level`` is ``accurate`` (default) or ``fast``; ``capabilities.languages`` defaults to ``["en-US"]``.

        ``capabilities.timeout_s`` (default 10, a number or a numeric string such as ``${OCR_TIMEOUT:-10}``) bounds one
        read, the wait for an earlier read included; a read past it raises ``E0401`` and the locate ladder tries its next
        strategy. The native call cannot be cancelled, so the engine refuses reads at once until a timed-out one ends.
        """
        caps = (config or {}).get("capabilities") or {}
        level = caps.get("recognition_level", "accurate")
        if level not in RECOGNITION_LEVELS:
            raise OpticsError(
                Code.E0501, message=f"apple_vision: recognition_level must be one of {sorted(RECOGNITION_LEVELS)}, got {level!r}."
            )
        self._level = RECOGNITION_LEVELS[level]
        self._languages = list(caps.get("languages") or ["en-US"])
        timeout = caps.get("timeout_s", 10.0)
        seconds = _seconds(timeout)
        if not math.isfinite(seconds) or not 0 < seconds <= threading.TIMEOUT_MAX:
            raise OpticsError(Code.E0501, message=f"apple_vision: capabilities.timeout_s must be a finite positive number no greater than {threading.TIMEOUT_MAX:g}, got {timeout!r}.")
        self._timeout_s = seconds
        self._inflight = threading.Lock()

    def detect_text(self, input_data: np.ndarray):
        # The read slot is held here, so the worker is busy only while a read that already timed out runs.
        time_left = read_time_left(self._timeout_s)
        if time_left <= 0 or not self._inflight.acquire(blocking=False):
            raise self._busy_read_error()
        done, results, errors = threading.Event(), [], []

        def read(frame):
            try:
                results.append(self._recognize(frame))
            except Exception as error:
                # A traceback must not keep native objects alive on the caller's thread.
                errors.append(error.with_traceback(None))
            finally:
                self._inflight.release()
                done.set()

        try:
            # The caller may reuse its frame after timing out; the native worker owns its copy.
            worker = threading.Thread(target=read, args=(input_data.copy(),), daemon=True, name="apple_vision OCR")
            worker.start()
        except BaseException:
            self._inflight.release()
            raise
        if not done.wait(time_left):
            raise OpticsError(Code.E0401, message=f"apple_vision: OCR request timed out after {self._timeout_s:g}s; the native call may still be running.")
        if errors:
            raise errors[0]
        return results[0]

    def _recognize(self, input_data: np.ndarray):
        ok, encoded = cv2.imencode(".bmp", input_data)
        if not ok:
            raise ValueError("apple_vision: the frame could not be encoded.")
        height, width = input_data.shape[:2]
        with objc.autorelease_pool():
            data = Foundation.NSData.dataWithBytes_length_(encoded.tobytes(), len(encoded))
            request = Vision.VNRecognizeTextRequest.alloc().init()
            request.setRecognitionLevel_(self._level)
            request.setRecognitionLanguages_(self._languages)
            request.setUsesLanguageCorrection_(True)
            handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(data, None)
            done, error = handler.performRequests_error_([request], None)
            if not done:
                raise ValueError(f"apple_vision could not read the frame: {error}")
            results = []
            for observation in request.results() or []:
                candidate = observation.topCandidates_(1)[0]
                results.append((_box(observation, width, height), str(candidate.string()), float(candidate.confidence())))
        return " ".join(text for _, text, _ in results), results
