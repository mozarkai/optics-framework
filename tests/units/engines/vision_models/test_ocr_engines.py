"""Real OCR engines read a rendered screen and match text locators the same way as every other engine."""
import functools
import os
import shutil
import sys
from types import SimpleNamespace

import numpy as np
import pytest

from optics_framework.common.strategies import TextDetectionStrategy
from optics_framework.engines.vision_models import ocr_models
from optics_framework.engines.vision_models.ocr_models import installed_local_engines

SCREEN = [
    ((40, 40), "Sign in to your account"),
    ((40, 140), "Payment"),
    ((40, 240), "Home"), ((340, 240), "Search"), ((640, 240), "Profile"),
    ((40, 340), "Continue with Google"),
    ((40, 440), "Forgot password?"),
    ((40, 540), "Sign in"),
]


def _strict_source():
    config = SimpleNamespace(strict_element_match=True)
    return SimpleNamespace(driver=SimpleNamespace(event_sdk=SimpleNamespace(config_handler=SimpleNamespace(config=config))))


def _rendered_screen():
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", (900, 640), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.load_default(size=34)
    for xy, text in SCREEN:
        draw.text(xy, text, fill="black", font=font)
    return np.array(image)[:, :, ::-1].copy()


def _real_engines():
    engines = []
    if shutil.which("tesseract"):
        engines.append(pytest.param("pytesseract", id="pytesseract"))
    if _easyocr_models_downloaded():
        engines.append(pytest.param("easyocr", id="easyocr"))
    if sys.platform == "win32" and "windows_ocr" in installed_local_engines():
        engines.append(pytest.param("windows_ocr", id="windows_ocr"))
    return engines


def _easyocr_models_downloaded():
    try:
        from easyocr.config import MODULE_PATH, detection_models, recognition_models
        from easyocr.utils import calculate_md5
    except (ImportError, OSError):
        return False
    models = (detection_models["craft"], recognition_models["gen2"]["english_g2"])
    paths = [os.path.join(MODULE_PATH, "model", model["filename"]) for model in models]
    return all(os.path.isfile(path) and calculate_md5(path) == model["md5sum"] for path, model in zip(paths, models))


def test_incomplete_windows_ocr_install_does_not_replace_working_local_ocr(monkeypatch):
    available = {"winrt.windows.media.ocr", "rapidocr", "onnxruntime"}
    monkeypatch.setattr(ocr_models.importlib.util, "find_spec", lambda name: object() if name in available else None)
    assert ocr_models.installed_local_engines() == ["rapidocr"]
    assert ocr_models.preferred_local_engine() == "rapidocr"

    available.update({"winrt.windows.globalization", "winrt.windows.graphics.imaging"})
    assert ocr_models.installed_local_engines() == ["windows_ocr", "rapidocr"]
    assert ocr_models.preferred_local_engine() == "windows_ocr"


@pytest.mark.skipif(sys.platform != "win32" or "windows_ocr" not in installed_local_engines(), reason="needs Windows and the windows-ocr extra")
@pytest.mark.parametrize("language", ["not a language", "xx-XX"])
def test_windows_ocr_refuses_a_language_windows_cannot_read(language):
    from optics_framework.common.error import Code, OpticsError
    from optics_framework.engines.vision_models.ocr_models.windows_ocr import WindowsOCRHelper

    with pytest.raises(OpticsError) as raised:
        WindowsOCRHelper({"capabilities": {"language": language}})
    assert raised.value.code == Code.E0501


@pytest.mark.skipif(sys.platform != "win32" or "windows_ocr" not in installed_local_engines(), reason="needs Windows and the windows-ocr extra")
@pytest.mark.parametrize("degrees", [-6, 6])
def test_windows_ocr_finds_tilted_text_where_it_is_drawn(degrees):
    import cv2

    from optics_framework.engines.vision_models.ocr_models.windows_ocr import WindowsOCRHelper

    ocr, level = WindowsOCRHelper({}), _rendered_screen()
    height, width = level.shape[:2]
    turn = cv2.getRotationMatrix2D((width / 2, height / 2), degrees, 1.0)
    tilted = cv2.warpAffine(level, turn, (width, height), borderValue=(255, 255, 255))
    for text in ["Continue with Google", "Forgot password", "Profile", "Payment"]:
        (left, top), (right, bottom) = ocr.find_element(level, text)[2]
        found = ocr.find_element(tilted, text)
        assert found, text
        # Turned back level, the tap lands on the text as it was drawn.
        x, y = cv2.invertAffineTransform(turn) @ np.array([*found[1], 1.0])
        assert left <= x <= right, f"{text!r} tapped at {found[1]}, drawn across {left}..{right} before the turn"
        assert top <= y <= bottom, f"{text!r} tapped at {found[1]}, drawn down {top}..{bottom} before the turn"


@pytest.mark.parametrize("name", _real_engines())
def test_real_engines_find_multi_word_text_and_reject_partial_words(name, monkeypatch):
    if name == "pytesseract":
        pytest.importorskip("pytesseract")
        from optics_framework.engines.vision_models.ocr_models.pytesseract import PytesseractHelper as Engine
    elif name == "windows_ocr":
        from optics_framework.engines.vision_models.ocr_models.windows_ocr import WindowsOCRHelper as Engine
    else:
        import easyocr

        monkeypatch.setattr(easyocr, "Reader", functools.partial(easyocr.Reader, download_enabled=False))
        from optics_framework.engines.vision_models.ocr_models.easyocr import EasyOCRHelper as Engine
    ocr, frame = Engine({}), _rendered_screen()
    for text in ["Sign in", "sign in to your account", "Continue with Google", "Forgot password"]:
        assert (ocr.find_element(frame, text) or [False])[0], text
    google = ocr.find_element(frame, "Google")
    assert google[1][0] > 230, f"tapped {google[1]} instead of the word Google"
    for text in ["Pay", "Home Search", "Sign i"]:
        assert ocr.find_element(frame, text, strict=True) is None, text
    strategy = TextDetectionStrategy(element_source=_strict_source(), text_detection=ocr, strategy_manager=None)
    assert strategy.check_elements(["Sign in to your account", "Pay"], True, frame)[0] == [True, False]


def test_google_vision_raises_on_image_level_error():
    vision = pytest.importorskip("google.cloud.vision")
    from optics_framework.engines.vision_models.ocr_models.googlevision import GoogleVisionHelper

    responses = [
        vision.AnnotateImageResponse(error={"code": 3, "message": "Bad image data"}),
        vision.AnnotateImageResponse(),
    ]
    helper = GoogleVisionHelper()
    helper._client = SimpleNamespace(text_detection=lambda **_kwargs: responses.pop(0))
    frame = np.full((16, 16, 3), 255, dtype=np.uint8)

    with pytest.raises(RuntimeError, match="Bad image data"):
        helper.detect_text(frame)
    assert helper.detect_text(frame) == (None, [])
