from typing import List, Tuple, Optional
import easyocr
import cv2
from optics_framework.common.text_interface import TimedTextInterface
from optics_framework.common.logging_config import internal_logger


class EasyOCRHelper(TimedTextInterface):
    engine_name = "easyocr"

    def __init__(self, config=None):
        """Initialize EasyOCR using ``config["language"]`` (default ``"en"``); raises ``RuntimeError`` on initialization failure."""
        self._init_timeout(config)
        language = config.get("language", "en") if config else "en"

        try:
            self.reader = easyocr.Reader([language])
        except Exception as e:
            internal_logger.error(f"Failed to initialize EasyOCR: {e}")
            raise RuntimeError("EasyOCR initialization failed.") from e

    def detect_text(self, input_data) -> Optional[Tuple[str, List[Tuple[List[List[int]], str, float]]]]:
        """Detect text in a BGR NumPy image array, returning ``(detected_text, results)`` of ``(bbox, text, confidence)`` tuples."""
        return self._run_bounded(self._recognize, input_data)

    def _recognize(self, input_data) -> Tuple[str, List[Tuple[List[List[int]], str, float]]]:
        gray_image = cv2.cvtColor(input_data, cv2.COLOR_BGR2GRAY)
        raw_results = self.reader.readtext(gray_image)
        results: List[Tuple[List[List[int]], str, float]] = []
        for item in raw_results:
            if (
                isinstance(item, tuple)
                and len(item) == 3
                and isinstance(item[0], list)
                and isinstance(item[1], str)
                and isinstance(item[2], float)
            ):
                results.append((item[0], item[1], item[2]))
        detected_text = ' '.join(result[1] for result in results)
        internal_logger.debug(f"Detected texts using easyocr: {detected_text}")
        return detected_text, results
