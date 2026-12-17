from optics_framework.common.error import Code, OpticsError
from optics_framework.common.text_interface import TimedTextInterface, accepts_kwarg
from optics_framework.common.logging_config import internal_logger
import pytesseract
import cv2


class PytesseractHelper(TimedTextInterface):
    engine_name = "pytesseract"

    def __init__(self, config=None):
        self._init_timeout(config)
        self.pytesseract_config = "--oem 3 --psm 6"

    def detect_text(self, image):
        return self._run_bounded(self._recognize, image, pass_time_left=True)

    def _recognize(self, image, time_left: float):
        image = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        _, binary_image = cv2.threshold(image, 150, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        kwargs = {"timeout": time_left} if accepts_kwarg(pytesseract.image_to_data, "timeout") else {}
        try:
            data = pytesseract.image_to_data(
                binary_image,
                config=self.pytesseract_config,
                output_type=pytesseract.Output.DICT,
                **kwargs,
            )
        except RuntimeError as exc:
            if "timeout" in str(exc).lower():
                raise OpticsError(
                    Code.E0401,
                    message=f"{self.engine_name}: OCR request timed out after {time_left:g}s.",
                ) from exc
            raise
        detected_texts = []
        for i in range(len(data["text"])):
            text = data["text"][i].strip()
            if text:
                x = data["left"][i]
                y = data["top"][i]
                w = data["width"][i]
                h = data["height"][i]
                conf = float(data["conf"][i]) if data["conf"][i] != '-1' else 0.0

                top_left = (x, y)
                top_right = (x + w, y)
                bottom_right = (x + w, y + h)
                bottom_left = (x, y + h)
                bbox = [top_left, top_right, bottom_right, bottom_left]

                detected_texts.append((bbox, text, conf))

        internal_logger.debug(f"Pytesseract detected texts: {detected_texts}")
        return binary_image, detected_texts
