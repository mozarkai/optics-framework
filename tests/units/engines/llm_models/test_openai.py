"""OpenAILLM request construction, with the openai client replaced by a fake."""
import base64
import json
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.engines.llm_models import openai as openai_engine

pytest.importorskip("openai", reason="openai engine tests need the openai extra")


PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
SCHEMA = {
    "type": "object",
    "properties": {
        "action": {"type": "string", "enum": ["keyword", "done"]},
        "params": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["action"],
}


class _FakeCompletions:
    def __init__(self):
        self.requests = []
        self.message = SimpleNamespace(content='{"action": "done"}', refusal=None)
        self.finish_reason = "stop"

    def create(self, **request):
        self.requests.append(request)
        choice = SimpleNamespace(message=self.message, finish_reason=self.finish_reason)
        return SimpleNamespace(choices=[choice], usage=None)


@pytest.fixture
def fake_client(monkeypatch):
    completions = _FakeCompletions()
    clients = []

    def _client(**kwargs):
        clients.append(kwargs)
        return SimpleNamespace(chat=SimpleNamespace(completions=completions))

    monkeypatch.setattr(openai_engine, "OpenAI", _client)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    completions.clients = clients
    return completions


def _llm(url=None, **caps):
    return openai_engine.OpenAILLM({"url": url, "capabilities": {"model": "m", **caps}})


def test_model_is_required(fake_client):
    with pytest.raises(OpticsError, match="capabilities.model"):
        openai_engine.OpenAILLM({"capabilities": {}})


def test_missing_key_without_url_fails_fast(fake_client, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY")
    with pytest.raises(OpticsError, match="capabilities.api_key or OPENAI_API_KEY"):
        _llm()


def test_invalid_response_format_is_rejected(fake_client):
    with pytest.raises(OpticsError, match="response_format"):
        _llm(response_format="xml")


def test_images_are_sent_as_data_urls(fake_client):
    _llm().generate("look", images=[PNG])
    parts = fake_client.requests[-1]["messages"][-1]["content"]
    assert parts[0] == {"type": "text", "text": "look"}
    assert parts[1]["image_url"]["url"] == "data:image/png;base64," + base64.b64encode(PNG).decode()


def _png(width, height):
    return cv2.imencode(".png", np.zeros((height, width, 3), np.uint8))[1].tobytes()


def _sent_image(fake_client):
    url = fake_client.requests[-1]["messages"][-1]["content"][1]["image_url"]["url"]
    return base64.b64decode(url.split(",", 1)[1])


def test_images_over_max_image_pixels_are_scaled_down_with_their_aspect_ratio(fake_client):
    _llm(max_image_pixels=1_000_000).generate_json("look", SCHEMA, images=[_png(1440, 3200)])
    height, width = cv2.imdecode(np.frombuffer(_sent_image(fake_client), np.uint8), cv2.IMREAD_COLOR).shape[:2]
    assert 990_000 <= width * height <= 1_000_000
    assert abs(width / height - 1440 / 3200) < 1 / height


@pytest.mark.parametrize(("width", "height"), [(1, 10_000), (10_000, 1)])
def test_an_image_too_thin_to_scale_evenly_still_fits_max_image_pixels(fake_client, width, height):
    _llm(max_image_pixels=100).generate_json("look", SCHEMA, images=[_png(width, height)])
    sent_height, sent_width = cv2.imdecode(np.frombuffer(_sent_image(fake_client), np.uint8), cv2.IMREAD_COLOR).shape[:2]
    assert sent_width * sent_height <= 100


@pytest.mark.parametrize(
    ("caps", "image"),
    [
        pytest.param({}, _png(1440, 3200), id="no-cap"),
        pytest.param({"max_image_pixels": 1_000_000}, _png(800, 600), id="under-the-cap"),
        pytest.param({"max_image_pixels": 1_000_000}, PNG, id="cannot-be-decoded"),
    ],
)
def test_images_are_sent_unchanged(fake_client, caps, image):
    _llm(**caps).generate_json("look", SCHEMA, images=[image])
    assert _sent_image(fake_client) == image


@pytest.mark.parametrize("value", [0, -5, 1.5, "1000000", True])
def test_invalid_max_image_pixels_is_rejected(fake_client, value):
    with pytest.raises(OpticsError, match="max_image_pixels") as exc_info:
        _llm(max_image_pixels=value)
    assert exc_info.value.code == Code.E0601


def test_json_object_mode_moves_the_schema_into_the_system_prompt(fake_client):
    _llm(response_format="json_object").generate("hi", system="be brief", response_schema=SCHEMA)
    request = fake_client.requests[-1]
    assert request["response_format"] == {"type": "json_object"}
    system = request["messages"][0]["content"]
    assert system.startswith("be brief")
    assert json.dumps(SCHEMA) in system


def test_truncated_reply_raises(fake_client):
    fake_client.finish_reason = "length"
    llm = _llm()
    with pytest.raises(OpticsError, match="max_tokens"):
        llm.generate("hi", response_schema=SCHEMA)


def test_generate_json_parses_the_reply(fake_client):
    assert _llm().generate_json("hi", SCHEMA) == {"action": "done"}


def test_undecodable_reply_surfaces_from_generate_json(fake_client):
    fake_client.message = SimpleNamespace(content="not json", refusal=None)
    llm = _llm()
    with pytest.raises(OpticsError, match="non-JSON"):
        llm.generate_json("hi", SCHEMA)
