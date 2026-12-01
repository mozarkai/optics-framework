"""Tests for server security: per-caller API keys, session ownership, rate limiting and session caps."""
import time

import pytest
from fastapi.testclient import TestClient

from optics_framework.common import expose_api, http_guard
from optics_framework.common.config_handler import Config


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """Clear all security env vars and state between tests."""
    monkeypatch.delenv(http_guard.ENV_API_TOKEN, raising=False)
    monkeypatch.delenv(http_guard.ENV_API_KEYS, raising=False)
    monkeypatch.delenv(http_guard.ENV_MAX_SESSIONS, raising=False)
    monkeypatch.delenv(http_guard.ENV_RATE_LIMIT, raising=False)
    expose_api.session_owners.clear()
    http_guard._rate_limiter._windows.clear()
    yield
    expose_api.session_owners.clear()


@pytest.fixture
def client():
    return TestClient(expose_api.app)


def _make_session(owner: str = http_guard.CALLER_ANONYMOUS) -> str:
    session_id = expose_api.session_manager.create_session(Config(), None, None, None, None)
    expose_api.session_owners[session_id] = owner
    return session_id


def _cleanup_session(session_id: str) -> None:
    expose_api.session_manager.terminate_session(session_id)
    expose_api.session_owners.pop(session_id, None)


# --- Per-caller API key authentication ---

class TestMultiKeyAuth:
    def test_no_auth_configured_allows_requests(self, client):
        resp = client.get("/health")
        assert resp.status_code == 200

    def test_shared_token_rejects_missing_bearer(self, client, monkeypatch):
        monkeypatch.setenv(http_guard.ENV_API_TOKEN, "secret-shared")
        resp = client.get("/v1/keywords")
        assert resp.status_code == 401

    def test_shared_token_accepts_correct_bearer(self, client, monkeypatch):
        monkeypatch.setenv(http_guard.ENV_API_TOKEN, "secret-shared")
        resp = client.get("/v1/keywords", headers={"Authorization": "Bearer secret-shared"})
        assert resp.status_code == 200

    def test_shared_token_rejects_wrong_bearer(self, client, monkeypatch):
        monkeypatch.setenv(http_guard.ENV_API_TOKEN, "secret-shared")
        resp = client.get("/v1/keywords", headers={"Authorization": "Bearer wrong"})
        assert resp.status_code == 401

    def test_per_caller_keys_accept_valid_key(self, client, monkeypatch):
        monkeypatch.setenv(http_guard.ENV_API_KEYS, "alice:key-alice,bob:key-bob")
        resp = client.get("/v1/keywords", headers={"Authorization": "Bearer key-alice"})
        assert resp.status_code == 200

    def test_per_caller_keys_reject_unknown_key(self, client, monkeypatch):
        monkeypatch.setenv(http_guard.ENV_API_KEYS, "alice:key-alice")
        resp = client.get("/v1/keywords", headers={"Authorization": "Bearer unknown"})
        assert resp.status_code == 401

    def test_per_caller_keys_take_precedence_over_shared_token(self, client, monkeypatch):
        monkeypatch.setenv(http_guard.ENV_API_KEYS, "alice:key-alice")
        monkeypatch.setenv(http_guard.ENV_API_TOKEN, "shared")
        resp = client.get("/v1/keywords", headers={"Authorization": "Bearer shared"})
        assert resp.status_code == 200

    def test_health_is_always_open(self, client, monkeypatch):
        monkeypatch.setenv(http_guard.ENV_API_KEYS, "alice:key-alice")
        resp = client.get("/health")
        assert resp.status_code == 200


# --- Caller identification ---

class TestCallerIdentity:
    def test_anonymous_when_no_auth(self):
        scope = {"path": "/v1/keywords", "headers": []}
        assert http_guard.identify_caller(scope) == http_guard.CALLER_ANONYMOUS

    def test_identifies_caller_by_api_key(self, monkeypatch):
        monkeypatch.setenv(http_guard.ENV_API_KEYS, "alice:key-alice,bob:key-bob")
        scope = {"path": "/v1/keywords", "type": "http", "headers": [(b"authorization", b"Bearer key-bob")]}
        assert http_guard.identify_caller(scope) == "bob"

    def test_shared_token_caller(self, monkeypatch):
        monkeypatch.setenv(http_guard.ENV_API_TOKEN, "shared-secret")
        scope = {"path": "/v1/keywords", "type": "http", "headers": [(b"authorization", b"Bearer shared-secret")]}
        assert http_guard.identify_caller(scope) == http_guard.CALLER_SHARED_TOKEN


# --- Session ownership ---

class TestSessionOwnership:
    def test_owner_can_access_their_session(self, client, monkeypatch):
        monkeypatch.setenv(http_guard.ENV_API_KEYS, "alice:key-alice")
        session_id = _make_session("alice")
        try:
            resp = client.get(
                f"/v1/sessions/{session_id}/variables",
                headers={"Authorization": "Bearer key-alice"},
            )
            assert resp.status_code == 200
        finally:
            _cleanup_session(session_id)

    def test_another_caller_is_refused(self, client, monkeypatch):
        monkeypatch.setenv(http_guard.ENV_API_KEYS, "alice:key-alice,bob:key-bob")
        session_id = _make_session("alice")
        try:
            resp = client.get(
                f"/v1/sessions/{session_id}/variables",
                headers={"Authorization": "Bearer key-bob"},
            )
            assert resp.status_code == 403
        finally:
            _cleanup_session(session_id)

    def test_anonymous_sessions_have_no_ownership_enforcement(self, client):
        session_id = _make_session(http_guard.CALLER_ANONYMOUS)
        try:
            resp = client.get(f"/v1/sessions/{session_id}/variables")
            assert resp.status_code == 200
        finally:
            _cleanup_session(session_id)

    def test_delete_cleans_up_ownership(self, client, monkeypatch):
        monkeypatch.setenv(http_guard.ENV_API_KEYS, "alice:key-alice")
        session_id = _make_session("alice")
        resp = client.delete(
            f"/v1/sessions/{session_id}/stop",
            headers={"Authorization": "Bearer key-alice"},
        )
        assert resp.status_code == 200
        assert session_id not in expose_api.session_owners


# --- Per-caller session cap ---

class TestSessionCap:
    def test_cap_refuses_excess_sessions(self, client, monkeypatch):
        monkeypatch.setenv(http_guard.ENV_API_KEYS, "alice:key-alice")
        monkeypatch.setenv(http_guard.ENV_MAX_SESSIONS, "1")
        session_id = _make_session("alice")
        try:
            resp = client.post(
                "/v1/sessions/start",
                json={"driver_sources": [], "elements_sources": []},
                headers={"Authorization": "Bearer key-alice"},
            )
            assert resp.status_code == 429
            assert "Session limit" in resp.json()["detail"]
        finally:
            _cleanup_session(session_id)

    def test_cap_zero_means_unlimited(self, monkeypatch):
        monkeypatch.setenv(http_guard.ENV_MAX_SESSIONS, "0")
        assert http_guard.max_sessions_per_caller() == 0


# --- Rate limiting ---

class TestRateLimiting:
    def test_rate_limiter_allows_within_limit(self):
        limiter = http_guard._RateLimiter()
        for _ in range(5):
            assert limiter.allows("alice", 5)

    def test_rate_limiter_refuses_over_limit(self):
        limiter = http_guard._RateLimiter()
        for _ in range(3):
            limiter.allows("alice", 3)
        assert not limiter.allows("alice", 3)

    def test_rate_limiter_per_caller_isolation(self):
        limiter = http_guard._RateLimiter()
        for _ in range(3):
            limiter.allows("alice", 3)
        assert limiter.allows("bob", 3)

    def test_rate_limit_zero_means_unlimited(self):
        limiter = http_guard._RateLimiter()
        for _ in range(1000):
            assert limiter.allows("alice", 0)

    def test_rate_limit_guard_returns_429(self, client, monkeypatch):
        monkeypatch.setenv(http_guard.ENV_API_TOKEN, "tok")
        monkeypatch.setenv(http_guard.ENV_RATE_LIMIT, "2")
        http_guard._rate_limiter._windows.clear()
        headers = {"Authorization": "Bearer tok"}
        client.get("/v1/keywords", headers=headers)
        client.get("/v1/keywords", headers=headers)
        resp = client.get("/v1/keywords", headers=headers)
        assert resp.status_code == 429


# --- api_keys parsing ---

class TestApiKeysParsing:
    def test_empty_string(self, monkeypatch):
        monkeypatch.setenv(http_guard.ENV_API_KEYS, "")
        assert http_guard.api_keys() == {}

    def test_single_key(self, monkeypatch):
        monkeypatch.setenv(http_guard.ENV_API_KEYS, "alice:secret123")
        assert http_guard.api_keys() == {"alice": "secret123"}

    def test_multiple_keys(self, monkeypatch):
        monkeypatch.setenv(http_guard.ENV_API_KEYS, "alice:key1,bob:key2")
        keys = http_guard.api_keys()
        assert keys == {"alice": "key1", "bob": "key2"}

    def test_malformed_entries_are_skipped(self, monkeypatch):
        monkeypatch.setenv(http_guard.ENV_API_KEYS, "alice:key1,badentry,bob:key2,:")
        keys = http_guard.api_keys()
        assert keys == {"alice": "key1", "bob": "key2"}
