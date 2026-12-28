from typing import Dict, Any, Optional, List, Tuple
import requests
import json
import cv2
import numpy as np
import base64
from optics_framework.common.caller_policy import post_remote_endpoint
from optics_framework.common.error import Code, OpticsError
from optics_framework.common.text_interface import TimedTextInterface, parse_timeout_s
from optics_framework.common.config_handler import Config
from optics_framework.common.logging_config import internal_logger


def _parse_remote_timeout(caps: Dict[str, Any], engine_name: str, default: float) -> float:
    has_timeout_s = "timeout_s" in caps
    has_timeout = "timeout" in caps
    timeout_s = parse_timeout_s(caps, engine_name, default=default, key="timeout_s") if has_timeout_s else default
    if has_timeout:
        legacy = parse_timeout_s(caps, engine_name, default=default, key="timeout")
        if has_timeout_s and timeout_s != legacy:
            raise OpticsError(
                Code.E0501,
                message=(
                    f"{engine_name}: capabilities.timeout_s ({timeout_s:g}) and "
                    f"capabilities.timeout ({legacy:g}) conflict; set only one or matching values."
                ),
            )
        if not has_timeout_s:
            timeout_s = legacy
    return timeout_s


class RemoteOCR(TimedTextInterface):
    runs_locally = False
    engine_name = "remote_ocr"
    default_timeout_s = 30.0

    DEPENDENCY_TYPE = "text_detection"
    NAME = "remote_ocr"

    def __init__(self, config: Config | Dict[str, Any]):
        if not config:
            internal_logger.error(
                f"No configuration found for {self.DEPENDENCY_TYPE}: {self.NAME}")
            raise ValueError("Remote OCR is not enabled in config")
        internal_logger.debug(f"Using configuration for {self.DEPENDENCY_TYPE}: {self.NAME}")
        internal_logger.debug(f"Remote OCR config: {config}")
        self.ocr_url = config.get("url", None)
        self._remote_caller: bool = bool(config.get("remote_caller", False))
        caps = config.get("capabilities", {}) or {}
        self.capabilities: Dict[str, Any] = dict(caps)
        timeout_s = _parse_remote_timeout(self.capabilities, self.engine_name, self.default_timeout_s)
        self._init_timeout(timeout_s=timeout_s)
        self.timeout: float = self._timeout_s
        self.method: str = str(self.capabilities.get("method", "easyocr"))
        self.language: str = str(self.capabilities.get("language", "en"))

    def detect_text(self, input_data: str | np.ndarray) -> Optional[Tuple[str, List[Tuple[List[Tuple[int, int]], str, float]]]]:
        """Detect text via REST API; ``input_data`` is a base64-encoded image string (not a file path) or a NumPy image array."""
        return self._run_bounded(self._recognize, input_data)

    def _recognize(self, input_data: str | np.ndarray) -> Tuple[str, List[Tuple[List[Tuple[int, int]], str, float]]]:
        remaining = self._timeout_s
        try:
            image_b64 = self._encode_image(input_data)
            payload = {
                "method": self.method,
                "image": image_b64,
                "language": self.language
            }
            remaining = self._time_left_or_raise()
            response = post_remote_endpoint(
                self._remote_caller,
                self.NAME,
                f"{self.ocr_url}/detect-text",
                payload=payload,
                timeout=remaining,
            )
            response.raise_for_status()
            result = response.json()
            detected_text, formatted_results = self._parse_ocr_results(result)
            return detected_text, formatted_results
        except OpticsError:
            raise
        except requests.exceptions.Timeout as e:
            internal_logger.error(f"Text detection API request timed out after {remaining:g}s: {str(e)}")
            raise OpticsError(
                Code.E0401,
                message=f"{self.engine_name}: OCR request timed out after {remaining:g}s.",
            ) from e
        except requests.exceptions.RequestException as e:
            internal_logger.error(f"Failed to detect text via API: {str(e)}")
            raise RuntimeError(
                f"Text detection API request failed: {str(e)}") from e
        except json.JSONDecodeError as e:
            internal_logger.error(f"Failed to parse API response: {str(e)}")
            raise RuntimeError(
                "Invalid response format from text detection API") from e
        except Exception as e:
            internal_logger.error(f"Unexpected error occurred: {str(e)}")
            raise RuntimeError(
                "Unexpected error occurred during text detection") from e

    def _encode_image(self, input_data: str | np.ndarray) -> str:
        if np is not None and isinstance(input_data, np.ndarray):
            success, enc = cv2.imencode('.png', input_data)
            if not success:
                raise RuntimeError("Failed to encode numpy image to PNG")
            return base64.b64encode(enc.tobytes()).decode()
        elif isinstance(input_data, (bytes, bytearray)):
            return base64.b64encode(bytes(input_data)).decode()
        elif isinstance(input_data, str):
            return input_data
        else:
            raise TypeError("Unsupported input_data type for detect_text")

    def _parse_ocr_results(self, result: Dict[str, Any]) -> Tuple[str, List[Tuple[List[Tuple[int, int]], str, float]]]:
        formatted_results: List[Tuple[List[Tuple[int, int]], str, float]] = []
        texts: List[str] = []
        for item in result.get("results", []):
            text = item.get("text", "")
            bbox = item.get("bbox", [])
            confidence = float(item.get("confidence", 0.0))

            if isinstance(bbox, list) and len(bbox) >= 4:
                clean_bbox: List[Tuple[int, int]] = []
                for pt in bbox:
                    try:
                        x = int(float(pt[0]))
                        y = int(float(pt[1]))
                        clean_bbox.append((x, y))
                    except (TypeError, ValueError, IndexError) as ex:
                        internal_logger.debug("Skipping malformed bbox point %r: %s", pt, ex)
                        continue

                if len(clean_bbox) >= 4:
                    formatted_results.append((clean_bbox, text, confidence))
                    texts.append(text)

        detected_text = " ".join(t for t in texts if t)
        return detected_text, formatted_results
