"""TN3270 target parsing, allowlist entries and resolved addresses, as a remote caller meets them."""

import socket

import pytest
from fastapi.testclient import TestClient

from optics_framework.common import caller_policy, expose_api
from optics_framework.common.error import Code, OpticsError


@pytest.mark.parametrize(
    ("tn3270", "said"),
    [
        ({"url": "tn3270://app.zos.corp:0"}, "invalid port"),
        ({"url": "tn3270://app.zos.corp:0", "capabilities": {"port": 3270}}, "invalid port"),
        ({"url": "tn3270s://app.zos.corp:0"}, "invalid port"),
        ({"url": "tn3270://.:23"}, "requires either url"),
        ({"url": "tn3270://[::1:3270"}, "URL is not valid"),
        ({"capabilities": {"host": "app.zos.corp", "port": 0}}, "between 1 and 65535, got 0"),
        ({"capabilities": {"host": "app.zos.corp", "port": -1}}, "between 1 and 65535, got -1"),
        ({"capabilities": {"host": "app.zos.corp", "port": 65536}}, "between 1 and 65535, got 65536"),
        ({"capabilities": {"host": "app.zos.corp", "port": True}}, "an integer between 1 and 65535, got True"),
        ({"capabilities": {"host": "app.zos.corp", "port": 23.5}}, "an integer between 1 and 65535, got 23.5"),
        ({"capabilities": {"host": "app.zos.corp", "port": "abc"}}, "an integer between 1 and 65535, got 'abc'"),
        ({"capabilities": {"host": "app.zos.corp", "port": ""}}, "an integer between 1 and 65535, got ''"),
    ],
)
def test_serve_refuses_a_tn3270_target_with_no_valid_host_or_port(monkeypatch, tn3270, said):
    monkeypatch.setattr(expose_api, "server_reads_allowed", False)
    monkeypatch.setenv(caller_policy.ENV_TN3270_ALLOWED_HOSTS, "app.zos.corp,[::1]")
    monkeypatch.delenv(caller_policy.ENV_TN3270_REQUIRE_TLS, raising=False)
    with TestClient(expose_api.app) as client:
        response = client.post("/v1/sessions/start", json={"driver_sources": [{"tn3270": {"enabled": True, **tn3270}}]})

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert (detail["code"], said in detail["message"]) == (Code.E0501.value, True)


def test_a_numeric_port_string_is_read_as_its_number():
    assert caller_policy.parse_tn3270_target(None, {"host": "app.zos.corp", "port": "3270"}) == (
        "app.zos.corp",
        3270,
        False,
    )


@pytest.mark.parametrize(
    ("allowed", "url", "said"),
    [
        ("[::1]:bad", "tn3270://[::1]:3270", "has an invalid port"),
        ("[::1]:0", "tn3270://[::1]:3270", "port must be between 1 and 65535"),
        ("[::1", "tn3270://[::1]:3270", "has an invalid IPv6 host"),
        ("app.zos.corp:abc", "tn3270://app.zos.corp:23", "has an invalid port"),
        ("app.zos.corp:70000", "tn3270://app.zos.corp:23", "port must be between 1 and 65535"),
        ("app.zos.corp:23,app.zos.corp:abc", "tn3270://app.zos.corp:23", "has an invalid port"),
    ],
)
def test_a_malformed_allowlist_entry_refuses_every_target(monkeypatch, allowed, url, said):
    monkeypatch.setenv(caller_policy.ENV_TN3270_ALLOWED_HOSTS, allowed)
    monkeypatch.delenv(caller_policy.ENV_TN3270_REQUIRE_TLS, raising=False)

    with pytest.raises(OpticsError, match=said) as exc_info:
        caller_policy.refuse_tn3270_remote_target(url, {})

    assert exc_info.value.code == Code.E0501


@pytest.mark.parametrize("resolved_ip", ["224.0.0.1", "ff02::1", "::ffff:224.0.0.1"])
def test_tn3270_blocks_multicast_dns_resolution(monkeypatch, resolved_ip):
    monkeypatch.setenv(caller_policy.ENV_TN3270_ALLOWED_HOSTS, "app.zos.corp:23,224.0.0.0/4,ff00::/8")
    monkeypatch.delenv(caller_policy.ENV_TN3270_REQUIRE_TLS, raising=False)

    def fake_getaddrinfo(host, port, *_args, **_kwargs):
        family = socket.AF_INET6 if ":" in resolved_ip else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (resolved_ip, port))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)

    with pytest.raises(OpticsError, match="blocked for remote callers") as exc_info:
        caller_policy.refuse_tn3270_remote_target("tn3270://app.zos.corp:23", {}, resolve_dns=True)

    assert exc_info.value.code == Code.E0501


def test_tn3270_trailing_fqdn_dot_matches_allowlist(monkeypatch):
    monkeypatch.setenv(caller_policy.ENV_TN3270_ALLOWED_HOSTS, "app.zos.corp:23,localhost.:3270")
    monkeypatch.delenv(caller_policy.ENV_TN3270_REQUIRE_TLS, raising=False)

    assert caller_policy.refuse_tn3270_remote_target("tn3270://app.zos.corp.:23", {}) is None

    def loopback_dns(_host, port, *_args, **_kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    monkeypatch.setattr(socket, "getaddrinfo", loopback_dns)
    assert caller_policy.refuse_tn3270_remote_target("tn3270://localhost:3270", {}, resolve_dns=True) == "127.0.0.1"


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
