"""Compatibility shim re-exporting ``GoogleVisionHelper`` as ``google_vision``."""
from optics_framework.engines.vision_models.ocr_models.googlevision import (
    GoogleVisionHelper,
)

__all__ = ["GoogleVisionHelper"]
