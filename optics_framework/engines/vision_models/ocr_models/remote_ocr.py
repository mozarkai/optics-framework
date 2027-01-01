from typing import Dict, Any, Optional, List, Tuple
import requests
import json
import cv2
import numpy as np
import base64
from optics_framework.common.caller_policy import post_remote_endpoint
from optics_framework.common.error import OpticsError
from optics_framework.common.text_interface import TextInterface
from optics_framework.common.config_handler import Config
from optics_framework.common.logging_config import internal_logger


class RemoteOCR(TextInterface):
    runs_locally = False

    DEPENDENCY_TYPE = "text_detection"
    NAME = "remote_ocr"

    def __init__(self, config: Config | Dict[str, Any]):
        if not config:
            internal_logger.error(
                f"No configuration found for {self.DEPENDENCY_TYPE}: {self.NAME}")
            raise ValueError("Remote OCR is not enabled in config")
        internal_logger.debug(f"Using configuration for {self.DEPENDENCY_TYPE}: {self.NAME}")
        self.ocr_url = config.get("url", None)
        self._remote_caller: bool = bool(config.get("remote_caller", False))
        caps = config.get("capabilities", {}) or {}
        self.capabilities: Dict[str, Any] = dict(caps)
        self.timeout: int = int(self.capabilities.get("timeout", 30))
        self.method: str = str(self.capabilities.get("method", "easyocr"))
        self.language: str = str(self.capabilities.get("language", "en"))
        self._headers: Dict[str, str] = {name: str(value) for name, value in (self.capabilities.get("headers") or {}).items()}
        if self._headers and str(self.ocr_url).lstrip().lower().startswith("http://"):
            internal_logger.warning("remote_ocr sends its headers over plain http: use https unless the network is private")

    def detect_text(self, input_data: str | np.ndarray) -> Optional[Tuple[str, List[Tuple[List[Tuple[int, int]], str, float]]]]:
        """Detect text via REST API; ``input_data`` is a base64-encoded image string (not a file path) or a NumPy image array."""
        try:
            image_b64 = self._encode_image(input_data)
            payload = {
                "method": self.method,
                "image": image_b64,
                "language": self.language
            }
            response = post_remote_endpoint(
                self._remote_caller,
                self.NAME,
                f"{self.ocr_url}/detect-text",
                payload=payload,
                timeout=self.timeout,
                headers=self._headers,
            )
            if response.is_redirect:
                raise requests.exceptions.TooManyRedirects("the redirect is not followed: set url to the service's own address")
            response.raise_for_status()
            result = response.json()
            detected_text, formatted_results = self._parse_ocr_results(result)
            return detected_text, formatted_results
        except OpticsError:
            raise
        except requests.exceptions.InvalidHeader:
            # The original error repeats the header's value.
            raise RuntimeError("remote_ocr has a header that cannot be sent: check its headers setting") from None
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
