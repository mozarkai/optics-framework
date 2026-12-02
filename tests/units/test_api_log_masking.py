import json
from datetime import datetime, timedelta, timezone

import pytest

from optics_framework.api.flow_control import FlowControl
from optics_framework.common.logging_config import use_secrets

TOKEN = "extracted-token-123456"
BEARER = "Bearer raw-secret-token-9876"
PASSWORD = "hunter2-secret"

SPECIAL_SECRETS = [
    'quoted-"secret-123456',
    r"backslash-\secret-123456",
]


class _Response:
    """Minimal requests.Response stand-in covering the log/HAR writers."""

    status_code = 200
    reason = "OK"
    headers = {"Content-Type": "application/json"}
    elapsed = timedelta(seconds=0.012)

    def __init__(self, payload=None, text=None):
        if payload is None and text is None:
            payload = {
                "data": {"value": TOKEN, "status": "ok"},
                "username": "alice",
            }

        self._payload = payload
        self.text = text if text is not None else json.dumps(payload)
        self.content = self.text.encode("utf-8")

    def json(self):
        if self._payload is None:
            raise ValueError("body is not JSON")
        return self._payload


def _flow() -> FlowControl:
    flow = FlowControl.__new__(FlowControl)
    flow._response_body = lambda response: json.loads(response.text)
    return flow


def test_api_log_masks_named_secrets(tmp_path):
    use_secrets(set())
    path = tmp_path / "api_details.log"

    _flow()._write_api_log(
        str(path),
        "POST",
        "https://api.example.com/auth/login",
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
        str(path),
        "GET",
        "https://api.example.com/me",
        {},
        {"otp": 482913},
        _Response(),
    )

    text = path.read_text()
    record = json.loads(text.splitlines()[-1])

    assert TOKEN not in text
    assert record["response_body"]["username"] == "alice"
    assert record["body"]["otp"] == "****"


def test_api_har_masks_named_secrets_and_query_params(tmp_path):
    use_secrets(set())
    path = tmp_path / "api_details.har"

    _flow()._write_api_har(
        str(path),
        datetime.now(timezone.utc),
        12.0,
        "POST",
        "https://api.example.com/auth/login?api_key=abcd1234",
        {"Authorization": BEARER},
        {"password": PASSWORD},
        _Response(),
    )

    text = path.read_text()
    json.loads(text)

    assert BEARER not in text
    assert PASSWORD not in text
    assert "abcd1234" not in text
    assert "api_key=****" in text


@pytest.mark.parametrize("secret", SPECIAL_SECRETS)
def test_api_log_masks_registered_secrets_with_special_characters(
    tmp_path, secret
):
    use_secrets({secret})
    path = tmp_path / "api_details.log"

    _flow()._write_api_log(
        str(path),
        "POST",
        "https://api.example.com/auth",
        {},
        {"note": secret},
        _Response(payload={"data": {"value": secret}}),
    )

    text = path.read_text()
    record = json.loads(text.splitlines()[-1])

    assert secret not in text
    assert record["body"]["note"] == "****"
    assert record["response_body"]["data"]["value"] == "****"


@pytest.mark.parametrize("secret", SPECIAL_SECRETS)
def test_api_har_masks_registered_secrets_with_special_characters(
    tmp_path, secret
):
    use_secrets({secret})
    path = tmp_path / "api_details.har"

    _flow()._write_api_har(
        str(path),
        datetime.now(timezone.utc),
        12.0,
        "POST",
        "https://api.example.com/auth",
        {},
        {"note": secret},
        _Response(payload={"data": {"value": secret}}),
    )

    text = path.read_text()
    har = json.loads(text)

    entry = har["log"]["entries"][-1]

    request_body = json.loads(entry["request"]["postData"]["text"])
    response_body = json.loads(entry["response"]["content"]["text"])

    assert secret not in text
    assert request_body["note"] == "****"
    assert response_body["data"]["value"] == "****"
