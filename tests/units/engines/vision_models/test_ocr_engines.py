"""Real OCR engines read a rendered screen and match text locators the same way as every other engine."""
import functools
import os
import shutil
from types import SimpleNamespace

import numpy as np
import pytest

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


LABELS = (
    "Account", "Billing", "Invoices", "Notifications", "Privacy", "Security", "Archive", "Downloads",
    "Calendar", "Contacts", "Favorites", "Library", "Inventory", "Shipping", "Returns", "Analytics",
    "Customers", "Refresh", "Export report", "Delete workspace",
)
LONG_LINES = (
    "Order confirmation will be sent to your registered email address shortly",
    "Your subscription renews automatically at the end of every billing period unless you cancel it first",
)


def _wide_screen(width, height):
    """15 px labels spread over a large desktop frame, plus long lines that run across its middle."""
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype("/System/Library/Fonts/Helvetica.ttc", 15)
    boxes = {}
    columns = 5
    for i, label in enumerate(LABELS):
        x = 60 + (i % columns) * (width - 200) // columns
        y = 80 + (i // columns) * (height // 2 - 120) // 4
        draw.text((x, y), label, fill="black", font=font)
        boxes[label] = draw.textbbox((x, y), label, font=font)
    for j, line in enumerate(LONG_LINES):
        x, y = width // 2 - 500, height * 3 // 4 + 60 * j
        draw.text((x, y), line, fill="black", font=font)
        boxes[line] = draw.textbbox((x, y), line, font=font)
    return np.array(image)[:, :, ::-1].copy(), boxes


@pytest.mark.skipif(not os.path.exists("/System/Library/Frameworks/Vision.framework"), reason="Apple Vision runs on macOS only")
@pytest.mark.parametrize("size", [(2560, 1440), (3440, 1440), (3840, 2160)], ids=["qhd", "ultrawide", "4k"])
def test_apple_vision_reads_small_text_on_large_frames(size):
    pytest.importorskip("Vision")
    from optics_framework.engines.vision_models.ocr_models.apple_vision import AppleVisionHelper

    frame, boxes = _wide_screen(*size)
    ocr = AppleVisionHelper({})
    for text, (left, top, right, bottom) in boxes.items():
        found = ocr.find_element(frame, text, strict=True)
        assert found, f"{text!r} not read on a {size[0]}x{size[1]} frame"
        x, y = found[1]
        assert left - 4 <= x <= right + 4, f"{text!r} tapped at x={x}, drawn at {boxes[text]}"
        assert top - 4 <= y <= bottom + 4, f"{text!r} tapped at y={y}, drawn at {boxes[text]}"


FULL_LINE = "Your subscription renews automatically at the end of every billing period"


def _position_frame() -> np.ndarray:
    """A 2560x1440 frame whose pixels hold their own position, so a tile's first pixel names its origin."""
    ys, xs = np.mgrid[0:1440, 0:2560]
    return np.dstack([xs // 16, ys // 16, np.zeros_like(xs)]).astype(np.uint8)


def _vision_reads(whole: list, by_tile_origin: dict):
    """A stand-in for one Vision request: what it reads on the whole frame, and on the tile at each origin."""
    def read(frame):
        if frame.shape[:2] == (1440, 2560):
            return whole
        return by_tile_origin.get((int(frame[0, 0, 0]) * 16, int(frame[0, 0, 1]) * 16), [])
    return read


def _line(left, top, right, bottom, text, confidence=1.0):
    return [(left, top), (right, top), (right, bottom), (left, bottom)], text, confidence


@pytest.mark.skipif(not os.path.exists("/System/Library/Frameworks/Vision.framework"), reason="Apple Vision runs on macOS only")
@pytest.mark.parametrize(
    ("whole", "tiles", "lookup", "read"),
    [
        pytest.param(
            [_line(500, 400, 1700, 417, FULL_LINE)],
            {(0, 0): [_line(500, 400, 1180, 417, "Your subscription renews automatically")],
             (960, 0): [_line(400, 400, 740, 417, "of every billing period")]},
            FULL_LINE, [FULL_LINE], id="whole line replaces a piece a tile cut short of its edge",
        ),
        pytest.param(
            [_line(200, 900, 330, 915, "Setings", 0.5)],
            {(0, 640): [_line(200, 260, 330, 275, "Settings")]},
            "Settings", ["Settings"], id="same line twice keeps the more confident reading",
        ),
        pytest.param(
            [_line(200, 900, 330, 915, "Settings")],
            {(0, 640): [_line(200, 260, 330, 275, "Setings", 0.5)]},
            "Settings", ["Settings"], id="a more confident whole-frame reading wins",
        ),
        pytest.param(
            [_line(200, 900, 430, 915, "Settings saved")],
            {(0, 640): [_line(200, 260, 400, 275, "Settings")]},
            "Settings saved", ["Settings saved"], id="whole line replaces a tile reading that missed a word",
        ),
    ],
)
def test_apple_vision_merges_tile_and_whole_frame_readings(monkeypatch, whole, tiles, lookup, read):
    pytest.importorskip("Vision")
    from optics_framework.engines.vision_models.ocr_models.apple_vision import AppleVisionHelper

    ocr = AppleVisionHelper({})
    monkeypatch.setattr(ocr, "_read", _vision_reads(whole, tiles))
    frame = _position_frame()

    _, results = ocr.detect_text(frame)

    assert [text for _, text, _ in results] == read
    assert ocr.find_element(frame, lookup, strict=True)
