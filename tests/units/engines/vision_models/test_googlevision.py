"""GoogleVisionHelper client credentials, confidence extraction, and highest-confidence matching."""
from types import SimpleNamespace

import numpy as np
import pytest

pytest.importorskip("google.cloud.vision", reason="google-vision tests need the google-vision extra")

from optics_framework.common.error import OpticsError  # noqa: E402
from optics_framework.engines.vision_models.ocr_models import googlevision  # noqa: E402


def _vertices(left: int, top: int, right: int, bottom: int):
    return [
        SimpleNamespace(x=left, y=top),
        SimpleNamespace(x=right, y=top),
        SimpleNamespace(x=right, y=bottom),
        SimpleNamespace(x=left, y=bottom),
    ]


def _word(text: str, box: tuple[int, int, int, int], confidence: float | None = 0.9):
    symbols = [SimpleNamespace(text=ch) for ch in text]
    return SimpleNamespace(
        symbols=symbols,
        bounding_box=SimpleNamespace(vertices=_vertices(*box)),
        confidence=confidence,
    )


def _full_text(*words):
    paragraph = SimpleNamespace(words=list(words))
    block = SimpleNamespace(paragraphs=[paragraph])
    page = SimpleNamespace(blocks=[block])
    return SimpleNamespace(pages=[page])


def _entity(text: str, box: tuple[int, int, int, int]):
    return SimpleNamespace(description=text, bounding_poly=SimpleNamespace(vertices=_vertices(*box)))


@pytest.fixture
def clients(monkeypatch):
    built = []
    monkeypatch.setattr(googlevision, "ImageAnnotatorClient", lambda **kw: built.append(kw) or object())
    return built


@pytest.fixture
def vision_requests(monkeypatch):
    """Fake ImageAnnotatorClient recording requests and returning a configurable response."""
    recorded = []
    state = {"response": SimpleNamespace(full_text_annotation=None, text_annotations=[])}

    def text_detection(**kwargs):
        recorded.append(kwargs)
        return state["response"]

    client = SimpleNamespace(text_detection=text_detection)
    monkeypatch.setattr(googlevision, "ImageAnnotatorClient", lambda **kw: client)
    return recorded, state


def test_api_key_and_credentials_path_together_are_refused(clients):
    with pytest.raises(OpticsError, match="api_key or credentials_path"):
        googlevision.GoogleVisionHelper({"capabilities": {"api_key": "k", "credentials_path": "sa.json"}})


def test_without_credentials_the_client_uses_application_default_credentials(clients):
    helper = googlevision.GoogleVisionHelper({"capabilities": {}})
    assert clients == []
    helper._annotator()
    assert clients == [{}]


def test_detect_text_enables_confidence_scores_and_extracts_word_confidences(vision_requests):
    recorded, state = vision_requests
    state["response"] = SimpleNamespace(
        full_text_annotation=_full_text(
            _word("Sign", (10, 20, 60, 40), 0.94),
            _word("in", (70, 20, 100, 40), 0.88),
        ),
        text_annotations=[],
    )
    helper = googlevision.GoogleVisionHelper({"capabilities": {}})

    detected_text, results = helper.detect_text(np.zeros((60, 120, 3), dtype=np.uint8))

    assert recorded[0]["image_context"].text_detection_params.enable_text_detection_confidence_score is True
    assert detected_text == "Sign in"
    assert results == [
        ([(10, 20), (60, 20), (60, 40), (10, 40)], "Sign", pytest.approx(0.94)),
        ([(70, 20), (100, 20), (100, 40), (70, 40)], "in", pytest.approx(0.88)),
    ]


def test_detect_text_falls_back_to_text_annotations_when_full_text_is_empty(vision_requests):
    _recorded, state = vision_requests
    state["response"] = SimpleNamespace(
        full_text_annotation=SimpleNamespace(pages=[]),
        text_annotations=[
            _entity("Submit", (0, 0, 80, 30)),
            _entity("Submit", (10, 5, 70, 25)),
        ],
    )
    helper = googlevision.GoogleVisionHelper({"capabilities": {}})

    detected_text, results = helper.detect_text(np.zeros((40, 80, 3), dtype=np.uint8))

    assert detected_text == "Submit"
    assert results == [([(10, 5), (70, 5), (70, 25), (10, 25)], "Submit", None)]


def test_find_element_picks_highest_confidence_match_and_ignores_noise(vision_requests):
    _recorded, state = vision_requests
    state["response"] = SimpleNamespace(
        full_text_annotation=_full_text(
            _word("Pay", (0, 0, 40, 20), 0.12),
            _word("Pay", (0, 60, 40, 80), 0.65),
            _word("Pay", (100, 120, 180, 160), 0.96),
        ),
        text_annotations=[],
    )
    helper = googlevision.GoogleVisionHelper({"capabilities": {}})
    frame = np.zeros((200, 200, 3), dtype=np.uint8)

    assert helper.find_element(frame, "Pay", index=0) == (True, (140, 140), ((100, 120), (180, 160)))
    assert helper.find_element(frame, "Pay", index=1) == (True, (20, 70), ((0, 60), (40, 80)))
    assert helper.find_element(frame, "Pay", index=2) is None


def test_detect_text_rejects_invalid_frame(vision_requests):
    helper = googlevision.GoogleVisionHelper({"capabilities": {}})
    with pytest.raises(ValueError, match="Invalid frame"):
        helper.detect_text(None)  # type: ignore[arg-type]
