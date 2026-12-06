"""What a remote caller (``Config.remote_caller``: ``optics serve``, HTTP MCP) may make the server touch."""
from collections.abc import Iterator
import fnmatch
import ipaddress
import os
import socket
from typing import Any
from urllib.parse import urlsplit

from optics_framework.common.error import Code, OpticsError

# Schemes that open resources of the machine running the browser rather than a web page.
_LOCAL_RESOURCE_SCHEMES = frozenset({
    "file", "view-source", "about", "chrome", "chrome-untrusted", "chrome-extension", "edge",
    "devtools", "filesystem", "resource", "jar", "moz-extension",
})


def _is_remote(config: Any) -> bool:
    return getattr(config, "remote_caller", False) is True


def refuse_server_read(config: Any, what: str) -> None:
    """Refuse a read of the server's files or environment when the caller is remote."""
    if _is_remote(config):
        raise OpticsError(Code.E0501, f"{what} reads the server's files or environment; a remote session must send the data itself")


def _local_scheme(target: Any) -> str | None:
    """The scheme of a URL that opens a local resource of the browser's machine, else None."""
    if not isinstance(target, str):
        return None
    url = target.strip()
    scheme = urlsplit(url).scheme.lower()
    return scheme if scheme in _LOCAL_RESOURCE_SCHEMES and url.lower() != "about:blank" else None


def refuse_local_resource(config: Any, target: Any) -> None:
    """Refuse a URL that opens a local resource of the browser's machine when the caller is remote."""
    if _is_remote(config) and (scheme := _local_scheme(target)):
        raise OpticsError(Code.E0501, f"A remote session cannot open {scheme}: URLs; use an http(s) URL")


def refuse_local_capabilities(name: str, capabilities: dict[str, Any]) -> None:
    """Refuse a remote caller's capability that names a local resource, such as a start URL a driver opens itself."""
    for key, scheme in _local_urls(capabilities):
        raise OpticsError(Code.E0501, f"{name}: {key} cannot hold a {scheme}: URL in a remote session; use an http(s) URL")


def _local_urls(capabilities: dict[str, Any]) -> Iterator[tuple[str, str]]:
    """Each ``(key path, scheme)`` of a local-resource URL at any depth, including a browser argument's ``--flag=<url>``."""
    pending: list[tuple[str, Any]] = [(str(key), value) for key, value in capabilities.items()]
    while pending:
        key, value = pending.pop()
        if isinstance(value, dict):
            pending.extend((f"{key}.{child}", item) for child, item in value.items())
        elif isinstance(value, (list, tuple)):
            pending.extend((key, item) for item in value)
        elif scheme := _local_scheme(_argument_value(value)):
            yield key, scheme


def _argument_value(value: Any) -> Any:
    if isinstance(value, str) and value.startswith("-") and "=" in value:
        return value.split("=", 1)[1]
    return value


ENV_TN3270_ALLOWED_HOSTS = "OPTICS_TN3270_ALLOWED_HOSTS"
ENV_TN3270_REQUIRE_TLS = "OPTICS_TN3270_REQUIRE_TLS"


_TN3270_CERT_FIELDS = frozenset({"ca_cert", "client_cert", "client_key"})
_TRUE_TOKENS = frozenset({"true", "1", "yes", "on"})
_FALSE_TOKENS = frozenset({"false", "0", "no", "off"})
_ALLOWED_HOSTS_HINT = (
    f"The operator of this server allows target hosts with {ENV_TN3270_ALLOWED_HOSTS}; "
    "connect to a host it allows, or ask the operator to add yours."
)
_URL_HINT = "Write the target as tn3270://host:port, or tn3270s://host:port for TLS."


def _parse_bool(value: Any, default: bool, field: str) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in _TRUE_TOKENS:
            return True
        if norm in _FALSE_TOKENS:
            return False
    raise OpticsError(Code.E0501, f"tn3270: invalid boolean value for '{field}'.", hint=f"Set {field} to true or false.")


def _split_pattern(pattern: str) -> tuple[str, int | None]:
    pat = pattern.strip()
    if not pat:
        return "", None
    if pat.startswith("[") and "]" in pat:
        end = pat.index("]")
        host_part, rest = pat[1:end], pat[end + 1 :]
        if rest.startswith(":") and rest[1:].isdigit():
            return host_part, int(rest[1:])
        return host_part, None
    if pat.count(":") == 1 and pat.rsplit(":", 1)[1].isdigit():
        host_part, port_part = pat.rsplit(":", 1)
        return host_part, int(port_part)
    return pat, None


def _is_ip_pattern(pat_host: str) -> bool:
    try:
        ipaddress.ip_network(pat_host, strict=False)
        return True
    except ValueError:
        return False


def _host_matches_pattern(host: str, pat_host: str) -> bool:
    try:
        return ipaddress.ip_address(host) in ipaddress.ip_network(pat_host, strict=False)
    except ValueError:
        return fnmatch.fnmatchcase(host.casefold(), pat_host.casefold())


def _pattern_matches_target(host: str, port: int, pattern: str) -> bool:
    pat_host, pat_port = _split_pattern(pattern)
    if not pat_host or (pat_port is not None and pat_port != port):
        return False
    return _host_matches_pattern(host, pat_host)


def _ip_explicitly_allowed(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, port: int, patterns: list[str]) -> bool:
    for pat in patterns:
        pat_host, pat_port = _split_pattern(pat)
        if pat_port is not None and pat_port != port:
            continue
        if _is_ip_pattern(pat_host) and ip in ipaddress.ip_network(pat_host, strict=False):
            return True
        if ip.is_loopback and pat_host.casefold() == "localhost":
            return True
    return False


def _validate_resolved_ip(
    raw_addr: str, host: str, port: int, patterns: list[str], ip_only_allowlist: bool
) -> None:
    ip = ipaddress.ip_address(raw_addr.split("%", 1)[0])
    is_restricted = ip.is_link_local or ip.is_loopback or ip.is_unspecified
    if is_restricted and not _ip_explicitly_allowed(ip, port, patterns):
        raise OpticsError(
            Code.E0501, f"tn3270: resolved address '{raw_addr}' for '{host}' is blocked for remote callers.", hint=_ALLOWED_HOSTS_HINT
        )
    if ip_only_allowlist and not any(_pattern_matches_target(str(ip), port, p) for p in patterns):
        raise OpticsError(
            Code.E0501, f"tn3270: resolved address '{raw_addr}' is not allowed by {ENV_TN3270_ALLOWED_HOSTS}.", hint=_ALLOWED_HOSTS_HINT
        )


def _resolve_and_pin_ip(host: str, port: int, patterns: list[str]) -> str:
    try:
        infos = socket.getaddrinfo(host, port, socket.AF_UNSPEC, socket.SOCK_STREAM)
    except OSError as exc:
        raise OpticsError(Code.E0102, f"tn3270: failed to resolve host '{host}'.", cause=exc) from exc
    addrs = [info[4][0] for info in infos if info[4]]
    if not addrs:
        raise OpticsError(Code.E0102, f"tn3270: host '{host}' resolved to no addresses.")
    ip_only_allowlist = all(_is_ip_pattern(_split_pattern(p)[0]) for p in patterns)
    for raw_addr in addrs:
        _validate_resolved_ip(raw_addr, host, port, patterns, ip_only_allowlist)
    return addrs[0]


def _url_endpoint_overrides(url: str, host: str, port: Any, use_tls: bool) -> tuple[str, Any, bool]:
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    if scheme not in ("tn3270", "tn3270s"):
        raise OpticsError(Code.E0501, f"tn3270 URL must use tn3270:// or tn3270s://, got '{url}'.", hint=_URL_HINT)
    try:
        url_port = parts.port
    except ValueError as exc:
        raise OpticsError(Code.E0501, f"tn3270 URL has an invalid port: '{url}'.", cause=exc, hint=_URL_HINT) from exc
    return parts.hostname or host, url_port or port, (scheme == "tn3270s" or use_tls)


def parse_tn3270_target(url: str | None, capabilities: dict[str, Any]) -> tuple[str, int, bool]:
    """Parse ``(host, port, use_tls)`` from a ``tn3270://`` URL or capabilities."""
    use_tls = _parse_bool(capabilities.get("use_tls"), False, "use_tls")
    host = str(capabilities.get("host") or "").strip()
    port = capabilities.get("port")
    if url:
        host, port, use_tls = _url_endpoint_overrides(url, host, port, use_tls)
    if not host:
        raise OpticsError(Code.E0501, "tn3270 requires either url (tn3270://host:port) or capabilities.host.", hint=_URL_HINT)
    default_port = 992 if use_tls else 23
    resolved_port = default_port if port is None else int(port)
    return host, resolved_port, use_tls


def refuse_tn3270_remote_target(
    url: str | None,
    capabilities: dict[str, Any],
    *,
    resolve_dns: bool = False,
) -> str | None:
    """Enforce TN3270 cert/host allowlist and optional verified-TLS requirement for remote callers."""
    if any(capabilities.get(k) for k in _TN3270_CERT_FIELDS):
        raise OpticsError(
            Code.E0501,
            "tn3270: TLS certificate paths are read only from a project's config.yaml or a local stdio MCP server",
            hint="Leave out ca_cert, client_cert and client_key; the server checks the host with its own trusted certificates.",
        )
    raw_allowed = os.environ.get(ENV_TN3270_ALLOWED_HOSTS, "")
    patterns = [tok.strip() for tok in raw_allowed.split(",") if tok.strip()]
    if not patterns:
        raise OpticsError(
            Code.E0501, f"tn3270: remote sessions require {ENV_TN3270_ALLOWED_HOSTS} to allow target hosts", hint=_ALLOWED_HOSTS_HINT
        )
    host, port, use_tls = parse_tn3270_target(url, capabilities)
    verify_tls = _parse_bool(capabilities.get("verify_tls"), True, "verify_tls")
    require_tls = os.environ.get(ENV_TN3270_REQUIRE_TLS, "").strip().lower() in _TRUE_TOKENS
    if require_tls and (not use_tls or not verify_tls):
        raise OpticsError(
            Code.E0501,
            f"tn3270: remote sessions require verified TLS ({ENV_TN3270_REQUIRE_TLS})",
            hint="Connect with a tn3270s:// URL, and leave verify_tls on.",
        )
    if not any(_pattern_matches_target(host, port, pat) for pat in patterns):
        raise OpticsError(
            Code.E0501, f"tn3270: host '{host}:{port}' is not allowed by {ENV_TN3270_ALLOWED_HOSTS}", hint=_ALLOWED_HOSTS_HINT
        )
    return _resolve_and_pin_ip(host, port, patterns) if resolve_dns else None
