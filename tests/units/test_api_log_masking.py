import json
from datetime import datetime, timedelta, timezone

from optics_framework.api.flow_control import FlowControl
from optics_framework.common.logging_config import use_secrets

TOKEN = "extracted-token-123456"
BEARER = "Bearer raw-secret-token-9876"
PASSWORD = "hunter2-secret"


class _Response:
    """Minimal requests.Response stand-in covering every attribute the log/HAR writers touch."""
    status_code = 200
    reason = "OK"
    headers = {"Content-Type": "application/json"}
    elapsed = timedelta(seconds=0.012)   # matches the 12.0 ms you pass as time_taken

    def __init__(self, payload=None, text=None):
        if payload is None and text is None:
            payload = {"data": {"value": TOKEN, "status": "ok"}, "username": "alice"}
        self._payload = payload
        self.text = text if text is not None else json.dumps(payload)
        self.content = self.text.encode("utf-8")

    def json(self):
        if self._payload is None:
            raise ValueError("body is not JSON")  # exercises the non-JSON fallback path
        return self._payload


def _flow() -> FlowControl:
    flow = FlowControl.__new__(FlowControl)
    flow._response_body = lambda response: json.loads(response.text)
    return flow


def test_api_log_masks_named_secrets(tmp_path):
    use_secrets(set())
    path = tmp_path / "api_details.log"
    _flow()._write_api_log(
        str(path), "POST", "https://api.example.com/auth/login",
        {"Authorization": BEARER, "Accept": "application/json"},
        {"username": "alice", "password": PASSWORD},
        _Response(),
    )
    text = path.read_text()
    record = json.loads(text.splitlines()[-1])
    assert record["headers"]["Authorization"] == "****"
    assert record["body"]["password"] == "****"
    assert record["body"]["username"] == "alice"
    assert BEARER not in text
    assert PASSWORD not in text


def test_api_log_masks_registered_secret(tmp_path):
    use_secrets({TOKEN})
    path = tmp_path / "api_details.log"
    _flow()._write_api_log(
        str(path), "GET", "https://api.example.com/me", {}, {"otp": 482913}, _Response(),
    )
    text = path.read_text()
    assert TOKEN not in text
    assert json.loads(text.splitlines()[-1])["response_body"]["username"] == "alice"
    assert json.loads(text.splitlines()[-1])["body"]["otp"] == "****"


def test_api_har_masks_named_secrets_and_query_params(tmp_path):
    use_secrets(set())
    path = tmp_path / "api_details.har"
    _flow()._write_api_har(
        str(path), datetime.now(timezone.utc), 12.0, "POST",
        "https://api.example.com/auth/login?api_key=abcd1234",
        {"Authorization": BEARER}, {"password": PASSWORD}, _Response(),
    )
    text = path.read_text()
    assert BEARER not in text
    assert PASSWORD not in text
    assert "abcd1234" not in text
    assert "api_key=****" in text
