"""Google Vision confidence through real protobuf responses and public OCR lookup."""
from types import SimpleNamespace

import numpy as np
import pytest

vision = pytest.importorskip("google.cloud.vision")
from optics_framework.engines.vision_models.ocr_models import googlevision  # noqa: E402


def box(y):
    return vision.BoundingPoly(vertices=[{"x": x, "y": dy + y} for x, dy in [(0, 0), (40, 0), (40, 10), (0, 10)]])


@pytest.fixture
def engine(monkeypatch):
    words = [vision.Word(symbols=[{"text": c} for c in "Save"], confidence=score, bounding_box=box(y))
             for score, y in [(0.4, 0), (0.9, 30)]]
    response = vision.AnnotateImageResponse(
        full_text_annotation=vision.TextAnnotation(text="Save\nSave", pages=[vision.Page(blocks=[vision.Block(
            paragraphs=[vision.Paragraph(words=words)])])]),
        text_annotations=[vision.EntityAnnotation(description="Save\nSave"),
                          *[vision.EntityAnnotation(description="Save", bounding_poly=box(y)) for y in (0, 30)]],
    )
    requests = []
    def detect(**kwargs):
        requests.append(kwargs)
        return response
    monkeypatch.setattr(googlevision, "ImageAnnotatorClient", lambda **kwargs: SimpleNamespace(text_detection=detect))
    return googlevision.GoogleVisionHelper({"capabilities": {"api_key": "fixture-key"}}), requests, response


def test_google_detection_requests_and_preserves_word_confidence(engine):
    helper, requests, _ = engine
    _, rows = helper.detect_text(np.zeros((50, 50, 3), dtype=np.uint8))
    assert [row[2] for row in rows] == pytest.approx([0.4, 0.9])
    assert requests[0]["image_context"].text_detection_params.enable_text_detection_confidence_score is True


@pytest.mark.parametrize(("index", "center"), [(None, (20, 35)), (0, (20, 5)), (1, (20, 35))])
def test_default_lookup_prefers_confidence_while_an_index_keeps_reading_order(engine, index, center):
    helper, _, _ = engine
    assert helper.find_element(np.zeros((50, 50, 3), dtype=np.uint8), "Save", index=index)[1] == center


@pytest.mark.parametrize(("scores", "labels", "query", "center"), [
    ([0.9, 0.9], ["Save", "Save"], "Save", (20, 5)),
    ([0.99, 0.4], ["Payment", "Pay"], "Pay", (20, 35)),
])
def test_confidence_ties_keep_reading_order_and_whole_words_still_win(engine, scores, labels, query, center):
    helper, _, response = engine
    words = response.full_text_annotation.pages[0].blocks[0].paragraphs[0].words
    for word, score, label in zip(words, scores, labels):
        word.confidence = score
        word.symbols = [{"text": char} for char in label]
    assert helper.find_element(np.zeros((50, 50, 3), dtype=np.uint8), query)[1] == center


def test_legacy_annotations_still_work_when_the_service_returns_no_word_details(engine):
    helper, _, response = engine
    response.full_text_annotation = vision.TextAnnotation()
    assert helper.find_element(np.zeros((50, 50, 3), dtype=np.uint8), "Save")[1] == (20, 5)
