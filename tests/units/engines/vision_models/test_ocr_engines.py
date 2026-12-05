"""Real OCR engines read a rendered screen and match text locators the same way as every other engine."""
import functools
import os
import shutil
from types import SimpleNamespace

import numpy as np
import pytest

from optics_framework.common.instance_fallback import InstanceFallback
from optics_framework.common.strategies import TextDetectionStrategy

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


@pytest.mark.parametrize("name", _real_engines())
def test_real_engines_find_multi_word_text_and_reject_partial_words(name, monkeypatch):
    if name == "pytesseract":
        pytest.importorskip("pytesseract")
        from optics_framework.engines.vision_models.ocr_models.pytesseract import PytesseractHelper as Engine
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


@pytest.mark.parametrize(
    ("labels", "lefts", "tops", "confidences", "target", "expected_y"),
    [
        pytest.param(
            ["Payment", "Pay", "Pay", "Pay"], [10, 10, 10, 10], [10, 40, 70, 100],
            ["100", "-1", "95", "95"], "Pay", [75, 105, 45, 15],
            id="whole words before partial matches and ties in reading order",
        ),
        pytest.param(
            ["Sign", "in", "Sign", "in"], [10, 30, 10, 30], [10, 10, 40, 40],
            ["99", "39", "89", "89"], "Sign in", [45, 15],
            id="a phrase uses confidence from both words",
        ),
    ],
)
@pytest.mark.parametrize("fallback", [False, True])
def test_pytesseract_prefers_confident_matches(monkeypatch, labels, lefts, tops, confidences, target, expected_y, fallback):
    pytesseract = pytest.importorskip("pytesseract")
    from optics_framework.engines.vision_models.ocr_models.pytesseract import PytesseractHelper

    data = {
        "text": labels, "left": lefts, "top": tops, "conf": confidences,
        "width": [15] * len(labels), "height": [10] * len(labels),
    }
    monkeypatch.setattr(pytesseract, "image_to_data", lambda *args, **kwargs: data)
    frame = np.zeros((130, 100, 3), dtype=np.uint8)
    source = SimpleNamespace(capture=lambda: frame, driver=None)
    detector = PytesseractHelper()
    if fallback:
        def unavailable(*args, **kwargs):
            raise ValueError("OCR backend unavailable")

        def wrong_matcher(*args, **kwargs):
            return pytest.fail("The unavailable engine must not rank another engine's results")

        first = SimpleNamespace(detect_text=unavailable, find_element=unavailable, find_matches=wrong_matcher)
        detector = InstanceFallback([first, detector])
    strategy = TextDetectionStrategy(source, detector, strategy_manager=None)

    x, y = strategy.locate(target).value
    assert y == expected_y[0]
    assert [strategy.locate(target, index=i).value[1] for i in range(len(expected_y))] == expected_y
    rows = strategy.screen_elements()
    if fallback:
        assert detector.active_instance is first
    for row in rows:
        assert strategy.locate(row["text"], index=row["ocr_index"]).value[1] == row["bounds"]["y1"] + 5

    found, annotated = strategy.check_elements([target], True, frame)
    assert found == [True]
    if fallback:
        assert detector.active_instance is first
    assert annotated[y, x].tolist() == [0, 0, 255]
