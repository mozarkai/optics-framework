import cv2
import numpy as np
import objc
import Foundation
import Vision
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.text_interface import TextInterface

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


def _languages(configured, level: str) -> list[str]:
    # Vision ignores a language it cannot read and recognizes nothing, so a typo would fail every lookup silently.
    names = [configured] if isinstance(configured, str) else list(configured)
    request = Vision.VNRecognizeTextRequest.alloc().init()
    request.setRecognitionLevel_(RECOGNITION_LEVELS[level])
    supported, error = request.supportedRecognitionLanguagesAndReturnError_(None)
    if supported is None:
        raise OpticsError(
            Code.E0801,
            message=f"apple_vision: Vision could not list the languages it reads at recognition_level {level!r}.",
            details=str(error),
        )
    by_key = {str(code).replace("_", "-").casefold(): str(code) for code in supported}
    unknown = [name for name in names if str(name).replace("_", "-").casefold() not in by_key]
    if unknown:
        raise OpticsError(
            Code.E0501,
            message=f"apple_vision: languages {', '.join(map(repr, unknown))} cannot be read with recognition_level "
            f"{level!r}; use one of {', '.join(by_key.values())}.",
        )
    return [by_key[str(name).replace("_", "-").casefold()] for name in names]


class AppleVisionHelper(TextInterface):
    """OCR with the macOS Vision framework."""

    def __init__(self, config=None):
        """``capabilities.recognition_level`` is ``accurate`` (default) or ``fast``; ``capabilities.languages`` is one code or a list, ``["en-US"]`` by default."""
        caps = (config or {}).get("capabilities") or {}
        level = caps.get("recognition_level", "accurate")
        if level not in RECOGNITION_LEVELS:
            raise OpticsError(
                Code.E0501, message=f"apple_vision: recognition_level must be one of {sorted(RECOGNITION_LEVELS)}, got {level!r}."
            )
        self._level = RECOGNITION_LEVELS[level]
        self._languages = _languages(caps.get("languages") or ["en-US"], level)

    def detect_text(self, input_data: np.ndarray):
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
