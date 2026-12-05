"""Domain spec table for remote-caller SSRF target refusal in ``caller_policy``."""
from __future__ import annotations

import socket

import pytest

from optics_framework.common.caller_policy import ENV_API_ALLOWED_HOSTS, refuse_private_target
from optics_framework.common.config_handler import Config
from optics_framework.common.error import Code, OpticsError

_REMOTE = Config(remote_caller=True)
_LOCAL = Config(remote_caller=False)


def _fake_dns(mapping: dict[str, list[str]]):
    def getaddrinfo(host, port, *args, **kwargs):
        if host not in mapping:
            raise socket.gaierror(8, f"nodename nor servname provided: {host}")
        results = []
        for ip in mapping[host]:
            family = socket.AF_INET6 if ":" in ip else socket.AF_INET
            sockaddr = (ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port)
            results.append((family, socket.SOCK_STREAM, 6, "", sockaddr))
        return results

    return getaddrinfo


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/secret",
        "http://127.255.255.254:8080/secret",
        "http://[::1]/secret",
        "http://localhost/secret",
        "http://localhost./secret",
        "http://api.localhost/secret",
        "http://0177.0.0.1/secret",
        "http://2130706433/secret",
        "http://127.1/secret",
        "http://0.0.0.0/secret",
        "http://[::]/secret",
        "http://10.0.0.1/internal",
        "http://172.16.0.1/internal",
        "http://192.168.1.1/internal",
        "http://169.254.169.254/latest/meta-data/",
        "http://[fe80::1]/",
        "http://[fe80::1%25eth0]/",
        "http://[fc00::1]/",
        "http://[fd00:ec2::254]/latest/meta-data/",
        "http://100.64.0.1/",
        "http://100.100.100.200/latest/meta-data/",
        "http://224.0.0.1/",
        "http://[ff02::1]/",
        "http://240.0.0.1/",
        "http://[::ffff:127.0.0.1]/",
        "http://[::ffff:169.254.169.254]/latest/meta-data/",
        "http://[::ffff:10.0.0.1]/",
        "http://[64:ff9b::127.0.0.1]/",
        "http://[64:ff9b::169.254.169.254]/",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://metadata.google.internal./computeMetadata/v1/",
        "http://metadata.goog/computeMetadata/v1/",
        "http://metadata/computeMetadata/v1/",
        "http://instance-data/latest/meta-data/",
        "http://instance-data.ec2.internal/latest/meta-data/",
        "file:///etc/passwd",
        "ftp://8.8.8.8/file",
        "gopher://127.0.0.1:6379/_INFO",
        "http:///nohost",
        "http://",
        "http://127.0.0.1:99999/",
        "http://8.8.8.8@127.0.0.1/secret",
        "http://127.0.0.1\\@8.8.8.8/secret",
    ],
)
def test_remote_caller_refuses_private_metadata_and_malformed_targets(monkeypatch, url):
    monkeypatch.delenv(ENV_API_ALLOWED_HOSTS, raising=False)
    with pytest.raises(OpticsError) as err:
        refuse_private_target(_REMOTE, url)
    assert err.value.code == Code.E0501


def test_remote_caller_refuses_dns_returning_any_private_ip_and_unresolvable_hosts(monkeypatch):
    monkeypatch.delenv(ENV_API_ALLOWED_HOSTS, raising=False)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _fake_dns({
            "dual.example": ["93.184.216.34", "127.0.0.1"],
            "public.example": ["93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"],
        }),
    )

    with pytest.raises(OpticsError) as err:
        refuse_private_target(_REMOTE, "https://dual.example/api")
    assert err.value.code == Code.E0501

    with pytest.raises(OpticsError) as err:
        refuse_private_target(_REMOTE, "https://missing.example/api")
    assert err.value.code == Code.E0501

    assert refuse_private_target(_REMOTE, "https://public.example/api") == (
        "93.184.216.34",
        "2606:2800:220:1:248:1893:25c8:1946",
    )


@pytest.mark.parametrize(
    ("allowlist", "url", "allowed"),
    [
        ("127.0.0.1", "http://127.0.0.1:8080/ok", True),
        ("127.0.0.1:8080", "http://127.0.0.1:8080/ok", True),
        ("127.0.0.1:8080", "http://127.0.0.1:9090/nope", False),
        ("::1", "http://[::1]:8080/ok", True),
        ("[::1]:8080", "http://[::1]:8080/ok", True),
        ("[::1]:8080", "http://[::1]:9090/nope", False),
        ("*.svc.internal", "http://api.svc.internal/ok", True),
        ("*.svc.internal", "http://svc.internal/nope", False),
        ("*.svc.internal:8443", "https://api.svc.internal:8443/ok", True),
        ("*.svc.internal:8443", "https://api.svc.internal:443/nope", False),
        ("127.0.0.1", "file:///etc/passwd", False),
    ],
)
def test_operator_allowlist_rules(monkeypatch, allowlist, url, allowed):
    monkeypatch.setenv(ENV_API_ALLOWED_HOSTS, allowlist)
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        _fake_dns({
            "127.0.0.1": ["127.0.0.1"],
            "::1": ["::1"],
            "api.svc.internal": ["10.0.0.5"],
            "svc.internal": ["10.0.0.5"],
        }),
    )
    if allowed:
        assert refuse_private_target(_REMOTE, url) == ()
    else:
        with pytest.raises(OpticsError) as err:
            refuse_private_target(_REMOTE, url)
        assert err.value.code == Code.E0501


@pytest.mark.parametrize(
    "bad_allowlist",
    ["*", "*.com", "*internal", "127.0.0.1:abc", "127.0.0.1:0", "127.0.0.1:70000", "[::1", "[::1]8080", "http://127.0.0.1"],
)
def test_malformed_or_overbroad_allowlist_is_refused(monkeypatch, bad_allowlist):
    monkeypatch.setenv(ENV_API_ALLOWED_HOSTS, bad_allowlist)
    with pytest.raises(OpticsError) as err:
        refuse_private_target(_REMOTE, "http://127.0.0.1/test")
    assert err.value.code == Code.E0501


def test_local_caller_is_not_restricted(monkeypatch):
    monkeypatch.delenv(ENV_API_ALLOWED_HOSTS, raising=False)
    assert refuse_private_target(_LOCAL, "http://127.0.0.1:8080/local") == ()
