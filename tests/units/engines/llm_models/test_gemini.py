"""GeminiLLM request construction, with the google-genai client replaced by a fake."""
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from optics_framework.engines.llm_models import gemini as gemini_engine

pytest.importorskip("google.genai", reason="gemini engine tests need the gemini extra")


SCHEMA = {"type": "object", "properties": {"action": {"type": "string"}}, "required": ["action"]}


class _FakeModels:
    def __init__(self):
        self.requests = []

    def generate_content(self, **request):
        self.requests.append(request)
        return SimpleNamespace(text='{"action": "done"}', usage_metadata=None)


@pytest.fixture
def fake_models(monkeypatch):
    models = _FakeModels()
    monkeypatch.setattr(gemini_engine, "genai", SimpleNamespace(Client=lambda **_: SimpleNamespace(models=models)))
    return models


def test_max_image_pixels_caps_the_image_sent(fake_models):
    big = cv2.imencode(".png", np.zeros((3200, 1440, 3), np.uint8))[1].tobytes()
    llm = gemini_engine.GeminiLLM({"capabilities": {"api_key": "k", "max_image_pixels": 1_000_000}})
    llm.generate_json("look", SCHEMA, images=[big])
    sent = fake_models.requests[-1]["contents"][1].inline_data.data
    height, width = cv2.imdecode(np.frombuffer(sent, np.uint8), cv2.IMREAD_COLOR).shape[:2]
    assert width * height <= 1_000_000
