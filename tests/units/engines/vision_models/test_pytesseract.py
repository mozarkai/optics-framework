"""Pytesseract reports confidence on the same 0 to 1 scale as every other OCR engine."""
import importlib
import sys
from types import SimpleNamespace

import numpy as np
import pytest

from optics_framework.common.strategies import TextDetectionStrategy

ENGINE = "optics_framework.engines.vision_models.ocr_models.pytesseract"
FRAME = np.full((200, 400, 3), 255, dtype=np.uint8)


def _data(words):
    """``image_to_data`` as Tesseract fills it: a block row with no text and confidence -1, then one row per word."""
    rows = [("", -1, (0, 0, 400, 200))] + words
    return {
        "text": [text for text, _, _ in rows],
        "conf": [conf for _, conf, _ in rows],
        "left": [box[0] for _, _, box in rows],
        "top": [box[1] for _, _, box in rows],
        "width": [box[2] for _, _, box in rows],
        "height": [box[3] for _, _, box in rows],
    }


@pytest.fixture
def tesseract(monkeypatch):
    """The engine over a stand-in for the pytesseract package, which reads back the words a test sets."""
    words = []
    fake = SimpleNamespace(Output=SimpleNamespace(DICT="dict"), image_to_data=lambda *_args, **_kwargs: _data(words))
    monkeypatch.setitem(sys.modules, "pytesseract", fake)
    monkeypatch.delitem(sys.modules, ENGINE, raising=False)
    engine = importlib.import_module(ENGINE).PytesseractHelper()
    yield engine, words
    sys.modules.pop(ENGINE, None)


def _source():
    config = SimpleNamespace(strict_element_match=False)
    driver = SimpleNamespace(event_sdk=SimpleNamespace(config_handler=SimpleNamespace(config=config)))
    return SimpleNamespace(driver=driver, capture=lambda: FRAME)


def test_confidence_is_a_fraction_as_other_engines_report_it(tesseract):
    engine, words = tesseract
    words += [("Pay", 96.5, (10, 10, 60, 30)), ("Cancel", 0, (100, 10, 90, 30))]
    _, results = engine.detect_text(FRAME)
    assert [(text, confidence) for _, text, confidence in results] == [("Pay", pytest.approx(0.965)), ("Cancel", 0.0)]


def test_screen_rows_leave_out_words_tesseract_is_unsure_of(tesseract):
    engine, words = tesseract
    words += [("Pay", 91, (10, 10, 60, 30)), ("|=", 7, (100, 10, 20, 30))]
    strategy = TextDetectionStrategy(element_source=_source(), text_detection=engine, strategy_manager=None)
    assert [row["text"] for row in strategy.screen_elements()] == ["Pay"]
