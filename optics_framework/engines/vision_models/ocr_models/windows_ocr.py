import math

import cv2
import numpy as np
from winrt.windows.globalization import Language
from winrt.windows.graphics.imaging import BitmapPixelFormat, SoftwareBitmap
from winrt.windows.media.ocr import OcrEngine
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.text_interface import TimedTextInterface

_LANGUAGE_PACK_HINT = "Add the language with its optical character recognition pack in Settings › Time & language › Language & region."


def _engine(language: str | None) -> OcrEngine:
    if language is None:
        engine = OcrEngine.try_create_from_user_profile_languages()
        if engine is None:
            raise OpticsError(Code.E0501, message="windows_ocr: Windows has no OCR language for this user.", hint=_LANGUAGE_PACK_HINT)
        return engine
    if not Language.is_well_formed(language):
        raise OpticsError(Code.E0501, message=f"windows_ocr: language must be a BCP-47 tag such as 'en-US', got {language!r}.")
    if not OcrEngine.is_language_supported(Language(language)):
        raise OpticsError(Code.E0501, message=f"windows_ocr: Windows cannot read {language!r}.", hint=_LANGUAGE_PACK_HINT)
    engine = OcrEngine.try_create_from_language(Language(language))
    if engine is None:
        raise OpticsError(Code.E0501, message=f"windows_ocr: Windows could not start OCR for {language!r}.", hint=_LANGUAGE_PACK_HINT)
    return engine


def _segments(words: list[tuple[float, float, float, float, str]]) -> list[list[tuple[float, float, float, float, str]]]:
    if len(words) > 1 and abs(words[-1][1] - words[0][1]) > abs(words[-1][0] - words[0][0]):
        # A vertical line (Japanese, Chinese) runs down the frame, so each of its words keeps its own box.
        return [[word] for word in words]
    # A line can join controls far apart on one row; the text matcher shares a box out evenly over its characters, so
    # it is cut where a gap is wider than the text is tall, the rule the matcher uses to tell controls apart.
    segments = [[words[0]]]
    for word in words[1:]:
        last = segments[-1][-1]
        if word[0] - (last[0] + last[2]) > max(last[3], word[3]):
            segments.append([word])
        else:
            segments[-1].append(word)
    return segments


class WindowsOCRHelper(TimedTextInterface):
    """OCR with the engine built into Windows (Windows.Media.Ocr)."""

    engine_name = "windows_ocr"

    def __init__(self, config=None):
        """``capabilities.language`` is a BCP-47 tag such as ``en-US``; without it, the user's profile languages are read."""
        self._init_timeout(config)
        caps = (config or {}).get("capabilities") or {}
        self._engine = _engine(caps.get("language"))

    def detect_text(self, input_data: np.ndarray):
        return self._run_bounded(self._recognize, input_data)

    def _recognize(self, input_data: np.ndarray):
        height, width = input_data.shape[:2]
        if not height or not width:
            raise ValueError("windows_ocr: the frame is empty.")
        scale = min(1.0, OcrEngine.max_image_dimension / max(height, width))
        size = (max(1, int(width * scale)), max(1, int(height * scale)))
        frame = cv2.resize(input_data, size, interpolation=cv2.INTER_AREA) if scale < 1 else input_data
        bgra = np.ascontiguousarray(cv2.cvtColor(frame, cv2.COLOR_GRAY2BGRA if frame.ndim == 2 else cv2.COLOR_BGR2BGRA))
        with SoftwareBitmap.create_copy_from_buffer(bgra, BitmapPixelFormat.BGRA8, bgra.shape[1], bgra.shape[0]) as bitmap:
            try:
                result = self._engine.recognize_async(bitmap).get()
            except OSError as e:
                raise ValueError(f"windows_ocr could not read the frame: {e}") from e
        # Windows measures tilted text as if it were level: its boxes turn back by text_angle around the frame's centre.
        angle = math.radians(result.text_angle or 0)
        cos, sin = math.cos(angle), math.sin(angle)
        centre_x, centre_y = bgra.shape[1] / 2, bgra.shape[0] / 2

        def on_frame(x: float, y: float) -> tuple[int, int]:
            dx, dy = x - centre_x, y - centre_y
            return int((centre_x + dx * cos - dy * sin) / scale), int((centre_y + dx * sin + dy * cos) / scale)

        results = []
        for line in result.lines:
            words = [(w.bounding_rect.x, w.bounding_rect.y, w.bounding_rect.width, w.bounding_rect.height, w.text) for w in line.words]
            # A segment stays one box so a phrase in it still matches; the matcher reads a box as level text, so at a tilt
            # a word at the far end of a long segment is placed at the segment's middle height, near its own edge.
            for segment in _segments(words) if words else []:
                left, top = min(w[0] for w in segment), min(w[1] for w in segment)
                right, bottom = max(w[0] + w[2] for w in segment), max(w[1] + w[3] for w in segment)
                box = [on_frame(left, top), on_frame(right, top), on_frame(right, bottom), on_frame(left, bottom)]
                # Windows reports no confidence, as Google Vision does not.
                results.append((box, " ".join(w[4] for w in segment), None))
        return " ".join(text for _, text, _ in results), results
