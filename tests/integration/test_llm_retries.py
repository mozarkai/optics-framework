"""Each LLM engine against a local server that keeps answering with an error."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.engines.llm_models import anthropic, gemini, openai

for sdk in ("openai", "anthropic", "google.genai"):
    pytest.importorskip(sdk, reason="the retry tests need every LLM extra")

pytestmark = pytest.mark.black_box

SCHEMA = {"type": "object", "properties": {"action": {"type": "string"}}, "required": ["action"]}


@pytest.fixture
def failing_server(monkeypatch):
    server_state = {"status": 503, "requests": []}

    class Failing(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            server_state["requests"].append(self.path)
            body = json.dumps({"error": {"code": server_state["status"], "message": "unavailable", "status": "UNAVAILABLE"}}).encode()
            self.send_response(server_state["status"])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Failing)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}"
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", url)
    yield url, server_state
    server.shutdown()
    server.server_close()


ENGINES = {
    "openai": lambda url: openai.OpenAILLM({"url": url + "/v1", "capabilities": {"model": "m", "api_key": "k"}}),
    "anthropic": lambda url: anthropic.AnthropicLLM({"url": url, "capabilities": {"model": "m", "api_key": "k"}}),
    "gemini": lambda url: gemini.GeminiLLM({"capabilities": {"model": "m", "api_key": "k", "use_vertexai": False}}),
}


@pytest.mark.parametrize(
    ("engine", "status", "tries"),
    [
        pytest.param("openai", 503, 3, id="openai-503"),
        pytest.param("anthropic", 503, 3, id="anthropic-503"),
        pytest.param("gemini", 503, 3, id="gemini-503"),
        pytest.param("gemini", 429, 1, id="gemini-429-quota"),
    ],
)
def test_requests_an_engine_sends_to_a_server_that_keeps_failing(failing_server, engine, status, tries):
    url, server_state = failing_server
    server_state["status"] = status
    llm = ENGINES[engine](url)
    with pytest.raises(OpticsError) as caught:
        llm.generate_json("look", SCHEMA)
    assert caught.value.code == Code.E0801
    assert len(server_state["requests"]) == tries
