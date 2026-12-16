"""Per-caller request limits and failed-sign-in throttling."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from optics_framework.common import expose_api, http_guard, rate_limit
from optics_framework.common.error import Code, OpticsError

ALICE = {"Authorization": "Bearer tok-alice-1"}
BOB = {"Authorization": "Bearer tok-bob-2"}


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    monkeypatch.delenv(http_guard.ENV_API_TOKEN, raising=False)
    monkeypatch.delenv(http_guard.ENV_API_TOKENS, raising=False)
    monkeypatch.delenv(rate_limit.ENV_RATE_LIMIT, raising=False)
    monkeypatch.delenv(rate_limit.ENV_AUTH_FAIL_LIMIT, raising=False)
    monkeypatch.setattr(rate_limit, "_requests", rate_limit._Buckets())
    monkeypatch.setattr(rate_limit, "_failures", rate_limit._Buckets())


@pytest.fixture
def client():
    return TestClient(expose_api.app)


@pytest.fixture
def callers(monkeypatch):
    monkeypatch.setenv(http_guard.ENV_API_TOKENS, "alice:tok-alice-1,bob:tok-bob-2")


def test_unset_limits_leave_every_request_alone(client, callers):
    for _ in range(5):
        assert client.get("/v1/keywords", headers=ALICE).status_code == 200


@pytest.mark.parametrize(("name", "value"), [
    (rate_limit.ENV_RATE_LIMIT, "abc"),
    (rate_limit.ENV_RATE_LIMIT, "0/min"),
    (rate_limit.ENV_RATE_LIMIT, "10/fortnight"),
    (rate_limit.ENV_RATE_LIMIT, "-1/min"),
    (rate_limit.ENV_RATE_LIMIT, "120"),
    (rate_limit.ENV_RATE_LIMIT, "/min"),
    (rate_limit.ENV_RATE_LIMIT, "1.5/min"),
    (rate_limit.ENV_RATE_LIMIT, "10 / week"),
    (rate_limit.ENV_AUTH_FAIL_LIMIT, "abc"),
    (rate_limit.ENV_AUTH_FAIL_LIMIT, "0/min"),
    (rate_limit.ENV_AUTH_FAIL_LIMIT, "10/fortnight"),
])
def test_a_bad_limit_stops_startup_with_e0501(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(OpticsError) as err, TestClient(expose_api.app):
        pass
    assert err.value.code == Code.E0501
    assert name in str(err.value)
    assert value in str(err.value)


def test_a_caller_over_the_limit_gets_429_while_another_caller_is_unaffected(monkeypatch, client, callers):
    monkeypatch.setenv(rate_limit.ENV_RATE_LIMIT, "1/min")

    assert client.get("/v1/keywords", headers=ALICE).status_code == 200
    blocked = client.get("/v1/keywords", headers=ALICE)
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) >= 1
    assert blocked.json()["detail"] == "Too many requests"
    assert client.get("/v1/keywords", headers=BOB).status_code == 200
    assert client.get("/health", headers=ALICE).status_code == 200
    assert client.get("/livez", headers=ALICE).status_code == 200
    assert client.get("/readyz", headers=ALICE).status_code in {200, 503}


def test_open_paths_are_never_limited(monkeypatch, client):
    monkeypatch.setenv(rate_limit.ENV_RATE_LIMIT, "1/min")

    assert client.get("/health").status_code == 200
    assert client.get("/health").status_code == 200
    assert client.get("/livez").status_code == 200
    assert client.get("/").status_code == 200


@pytest.mark.parametrize(("first", "second", "second_status"), [
    ("10.1.0.1", "10.2.0.2", 200),
    ("::ffff:10.1.0.1", "::ffff:10.2.0.2", 200),
    ("::ffff:10.1.0.1", "10.1.0.1", 429),
    ("2600:1f18:1:2::1", "2600:1f18:1:3::1", 200),
    ("2600:1f18:1:2::1", "2600:1f18:1:2:ffff:ffff:ffff:ffff", 429),
    ("fd00:1:2:3::1", "fd00:1:2:3::2", 200),
    ("fe80::1%eth0", "fe80::2%eth0", 200),
])
def test_without_named_callers_the_client_address_is_the_key(monkeypatch, first, second, second_status):
    monkeypatch.setenv(rate_limit.ENV_RATE_LIMIT, "1/min")
    one = TestClient(expose_api.app, client=(first, 5000))
    two = TestClient(expose_api.app, client=(second, 5000))

    assert one.get("/v1/keywords").status_code == 200
    assert one.get("/v1/keywords").status_code == 429
    assert two.get("/v1/keywords").status_code == second_status


def test_failed_sign_ins_are_throttled_per_address(monkeypatch):
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, "s3cret-token-value")
    monkeypatch.setenv(rate_limit.ENV_AUTH_FAIL_LIMIT, "2/min")
    locked = TestClient(expose_api.app, client=("10.1.0.1", 5000))
    other = TestClient(expose_api.app, client=("10.2.0.2", 5000))
    good = {"Authorization": "Bearer s3cret-token-value"}

    assert locked.get("/v1/keywords").status_code == 401
    assert locked.get("/v1/keywords", headers={"Authorization": "Bearer wrong-token"}).status_code == 401
    blocked = locked.get("/v1/keywords", headers=good)
    health = locked.get("/health")

    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) >= 1
    assert health.status_code == 200
    assert other.get("/v1/keywords", headers=good).status_code == 200


def test_an_auth_lock_ends_when_the_bucket_refills(monkeypatch):
    now = {"t": 1_000.0}
    monkeypatch.setattr(rate_limit, "_now", lambda: now["t"])
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, "s3cret-token-value")
    monkeypatch.setenv(rate_limit.ENV_AUTH_FAIL_LIMIT, "1/min")
    client = TestClient(expose_api.app, client=("10.4.0.4", 5000))
    good = {"Authorization": "Bearer s3cret-token-value"}

    assert client.get("/v1/keywords").status_code == 401
    blocked = client.get("/v1/keywords", headers=good)
    now["t"] = 1_060.0
    allowed = client.get("/v1/keywords", headers=good)

    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) >= 1
    assert allowed.status_code == 200


def test_a_request_limit_refills_with_the_clock(monkeypatch, client, callers):
    now = {"t": 5_000.0}
    monkeypatch.setattr(rate_limit, "_now", lambda: now["t"])
    monkeypatch.setenv(rate_limit.ENV_RATE_LIMIT, "1/min")

    assert client.get("/v1/keywords", headers=ALICE).status_code == 200
    assert client.get("/v1/keywords", headers=ALICE).status_code == 429
    now["t"] = 5_060.0
    assert client.get("/v1/keywords", headers=ALICE).status_code == 200


def test_a_good_token_does_not_reset_auth_failures(monkeypatch):
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, "s3cret-token-value")
    monkeypatch.setenv(rate_limit.ENV_AUTH_FAIL_LIMIT, "2/min")
    client = TestClient(expose_api.app, client=("10.5.0.5", 5000))
    good = {"Authorization": "Bearer s3cret-token-value"}

    assert client.get("/v1/keywords").status_code == 401
    assert client.get("/v1/keywords", headers=good).status_code == 200
    assert client.get("/v1/keywords", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/v1/keywords", headers=good).status_code == 429


def test_a_full_store_never_locks_out_a_new_address(monkeypatch):
    monkeypatch.setattr(rate_limit, "_MAX_KEYS", 1)
    monkeypatch.setenv(http_guard.ENV_API_TOKEN, "s3cret-token-value")
    monkeypatch.setenv(rate_limit.ENV_AUTH_FAIL_LIMIT, "1/min")
    locked = TestClient(expose_api.app, client=("10.6.0.1", 5000))
    newcomer = TestClient(expose_api.app, client=("10.6.0.2", 5000))
    good = {"Authorization": "Bearer s3cret-token-value"}

    assert locked.get("/v1/keywords").status_code == 401
    assert newcomer.get("/v1/keywords", headers=good).status_code == 200
    assert locked.get("/v1/keywords", headers=good).status_code == 429
