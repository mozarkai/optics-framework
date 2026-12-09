"""Regression tests for TN3270 target parsing, port validation, allowlists, and multicast blocking."""

import socket

import pytest
from fastapi.testclient import TestClient

from optics_framework.common import caller_policy, expose_api
from optics_framework.common.error import Code, OpticsError


@pytest.mark.parametrize(
    ("url", "capabilities"),
    [
        ("tn3270://app.zos.corp:0", {}),
        ("tn3270://app.zos.corp:0", {"port": 3270}),
        ("tn3270s://app.zos.corp:0", {}),
        ("tn3270://.:23", {}),
        (None, {"host": "app.zos.corp", "port": 0}),
        (None, {"host": "app.zos.corp", "port": -1}),
        (None, {"host": "app.zos.corp", "port": 65536}),
        (None, {"host": "app.zos.corp", "port": True}),
        (None, {"host": "app.zos.corp", "port": False}),
        (None, {"host": "app.zos.corp", "port": 23.5}),
        (None, {"host": "app.zos.corp", "port": "abc"}),
        (None, {"host": "app.zos.corp", "port": ""}),
    ],
)
def test_parse_tn3270_target_rejects_invalid_ports_and_root_dot(url, capabilities):
    with pytest.raises(OpticsError) as exc_info:
        caller_policy.parse_tn3270_target(url, capabilities)

    assert exc_info.value.code == Code.E0501


def test_parse_tn3270_target_accepts_valid_numeric_port_strings():
    assert caller_policy.parse_tn3270_target(None, {"host": "app.zos.corp", "port": "3270"}) == (
        "app.zos.corp",
        3270,
        False,
    )


@pytest.mark.parametrize("pattern", ["[::1]:bad", "[::1]:0", "app.zos.corp:abc", "app.zos.corp:70000", "[::1"])
def test_tn3270_allowlist_rejects_malformed_port_entries(monkeypatch, pattern):
    monkeypatch.setenv(caller_policy.ENV_TN3270_ALLOWED_HOSTS, pattern)

    with pytest.raises(OpticsError) as exc_info:
        caller_policy.refuse_tn3270_remote_target("tn3270://[::1]:3270", {})

    assert exc_info.value.code == Code.E0501


@pytest.mark.parametrize("resolved_ip", ["224.0.0.1", "ff02::1", "::ffff:224.0.0.1"])
def test_tn3270_blocks_multicast_dns_resolution(monkeypatch, resolved_ip):
    monkeypatch.setenv(caller_policy.ENV_TN3270_ALLOWED_HOSTS, "app.zos.corp:23,224.0.0.0/4,ff00::/8")

    def fake_getaddrinfo(host, port, *_args, **_kwargs):
        family = socket.AF_INET6 if ":" in resolved_ip else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (resolved_ip, port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)

    with pytest.raises(OpticsError, match="blocked for remote callers") as exc_info:
        caller_policy.refuse_tn3270_remote_target("tn3270://app.zos.corp:23", {}, resolve_dns=True)

    assert exc_info.value.code == Code.E0501


def test_tn3270_trailing_fqdn_dot_matches_allowlist(monkeypatch):
    monkeypatch.setenv(caller_policy.ENV_TN3270_ALLOWED_HOSTS, "app.zos.corp:23,localhost.:3270")

    assert caller_policy.refuse_tn3270_remote_target("tn3270://app.zos.corp.:23", {}) is None

    def loopback_dns(_host, port, *_args, **_kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    monkeypatch.setattr(socket, "getaddrinfo", loopback_dns)
    assert caller_policy.refuse_tn3270_remote_target("tn3270://localhost:3270", {}, resolve_dns=True) == "127.0.0.1"


@pytest.mark.parametrize(
    "tn3270_cfg",
    [
        {"url": "tn3270://app.zos.corp:0"},
        {"url": "tn3270://app.zos.corp:0", "capabilities": {"port": 23}},
        {"capabilities": {"host": "app.zos.corp", "port": "abc"}},
        {"capabilities": {"host": "app.zos.corp", "port": True}},
        {"capabilities": {"host": "app.zos.corp", "port": 70000}},
    ],
)
def test_serve_start_session_returns_400_for_invalid_tn3270_port(monkeypatch, tn3270_cfg):
    monkeypatch.setenv(caller_policy.ENV_TN3270_ALLOWED_HOSTS, "app.zos.corp")
    with TestClient(expose_api.app) as client:
        response = client.post("/v1/sessions/start", json={"driver_sources": [{"tn3270": tn3270_cfg}]})

    assert response.status_code == 400
    assert response.json()["detail"]["code"] == Code.E0501.value


def test_an_unterminated_bracket_in_the_url_is_a_config_error_not_a_crash():
    with pytest.raises(OpticsError) as exc_info:
        caller_policy.parse_tn3270_target("tn3270://[::1:3270", {})

    assert exc_info.value.code == Code.E0501


@pytest.mark.parametrize(
    ("url", "allowlist", "resolved_ip"),
    [
        ("tn3270://[::ffff:192.0.2.10]:992", "[::ffff:192.0.2.10]:992", "::ffff:192.0.2.10"),
        ("tn3270://[::ffff:127.0.0.1]:3270", "[::ffff:127.0.0.1]:3270", "::ffff:127.0.0.1"),
    ],
)
def test_a_mapped_address_matches_an_allowlist_written_in_its_own_form(monkeypatch, url, allowlist, resolved_ip):
    monkeypatch.setenv(caller_policy.ENV_TN3270_ALLOWED_HOSTS, allowlist)
    monkeypatch.delenv(caller_policy.ENV_TN3270_REQUIRE_TLS, raising=False)
    monkeypatch.setattr(
        socket, "getaddrinfo",
        lambda _host, port, *_a, **_k: [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", (resolved_ip, port))],
    )

    assert caller_policy.refuse_tn3270_remote_target(url, {}, resolve_dns=True) == resolved_ip


def test_a_disabled_tn3270_source_is_not_checked_against_the_allowlist(monkeypatch):
    monkeypatch.delenv(caller_policy.ENV_TN3270_ALLOWED_HOSTS, raising=False)
    target = "tn3270://evil.example.com:23"

    entry = expose_api._make_dependency_entry("tn3270", {"enabled": "false", "url": target})

    assert entry["tn3270"].enabled is False
    with pytest.raises(OpticsError) as exc_info:
        expose_api._make_dependency_entry("tn3270", {"enabled": True, "url": target})
    assert exc_info.value.code == Code.E0501
