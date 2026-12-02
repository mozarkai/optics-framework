"""The deepgram speech engine, as config.yaml loads it, against a local server that answers as Deepgram does."""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from optics_framework.common.error import Code, OpticsError
from optics_framework.common.factories import SpeechFactory

WAV = b"RIFF....WAVEfmt "


class Deepgram(BaseHTTPRequestHandler):
    """Answers /v1/listen with ``reply`` and keeps each request it was sent."""

    reply: tuple[int, dict] = (200, {})
    requests: list = []
    delay_s = 0.0

    def do_POST(self):
        if self.delay_s:
            threading.Event().wait(self.delay_s)
        body = self.rfile.read(int(self.headers["Content-Length"]))
        url = urlsplit(self.path)
        type(self).requests.append({
            "path": url.path, "query": parse_qs(url.query), "body": body,
            "authorization": self.headers.get("Authorization"), "type": self.headers.get("Content-Type"),
        })
        status, payload = self.reply
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def transcript(text):
    return {"results": {"channels": [{"alternatives": [{"transcript": text, "confidence": 0.98}]}]}}


@pytest.fixture
def server():
    Deepgram.requests, Deepgram.reply, Deepgram.delay_s = [], (200, transcript("Payment done.")), 0.0
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Deepgram)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


def engine(**config):
    return SpeechFactory.get_driver([{"deepgram": config}])


def test_sends_the_recording_and_returns_the_transcript(server):
    speech = engine(url=server, capabilities={"api_key": "dg-key", "model": "nova-3", "language": "en"})

    assert speech.transcribe(WAV) == "Payment done."
    assert Deepgram.requests == [{
        "path": "/v1/listen", "query": {"model": ["nova-3"], "smart_format": ["true"], "language": ["en"]},
        "body": WAV, "authorization": "Token dg-key", "type": "audio/wav",
    }]


def test_a_self_hosted_server_needs_no_key(server, monkeypatch):
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)

    assert engine(url=server).transcribe(WAV) == "Payment done."
    assert Deepgram.requests[0]["authorization"] is None


def test_reads_the_key_from_the_variable_api_key_env_names(server, monkeypatch):
    monkeypatch.setenv("TEAM_DEEPGRAM", "from-env")

    engine(url=server, capabilities={"api_key_env": "TEAM_DEEPGRAM"}).transcribe(WAV)

    assert Deepgram.requests[0]["authorization"] == "Token from-env"


def test_silence_is_an_empty_transcript(server):
    Deepgram.reply = (200, {"results": {"channels": [{"alternatives": []}]}})

    assert engine(url=server).transcribe(WAV) == ""


@pytest.mark.parametrize("reply, message", [
    pytest.param((401, {"err_msg": "Invalid credentials."}), "Deepgram could not transcribe the recording.", id="refused"),
    pytest.param((200, {"metadata": {}}), "Deepgram sent a reply without a transcript.", id="no transcript"),
    pytest.param((200, {"results": {"channels": [{"alternatives": [None]}]}}), "Deepgram sent a reply without a transcript.",
                 id="an empty alternative"),
    pytest.param((200, transcript(None)), "Deepgram sent a reply without a transcript.", id="a null transcript"),
])
def test_a_failed_request_names_deepgram(server, reply, message):
    Deepgram.reply = reply
    speech = engine(url=server)

    with pytest.raises(OpticsError) as failure:
        speech.transcribe(WAV)

    assert (failure.value.code, failure.value.message) == (Code.E0801, message)


def test_the_hosted_api_without_a_key_says_where_to_put_one(monkeypatch):
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)

    with pytest.raises(OpticsError) as failure:
        engine()

    assert failure.value.code == Code.E0501
    assert "DEEPGRAM_API_KEY" in failure.value.message


def test_a_caller_with_a_deadline_waits_no_longer_than_it(server):
    Deepgram.delay_s = 3.0
    speech = engine(url=server, capabilities={"timeout_s": 60})

    with pytest.raises(OpticsError) as failure:
        speech.transcribe(WAV, timeout_s=0.5)

    assert (failure.value.code, failure.value.message) == (Code.E0801, "Deepgram could not transcribe the recording.")
