"""GoogleVisionHelper language hints and reads, with the Vision client replaced by a fake."""
from types import SimpleNamespace

import numpy as np
import pytest

pytest.importorskip("google.cloud.vision", reason="google-vision tests need the google-vision extra")

from optics_framework.engines.vision_models.ocr_models import googlevision  # noqa: E402


def _word(text, box):
    vertices = [SimpleNamespace(x=x, y=y) for x, y in box]
    return SimpleNamespace(description=text, bounding_poly=SimpleNamespace(vertices=vertices))


@pytest.fixture
def reads(monkeypatch):
    """A helper whose Vision client records each request and answers with two words."""
    requests = []
    block = _word("Sign in", [(0, 0), (60, 0), (60, 20), (0, 20)])
    words = [_word("Sign", [(0, 0), (30, 0), (30, 20), (0, 20)]), _word("in", [(35, 0), (60, 0), (60, 20), (35, 20)])]

    def text_detection(**request):
        requests.append(request)
        return SimpleNamespace(text_annotations=[block, *words])

    client = SimpleNamespace(text_detection=text_detection)
    monkeypatch.setattr(googlevision, "ImageAnnotatorClient", lambda **kw: client)
    return requests


def test_a_read_returns_the_words_it_found_and_their_text(reads):
    helper = googlevision.GoogleVisionHelper({"capabilities": {}})

    detected, results = helper.detect_text(np.zeros((20, 60, 3), dtype=np.uint8))

    assert detected == "Sign in"
    assert [text for _, text, _ in results] == ["Sign", "in"]
    assert results[0][0] == [(0, 0), (30, 0), (30, 20), (0, 20)]


@pytest.mark.parametrize("capabilities, expected", [
    pytest.param({"language_hints": ["en", "hi"]}, ["en", "hi"], id="language_hints as a list"),
    pytest.param({"language": "en, hi"}, ["en", "hi"], id="language as comma-separated codes"),
    pytest.param({"language": "ja"}, ["ja"], id="language as one code"),
])
def test_configured_languages_are_sent_as_hints(reads, capabilities, expected):
    helper = googlevision.GoogleVisionHelper({"capabilities": capabilities})

    helper.detect_text(np.ones((20, 60, 3), dtype=np.uint8))

    assert list(reads[0]["image_context"].language_hints) == expected


def test_without_configured_languages_the_read_sends_no_context(reads):
    helper = googlevision.GoogleVisionHelper({"capabilities": {}})

    helper.detect_text(np.full((20, 60, 3), 2, dtype=np.uint8))

    assert "image_context" not in reads[0]
