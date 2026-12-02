
import json

import pytest

from optics_framework.common.http_guard import TokenGuard, add_http_guards


def _scope(authorization=None):
    headers = []
    if authorization is not None:
        headers.append((b"authorization", authorization.encode()))

    return {
        "type": "http",
        "path": "/v1/sessions/start",
        "headers": headers,
    }


async def _receive():
    return {"type": "http.request", "body": b"", "more_body": False}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("token", "expected_caller"),
    [
        ("token-a", "caller_a"),
        ("token-b", "caller_b"),
    ],
)
async def test_multi_caller_token_sets_correct_caller_id(
    monkeypatch, token, expected_caller
):
    monkeypatch.delenv("OPTICS_API_TOKEN", raising=False)
    monkeypatch.setenv(
        "OPTICS_API_TOKENS",
        json.dumps({
            "token-a": "caller_a",
            "token-b": "caller_b",
        }),
    )

    captured = {}

    async def app(scope, receive, send):
        captured["caller_id"] = scope["state"]["caller_id"]

    guard = TokenGuard(app)

    await guard(
        _scope(f"Bearer {token}"),
        _receive,
        lambda message: None,
    )

    assert captured["caller_id"] == expected_caller


@pytest.mark.asyncio
async def test_invalid_multi_caller_token_returns_401(monkeypatch):
    monkeypatch.delenv("OPTICS_API_TOKEN", raising=False)
    monkeypatch.setenv(
        "OPTICS_API_TOKENS",
        json.dumps({"token-a": "caller_a"}),
    )

    messages = []

    async def app(scope, receive, send):
        pytest.fail("Invalid token must not reach the application")

    async def send(message):
        messages.append(message)

    guard = TokenGuard(app)

    await guard(_scope("Bearer invalid-token"), _receive, send)

    assert messages[0]["status"] == 401
    assert dict(messages[0]["headers"])[b"www-authenticate"] == b"Bearer"


@pytest.mark.asyncio
async def test_legacy_token_sets_default_caller_id(monkeypatch):
    monkeypatch.delenv("OPTICS_API_TOKENS", raising=False)
    monkeypatch.setenv("OPTICS_API_TOKEN", "legacy-token")

    captured = {}

    async def app(scope, receive, send):
        captured["caller_id"] = scope["state"]["caller_id"]

    guard = TokenGuard(app)

    await guard(
        _scope("Bearer legacy-token"),
        _receive,
        lambda message: None,
    )

    assert captured["caller_id"] == "default"


@pytest.mark.asyncio
async def test_no_configured_token_preserves_local_mode(monkeypatch):
    monkeypatch.delenv("OPTICS_API_TOKENS", raising=False)
    monkeypatch.delenv("OPTICS_API_TOKEN", raising=False)

    captured = {}

    async def app(scope, receive, send):
        captured["caller_id"] = scope["state"]["caller_id"]

    guard = TokenGuard(app)

    await guard(_scope(), _receive, lambda message: None)

    assert captured["caller_id"] is None


@pytest.mark.asyncio
async def test_multi_caller_mode_takes_precedence_over_legacy_token(monkeypatch):
    monkeypatch.setenv("OPTICS_API_TOKEN", "legacy-token")
    monkeypatch.setenv(
        "OPTICS_API_TOKENS",
        json.dumps({"token-a": "caller_a"}),
    )

    messages = []

    async def app(scope, receive, send):
        pytest.fail("Legacy token must not authenticate in multi-caller mode")

    async def send(message):
        messages.append(message)

    guard = TokenGuard(app)

    await guard(_scope("Bearer legacy-token"), _receive, send)

    assert messages[0]["status"] == 401



def test_invalid_api_tokens_config_fails_during_startup(monkeypatch):
    monkeypatch.delenv("OPTICS_API_TOKEN", raising=False)
    monkeypatch.setenv("OPTICS_API_TOKENS", "{invalid-json")

    with pytest.raises(Exception, match="OPTICS_API_TOKENS"):
        add_http_guards(object())


@pytest.mark.parametrize(
    ("env_name", "value"),
    [
        ("OPTICS_MAX_SESSIONS", "abc"),
        ("OPTICS_MAX_SESSIONS_PER_CALLER", "-1"),
    ],
)
def test_invalid_session_limits_fail_during_startup(
        monkeypatch, env_name, value
    ):
        monkeypatch.delenv("OPTICS_API_TOKEN", raising=False)
        monkeypatch.delenv("OPTICS_API_TOKENS", raising=False)
        monkeypatch.setenv(env_name, value)

        with pytest.raises(ValueError, match=env_name):
            add_http_guards(object())



@pytest.mark.asyncio
@pytest.mark.parametrize(
    "configured_tokens",
    [
        '{}',
        '["token-a", "token-b"]',
        '{"": "caller_a"}',
        '{"token-a": ""}',
        '{"token-a": 123}',
    ],
)
async def test_invalid_multi_caller_mapping_raises_error(
    monkeypatch, configured_tokens
):
    monkeypatch.delenv("OPTICS_API_TOKEN", raising=False)
    monkeypatch.setenv("OPTICS_API_TOKENS", configured_tokens)

    guard = TokenGuard(lambda scope, receive, send: None)

    with pytest.raises(Exception, match="OPTICS_API_TOKENS|API tokens|API caller IDs"):
        await guard(
            _scope("Bearer token-a"),
            _receive,
            lambda message: None,
        )


@pytest.mark.asyncio
async def test_multi_caller_mode_sets_state_flag(monkeypatch):
    monkeypatch.delenv("OPTICS_API_TOKEN", raising=False)
    monkeypatch.setenv(
        "OPTICS_API_TOKENS",
        json.dumps({"token-a": "caller_a"}),
    )

    captured = {}

    async def app(scope, receive, send):
        captured["caller_id"] = scope["state"]["caller_id"]
        captured["multi_caller"] = scope["state"]["multi_caller"]

    guard = TokenGuard(app)

    await guard(
        _scope("Bearer token-a"),
        _receive,
        lambda message: None,
    )

    assert captured["caller_id"] == "caller_a"
    assert captured["multi_caller"] is True