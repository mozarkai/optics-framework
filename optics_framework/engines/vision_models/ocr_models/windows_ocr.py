import cv2
import numpy as np
from winrt.windows.globalization import Language
from winrt.windows.graphics.imaging import BitmapPixelFormat, SoftwareBitmap
from winrt.windows.media.ocr import OcrEngine
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.text_interface import TextInterface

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
    return OcrEngine.try_create_from_language(Language(language))


def _segments(words: list[tuple[float, float, float, float, str]]) -> list[list[tuple[float, float, float, float, str]]]:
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


class WindowsOCRHelper(TextInterface):
    """OCR with the engine built into Windows (Windows.Media.Ocr)."""

    def __init__(self, config=None):
        """``capabilities.language`` is a BCP-47 tag such as ``en-US``; without it, the user's profile languages are read."""
        caps = (config or {}).get("capabilities") or {}
        self._engine = _engine(caps.get("language"))

    def detect_text(self, input_data: np.ndarray):
        height, width = input_data.shape[:2]
        scale = min(1.0, OcrEngine.max_image_dimension / max(height, width))
        frame = cv2.resize(input_data, (int(width * scale), int(height * scale)), interpolation=cv2.INTER_AREA) if scale < 1 else input_data
        bgra = np.ascontiguousarray(cv2.cvtColor(frame, cv2.COLOR_GRAY2BGRA if frame.ndim == 2 else cv2.COLOR_BGR2BGRA))
        with SoftwareBitmap.create_copy_from_buffer(bgra, BitmapPixelFormat.BGRA8, bgra.shape[1], bgra.shape[0]) as bitmap:
            try:
                result = self._engine.recognize_async(bitmap).get()
            except OSError as e:
                raise ValueError(f"windows_ocr could not read the frame: {e}") from e
        results = []
        for line in result.lines:
            words = [(w.bounding_rect.x, w.bounding_rect.y, w.bounding_rect.width, w.bounding_rect.height, w.text) for w in line.words]
            for segment in _segments(words) if words else []:
                left, top = min(w[0] for w in segment) / scale, min(w[1] for w in segment) / scale
                right, bottom = max(w[0] + w[2] for w in segment) / scale, max(w[1] + w[3] for w in segment) / scale
                box = [(int(left), int(top)), (int(right), int(top)), (int(right), int(bottom)), (int(left), int(bottom))]
                # Windows reports no confidence, as Google Vision does not.
                results.append((box, " ".join(w[4] for w in segment), None))
        return " ".join(text for _, text, _ in results), results
